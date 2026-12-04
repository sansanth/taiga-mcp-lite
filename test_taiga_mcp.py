"""The tools against a fake Taiga: what each sends, and that a stale login is renewed once."""

import json
from types import SimpleNamespace

import httpx
import pytest

import taiga_mcp


def statuses(*names, closed):
    return [{"id": n, "name": name, "is_closed": name in closed} for n, name in enumerate(names, 1)]


def member(id, name, username, is_active=True):
    return {"id": id, "full_name_display": name, "username": username, "is_active": is_active}


WEB = {
    "id": 22, "slug": "website-redesign", "name": "Website Redesign", "is_issues_activated": True, "is_backlog_activated": True,
    "is_kanban_activated": False, "my_permissions": ["view_issues", "view_us", "view_tasks"],
    # Taiga's default issue statuses include two closed ones.
    "issue_statuses": statuses("New", "Ready for test", "Closed", "Rejected", closed=("Closed", "Rejected")),
    "us_statuses": statuses("New", "Ready", "Done", closed=("Done",)), "task_statuses": statuses("New", "Closed", closed=("Closed",)),
    "issue_types": [{"id": 1, "name": "Bug"}], "severities": [{"id": 1, "name": "Minor"}], "priorities": [{"id": 1, "name": "High"}],
    "milestones": [{"id": 1, "name": "Sprint 9"}],
    "members": [
        member(5, "John Carver", "john"), member(6, "Adam Hollis", "hollis"), member(7, "Adam Brierley", "adamb"),
        member(8, "Adam Quist", "quist", is_active=False), member(9, "Ann Lee", "ann"), member(10, "Ann Leeson", "leeson"),
    ],
}
DIGITS = {**WEB, "id": 4, "slug": "2026", "name": "2026"}
KANBAN = {**WEB, "id": 5, "slug": "support", "name": "Support", "is_issues_activated": False, "is_backlog_activated": False, "is_kanban_activated": True}
TWINS = [{**WEB, "id": 6, "slug": "ann-app", "name": "App"}, {**WEB, "id": 7, "slug": "bob-app", "name": "App"}]
HIDDEN = {**WEB, "id": 8, "slug": "hidden", "name": "Hidden", "my_permissions": ["view_us"]}
PUBLIC = {**WEB, "id": 99, "slug": "open-source", "name": "Open Source"}
MINE = [WEB, DIGITS, KANBAN, *TWINS, HIDDEN]

ITEM = {
    "project": 22, "subject": "Mic missing", "status": 1, "version": 7, "status_extra_info": {"name": "New"}, "assigned_to": None,
    "milestone": None, "created_date": "2026-11-20T09:15:00Z", "modified_date": "2026-11-21T10:00:00Z",
}
ISSUE = {**ITEM, "id": 1028, "ref": 42, "type": 1, "severity": 1, "priority": 1}
STORY = {
    **ITEM, "id": 300, "ref": 50, "subject": "Checkout", "milestone": 1, "assigned_to": 5, "assigned_users": [5, 9],
    "assigned_to_extra_info": {"full_name_display": "John Carver"},
}
TASK = {**ITEM, "id": 400, "ref": 51, "subject": "Card form", "user_story_extra_info": {"ref": 50, "subject": "Checkout"}}
ISSUES = [
    {**ISSUE, "ref": 41, "subject": "Login slow", "assigned_to": 11, "assigned_to_extra_info": {"full_name_display": "Ned Ashby"}},
    {**ISSUE, "ref": 40, "subject": "Typo on home"},
    {**ISSUE, "ref": 39, "subject": "Old bug", "status": 3, "status_extra_info": {"name": "Closed"}},
    {**ISSUE, "ref": 38, "subject": "Not a bug", "status": 4, "status_extra_info": {"name": "Rejected"}},
]
ITEMS = {("issues", 22): ISSUES, ("issues", 4): ISSUES[:1], ("issues", 99): ISSUES[:1], ("userstories", 22): [STORY], ("tasks", 22): [TASK]}
ATTACHMENTS = [
    {"name": "gone.png", "size": 10, "url": "https://media.example.com/attachments/gone.png?token=abc"},
    {"name": "mic.png", "size": None, "url": "https://media.example.com/attachments/mic.png?token=abc"},
]
REFS = {42: {"issue": 1028}, 50: {"us": 300}, 51: {"task": 400}, 60: {"epic": 1}}


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("TAIGA_BASE_URL", "https://taiga.example.com")
    monkeypatch.setenv("TAIGA_USERNAME", "john")
    monkeypatch.setenv("TAIGA_PASSWORD", "secret")


@pytest.fixture
def fake(settings, monkeypatch):
    state = SimpleNamespace(writes=[], logins=0, expire_first=False, media_auth=[])

    def answer(method: str, path: str, query: dict, body: dict | None):
        if method != "GET":
            state.writes.append((method, path, body))
            return {**ITEM, "ref": 77, **body}
        if path == "users/me":
            return {"id": 5}
        if path == "projects":
            return MINE
        if path == "projects/by_slug":
            return next((p for p in [*MINE, PUBLIC] if p["slug"] == query["slug"]), None)
        if path.startswith("projects/"):
            return next((p for p in [*MINE, PUBLIC] if p["id"] == int(path.removeprefix("projects/"))), None)
        if path == "resolver":
            return {"project": 22, **REFS.get(int(query["ref"]), {})}
        if path.endswith("/attachments"):
            return ATTACHMENTS
        if path.startswith("history/"):
            return []
        if path in ("issues", "userstories", "tasks"):
            return ITEMS.get((path, int(query["project"])), [])
        return {"issues/1028": ISSUE, "userstories/300": STORY, "tasks/400": TASK}.get(path)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "media.example.com":
            state.media_auth.append(request.headers.get("Authorization"))
            return httpx.Response(404) if request.url.path.endswith("gone.png") else httpx.Response(200, content=b"\x89PNG")
        path = request.url.path.removeprefix("/api/v1/")
        if path == "auth":
            state.logins += 1
            return httpx.Response(200, json={"auth_token": f"t{state.logins}"})
        if request.headers.get("Authorization") == "Bearer t1" and state.expire_first:
            state.expire_first = False
            return httpx.Response(401, json={})
        found = answer(request.method, path, dict(request.url.params), json.loads(request.content) if request.content else None)
        return httpx.Response(404, json={}) if found is None else httpx.Response(200, json=found)

    use(monkeypatch, handle)
    return state


def use(monkeypatch, handle):
    monkeypatch.setattr(taiga_mcp, "_taiga", taiga_mcp.Taiga(transport=httpx.MockTransport(handle)))


def refs(listing):
    return [line.split()[0] for line in listing.splitlines()[1:]]


async def test_open_and_closed_go_by_taigas_flag_and_a_status_name_by_that_status(fake):
    assert refs(await taiga_mcp.list_items("22", "issue")) == ["#41", "#40"]
    for closed in ("closed", "Closed"):  # a status of that name does not narrow it
        assert refs(await taiga_mcp.list_items("22", "issue", closed)) == ["#39", "#38"]
    assert refs(await taiga_mcp.list_items("22", "issue", "rejected")) == ["#38"]
    with pytest.raises(ValueError, match="No user story status 'Rejected'. Statuses: New, Ready, Done"):
        await taiga_mcp.list_items("22", "story", "Rejected")


async def test_a_long_list_is_cut_and_says_so(fake):
    listing = await taiga_mcp.list_items("22", "issue", "all", limit=1)
    assert listing.startswith("4 of 4 issues (all). Showing the newest 1: raise limit") and refs(listing) == ["#41"]
    assert "Showing" not in await taiga_mcp.list_items("22", "issue", "all", limit=4)


async def test_an_assignee_filter_matches_names_only_and_unassigned_exactly(fake):
    assert refs(await taiga_mcp.list_items("22", "issue", assigned_to="ned")) == ["#41"]  # "ned" is also the end of "unassigned"
    assert refs(await taiga_mcp.list_items("22", "issue", assigned_to="unassigned")) == ["#40"]
    assert refs(await taiga_mcp.list_items("22", "story", assigned_to="ann lee")) == ["#50"]  # its second assignee
    assert refs(await taiga_mcp.list_items("22", "issue", search="LOGIN")) == ["#41"]


async def test_a_project_is_found_by_slug_name_or_id_and_digits_can_be_any_of_them(fake):
    for project in ("website-redesign", "Website redesign", "22"):
        assert (await taiga_mcp.taiga().project(project))["id"] == 22
    assert (await taiga_mcp.taiga().project("2026"))["id"] == 4
    for project in ("open-source", "99"):  # public, and not one of the account's own
        assert (await taiga_mcp.taiga().project(project))["id"] == 99
    with pytest.raises(ValueError, match="No project '12345'"):
        await taiga_mcp.taiga().project("12345")
    with pytest.raises(ValueError, match="2 projects are called 'App'. Use the slug: ann-app, bob-app"):
        await taiga_mcp.taiga().project("App")


async def test_an_empty_list_says_why(fake):
    assert await taiga_mcp.list_items("support", "issue") == "Support has no issues: its issues module is off."
    assert await taiga_mcp.list_items("support", "story") == "Support has no user stories."
    with pytest.raises(ValueError, match="This account may not see the tasks of Hidden"):
        await taiga_mcp.list_items("hidden", "task")


async def test_a_number_finds_an_issue_a_story_or_a_task(fake):
    issue = (await taiga_mcp.get_item("22", 42))[0]
    assert "#42 Mic missing\nIssue in Website Redesign | Sprint: none" in issue and "Type: Bug | Severity: Minor | Priority: High" in issue
    story = (await taiga_mcp.get_item("22", 50))[0]
    assert "Sprint: Sprint 9" in story and "Assigned: John Carver, Ann Lee" in story and "Tasks (1):\n- #51 [New] Card form" in story
    task = (await taiga_mcp.get_item("22", 51))[0]
    assert "Task in Website Redesign" in task and "In story: #50 Checkout" in task
    with pytest.raises(ValueError, match="#60 is an epic"):
        await taiga_mcp.get_item("22", 60)
    with pytest.raises(ValueError, match="No issue, user story or task #9 in Website Redesign"):
        await taiga_mcp.get_item("22", 9)


async def test_an_attachment_that_cannot_be_fetched_is_noted_and_the_token_stays_on_taiga(fake):
    text, image = await taiga_mcp.get_item("22", 42)
    assert "- gone.png (10 bytes) (could not be loaded)" in text
    assert "- mic.png (0 bytes)" in text and image.data == b"\x89PNG"
    assert fake.media_auth == [None, None]


async def test_an_item_is_created_with_names_turned_into_ids(fake):
    assert await taiga_mcp.create_item("22", "issue", " Mic missing ") == "Created issue #77 Mic missing in Website Redesign."
    await taiga_mcp.create_item("22", "story", "Pay", "As a *buyer*", "ready", "hollis", ["shop"])
    await taiga_mcp.create_item("22", "task", "Card form", story=50, assigned_to="unassigned")
    assert fake.writes == [
        ("POST", "issues", {"project": 22, "subject": "Mic missing", "description": "", "tags": []}),
        ("POST", "userstories", {"project": 22, "subject": "Pay", "description": "As a *buyer*", "tags": ["shop"], "status": 2, "assigned_to": 6}),
        ("POST", "tasks", {"project": 22, "subject": "Card form", "description": "", "tags": [], "user_story": 300}),
    ]


async def test_an_item_that_cannot_be_created_as_asked_is_not_created(fake):
    for error, args in (
        ("The subject is empty", ("22", "issue", " ")),
        ("Support has no issues: its issues module is off", ("support", "issue", "x")),
        ("No task status 'Ready'", ("22", "task", "x", "", "Ready")),
        ("No member matches 'Zoe'", ("22", "task", "x", "", None, "Zoe")),
        ("Only a task belongs to a user story", ("22", "issue", "x", "", None, None, None, 50)),
        ("#42 is not a user story but an issue", ("22", "task", "x", "", None, None, None, 42)),
    ):
        with pytest.raises(ValueError, match=error):
            await taiga_mcp.create_item(*args)
    assert fake.writes == []


async def test_a_comment_is_sent_exactly_with_the_items_version_and_nothing_else(fake):
    assert await taiga_mcp.add_comment("22", 42, "Checked on dev.\n\nAttachments work.") == "Commented on #42 Mic missing."
    await taiga_mcp.add_comment("22", 50, "Hello")
    assert fake.writes == [
        ("PATCH", "issues/1028", {"comment": "Checked on dev.\n\nAttachments work.", "version": 7}),
        ("PATCH", "userstories/300", {"comment": "Hello", "version": 7}),
    ]
    with pytest.raises(ValueError):
        await taiga_mcp.add_comment("22", 42, "  \n")
    assert len(fake.writes) == 2


async def test_a_status_is_found_by_name_among_those_of_the_items_kind(fake):
    assert await taiga_mcp.set_status("22", 42, "ready for TEST") == "Moved #42 from New to Ready for test."
    assert await taiga_mcp.set_status("22", 51, "Closed") == "Moved #51 from New to Closed."
    assert await taiga_mcp.set_status("22", 42, "New") == "#42 is already New."
    with pytest.raises(ValueError, match="New, Ready for test, Closed, Rejected"):
        await taiga_mcp.set_status("22", 42, "Done")
    assert fake.writes == [("PATCH", "issues/1028", {"status": 2, "version": 7}), ("PATCH", "tasks/400", {"status": 2, "version": 7})]


async def test_an_item_is_assigned_by_part_of_a_name_and_two_matches_are_refused(fake):
    assert await taiga_mcp.assign_item("22", 42, "carver") == "Assigned #42 to John Carver (was unassigned)."
    with pytest.raises(ValueError, match=r"matches 2 members: Adam Brierley \(adamb\), Adam Hollis \(hollis\)\."):
        await taiga_mcp.assign_item("22", 42, "Adam")  # Adam Quist's account is deactivated
    with pytest.raises(ValueError, match="No member matches 'Quist'"):
        await taiga_mcp.assign_item("22", 42, "Quist")
    with pytest.raises(ValueError, match="No name given"):
        await taiga_mcp.assign_item("22", 42, "  ")
    assert await taiga_mcp.assign_item("22", 42, "unassigned") == "#42 is already unassigned."
    assert fake.writes == [("PATCH", "issues/1028", {"assigned_to": 5, "version": 7})]


async def test_an_exact_name_or_username_wins_over_a_longer_name_containing_it(fake):
    for person in ("ann lee", "ann"):
        assert await taiga_mcp.assign_item("22", 42, person) == "Assigned #42 to Ann Lee (was unassigned)."


async def test_assigning_a_story_replaces_all_its_assignees(fake):
    assert await taiga_mcp.assign_item("22", 50, "john") == "Assigned #50 to John Carver (was John Carver, Ann Lee)."
    assert await taiga_mcp.assign_item("22", 50, "Nobody") == "Unassigned #50 (was John Carver, Ann Lee)."
    assert fake.writes == [
        ("PATCH", "userstories/300", {"assigned_to": 5, "version": 7, "assigned_users": [5]}),
        ("PATCH", "userstories/300", {"assigned_to": None, "version": 7, "assigned_users": []}),
    ]


async def test_a_refused_token_is_renewed_once(fake):
    fake.expire_first = True
    await taiga_mcp.add_comment("22", 42, "Hello")
    assert fake.logins == 2 and len(fake.writes) == 1


@pytest.mark.parametrize(("response", "error"), [
    (httpx.Response(301, headers={"location": "https://new.example.com/api/v1/auth"}), r"redirects to https://new\.example\.com\. Set TAIGA_BASE_URL to that"),
    (httpx.Response(200, text="<!doctype html>"), "is not Taiga's API"),
    (httpx.Response(404, text="Not found"), "Check TAIGA_BASE_URL"),
    (httpx.Response(401, json={}), "Check TAIGA_USERNAME and TAIGA_PASSWORD"),
    (httpx.ReadTimeout(""), "No answer from Taiga at https://taiga.example.com/api/v1/ to POST /auth: ReadTimeout"),
])
async def test_a_wrong_address_or_login_says_which_setting_to_check(settings, monkeypatch, response, error):
    def handle(request):
        if isinstance(response, Exception):
            raise response
        return response

    use(monkeypatch, handle)
    with pytest.raises(RuntimeError, match=error):
        await taiga_mcp.list_items("22", "issue")


def test_a_missing_or_malformed_setting_is_named(settings, monkeypatch):
    monkeypatch.setenv("TAIGA_BASE_URL", "taiga.example.com")
    with pytest.raises(RuntimeError, match="TAIGA_BASE_URL must start with https://"):
        taiga_mcp.Taiga()
    monkeypatch.setenv("TAIGA_USERNAME", "")
    monkeypatch.delenv("TAIGA_PASSWORD")
    with pytest.raises(RuntimeError, match=r"Not set: TAIGA_USERNAME, TAIGA_PASSWORD\."):
        taiga_mcp.Taiga()
