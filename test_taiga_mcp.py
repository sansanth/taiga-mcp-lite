"""The tools against a fake Taiga: what each sends, and that a stale login is renewed once."""

import io
import json
import sys
from email.parser import BytesParser
from email.policy import HTTP
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import taiga_mcp


def statuses(*names, closed):
    return [{"id": n, "name": name, "is_closed": name in closed, "order": n} for n, name in enumerate(names, 1)]


def member(id, name, username, is_active=True):
    return {"id": id, "full_name_display": name, "username": username, "is_active": is_active}


WEB = {
    "id": 22,
    "slug": "website-redesign",
    "name": "Website Redesign",
    "is_issues_activated": True,
    "is_backlog_activated": True,
    "is_kanban_activated": False,
    "my_permissions": ["view_issues", "view_us", "view_tasks"],
    # Taiga's default issue statuses include two closed ones.
    "issue_statuses": statuses("New", "Ready for test", "Closed", "Rejected", closed=("Closed", "Rejected")),
    "us_statuses": statuses("New", "Ready", "Done", closed=("Done",)),
    "task_statuses": statuses("New", "Closed", closed=("Closed",)),
    "issue_types": [{"id": 1, "name": "Bug"}],
    "severities": [{"id": 1, "name": "Minor"}, {"id": 2, "name": "Critical"}],
    "priorities": [{"id": 1, "name": "High"}, {"id": 2, "name": "Low"}],
    "milestones": [{"id": 1, "name": "Sprint 9"}],
    "members": [
        member(5, "John Carver", "john"),
        member(6, "Adam Hollis", "hollis"),
        member(7, "Adam Brierley", "adamb"),
        member(8, "Adam Quist", "quist", is_active=False),
        member(9, "Ann Lee", "ann"),
        member(10, "Ann Leeson", "leeson"),
    ],
}
DIGITS = {**WEB, "id": 4, "slug": "2026", "name": "2026"}
KANBAN = {
    **WEB,
    "id": 5,
    "slug": "support",
    "name": "Support",
    "is_issues_activated": False,
    "is_backlog_activated": False,
    "is_kanban_activated": True,
}
TWINS = [{**WEB, "id": 6, "slug": "ann-app", "name": "App"}, {**WEB, "id": 7, "slug": "bob-app", "name": "App"}]
HIDDEN = {**WEB, "id": 8, "slug": "hidden", "name": "Hidden", "my_permissions": ["view_us"]}
PUBLIC = {**WEB, "id": 99, "slug": "open-source", "name": "Open Source"}
MINE = [WEB, DIGITS, KANBAN, *TWINS, HIDDEN]

ITEM = {
    "project": 22,
    "subject": "Mic missing",
    "status": 1,
    "version": 7,
    "status_extra_info": {"name": "New"},
    "assigned_to": None,
    "milestone": None,
    "created_date": "2026-11-20T09:15:00Z",
    "modified_date": "2026-11-21T10:00:00Z",
}
ISSUE = {**ITEM, "id": 1028, "ref": 42, "type": 1, "severity": 1, "priority": 1}
STORY = {
    **ITEM,
    "id": 300,
    "ref": 50,
    "subject": "Checkout",
    "milestone": 1,
    "assigned_to": 5,
    "assigned_users": [5, 9],
    "assigned_to_extra_info": {"full_name_display": "John Carver"},
    "total_comments": 0,
}
TASK = {
    **ITEM,
    "id": 400,
    "ref": 51,
    "subject": "Card form",
    "user_story_extra_info": {"ref": 50, "subject": "Checkout"},
}
ISSUES = [
    {
        **ISSUE,
        "id": 1041,
        "ref": 41,
        "subject": "Login slow",
        "assigned_to": 11,
        "assigned_to_extra_info": {"full_name_display": "Ned Ashby"},
        "modified_date": "2026-12-02T08:00:00Z",
    },
    {**ISSUE, "id": 1040, "ref": 40, "subject": "Typo on home"},
    {**ISSUE, "id": 1039, "ref": 39, "subject": "Old bug", "status": 3, "status_extra_info": {"name": "Closed"}},
    {**ISSUE, "id": 1038, "ref": 38, "subject": "Not a bug", "status": 4, "status_extra_info": {"name": "Rejected"}},
]
ITEMS = {
    ("issues", 22): ISSUES,
    ("issues", 4): ISSUES[:1],
    ("issues", 99): ISSUES[:1],
    ("userstories", 22): [STORY],
    ("tasks", 22): [TASK],
}
ATTACHMENTS = [
    {"name": "gone.png", "size": 10, "url": "https://media.example.com/attachments/gone.png?token=abc"},
    {"name": "mic.png", "size": None, "url": "https://media.example.com/attachments/mic.png?token=abc"},
]
REFS = {42: {"issue": 1028}, 50: {"us": 300}, 51: {"task": 400}, 60: {"epic": 1}}


def entry(id, when, user, comment="", diff=None, edited=None, deleted=None):
    """A history entry as Taiga 6 gives it: ids are UUIDs there, and values_diff holds names, not ids."""
    pk, name = user
    return {
        "id": id,
        "created_at": when,
        "user": {"pk": pk, "name": name},
        "type": 1,
        "values_diff": diff or {},
        "comment": comment,
        "edit_comment_date": edited,
        "delete_comment_date": deleted,
        "diff": {"description": ["<p>raw</p>", "<p>blob</p>"]},
    }


JOHN, ADAM = (5, "John Carver"), (6, "Adam Hollis")  # John is the account the tools log in as
HISTORY = {
    "history/issue/1028": [
        entry("c2", "2026-11-22T09:30:00Z", ADAM, "Fixed?", edited="2026-11-22T10:00:00Z"),
        entry("h4", "2026-11-23T10:00:00Z", JOHN, "Old note", deleted="2026-11-23T11:00:00Z"),
        entry(
            "h3",
            "2026-11-20T10:00:00Z",
            ADAM,
            diff={"status": ["New", "Ready for test"], "assigned_to": [None, "John Carver"]},
        ),
        entry("c1", "2026-11-21T08:00:00Z", JOHN, "Seen on dev."),
        entry(
            "h5",
            "2026-11-24T10:00:00Z",
            ADAM,
            diff={"description_diff": "x", "attachments": {"new": [], "changed": [], "deleted": []}},
        ),
    ],
    "history/issue/1041": [
        entry("a1", "2026-11-24T09:00:00Z", ADAM, "Slow for me too."),
        entry("a2", "2026-11-25T14:05:00Z", JOHN, "Reopened: still slow."),
        entry("a3", "2026-11-26T08:00:00Z", JOHN, "Withdrawn", deleted="2026-11-26T09:00:00Z"),
        entry("a4", "2026-11-27T08:00:00Z", JOHN, diff={"status": ["Closed", "New"]}),
    ],
    "history/userstory/300": [
        entry(
            "s1",
            "2026-11-22T08:00:00Z",
            JOHN,
            diff={
                "assigned_users": ["John Carver", "John Carver, Ann Lee"],
                "assigned_to": ["John Carver", "John Carver"],
            },
        ),
    ],
}


def png(width, height):
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(out, format="PNG")
    return out.getvalue()


def form(request):
    """The fields of a multipart body: text as text, a file as (name, type, bytes)."""
    message = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content
    )
    fields = {}
    for part in message.iter_parts():
        payload = part.get_payload(decode=True)
        name = part.get_param("name", header="content-disposition")
        fields[name] = (
            (part.get_filename(), part.get_content_type(), payload) if part.get_filename() else payload.decode()
        )
    return fields


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("TAIGA_BASE_URL", "https://taiga.example.com")
    monkeypatch.setenv("TAIGA_USERNAME", "john")
    monkeypatch.setenv("TAIGA_PASSWORD", "secret")


@pytest.fixture
def fake(settings, monkeypatch):
    state = SimpleNamespace(
        writes=[],
        logins=0,
        expire_first=False,
        media_auth=[],
        media=b"\x89PNG",
        conf=None,
        conf_auth=[],
        history_reads=[],
        refuse=None,
    )

    def answer(method: str, path: str, query: dict, body: dict | None):
        if method != "GET":
            state.writes.append((method, path + (f"?{httpx.QueryParams(query)}" if query else ""), body))
            if path.endswith("/attachments"):
                name, _, data = body["attached_file"]
                return {
                    "name": name,
                    "size": len(data),
                    "url": f"https://taiga.example.com/media/attachments/9/{name}?token=abc#_taiga-refresh=def",
                }
            if path.startswith("history/"):
                return {}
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
            state.history_reads.append(path)
            entries = HISTORY.get(path, [])
            # Taiga's type=comment keeps the entries that carry a comment, deleted ones too.
            return [e for e in entries if e["comment"]] if query.get("type") == "comment" else entries
        if path in ("issues", "userstories", "tasks"):
            items = ITEMS.get((path, int(query["project"])), [])
            return [i for i in items if i["modified_date"] >= query.get("modified_date__gte", "")]
        return {"issues/1028": ISSUE, "userstories/300": STORY, "tasks/400": TASK}.get(path)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "media.example.com":
            state.media_auth.append(request.headers.get("Authorization"))
            return (
                httpx.Response(404)
                if request.url.path.endswith("gone.png")
                else httpx.Response(200, content=state.media)
            )
        if request.url.path == "/conf.json":
            state.conf_auth.append(request.headers.get("Authorization"))
            return httpx.Response(404, text="Not found") if state.conf is None else httpx.Response(200, json=state.conf)
        path = request.url.path.removeprefix("/api/v1/")
        if path == "auth":
            state.logins += 1
            return httpx.Response(200, json={"auth_token": f"t{state.logins}"})
        if request.headers.get("Authorization") == "Bearer t1" and state.expire_first:
            state.expire_first = False
            return httpx.Response(401, json={})
        if request.method != "GET" and state.refuse:
            return httpx.Response(state.refuse, text="<html>refused</html>")
        if request.headers.get("content-type", "").startswith("multipart/"):
            body = form(request)
        else:
            body = json.loads(request.content) if request.content else None
        found = answer(request.method, path, dict(request.url.params), body)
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
    with pytest.raises(ToolError, match=r"No user story status 'Rejected'\. Statuses: New, Ready, Done"):
        await taiga_mcp.list_items("22", "story", "Rejected")


async def test_a_long_list_is_cut_and_says_so(fake):
    listing = await taiga_mcp.list_items("22", "issue", "all", limit=1)
    assert listing.startswith("4 of 4 issues (all). Showing the newest 1: raise limit") and refs(listing) == ["#41"]
    assert "Showing" not in await taiga_mcp.list_items("22", "issue", "all", limit=4)


async def test_an_assignee_filter_matches_names_only_and_unassigned_exactly(fake):
    assert refs(await taiga_mcp.list_items("22", "issue", assigned_to="ned")) == [
        "#41"
    ]  # "ned" is also the end of "unassigned"
    assert refs(await taiga_mcp.list_items("22", "issue", assigned_to="unassigned")) == ["#40"]
    assert refs(await taiga_mcp.list_items("22", "story", assigned_to="ann lee")) == ["#50"]  # its second assignee
    assert refs(await taiga_mcp.list_items("22", "issue", search="LOGIN")) == ["#41"]


async def test_a_project_is_found_by_slug_name_or_id_and_digits_can_be_any_of_them(fake):
    for project in ("website-redesign", "Website redesign", "22"):
        assert (await taiga_mcp.taiga().project(project))["id"] == 22
    assert (await taiga_mcp.taiga().project("2026"))["id"] == 4
    for project in ("open-source", "99"):  # public, and not one of the account's own
        assert (await taiga_mcp.taiga().project(project))["id"] == 99
    with pytest.raises(ToolError, match="No project '12345'"):
        await taiga_mcp.taiga().project("12345")
    with pytest.raises(ToolError, match=r"2 projects are called 'App'\. Use the slug: ann-app, bob-app"):
        await taiga_mcp.taiga().project("App")


async def test_an_empty_list_says_why(fake):
    assert await taiga_mcp.list_items("support", "issue") == "Support has no issues: its issues module is off."
    assert await taiga_mcp.list_items("support", "story") == "Support has no user stories."
    with pytest.raises(ToolError, match="This account may not see the tasks of Hidden"):
        await taiga_mcp.list_items("hidden", "task")


async def test_a_number_finds_an_issue_a_story_or_a_task(fake):
    issue = (await taiga_mcp.get_item("22", 42))[0]
    assert (
        "#42 Mic missing\nIssue in Website Redesign | Sprint: none" in issue
        and "Type: Bug | Severity: Minor | Priority: High" in issue
    )
    story = (await taiga_mcp.get_item("22", 50))[0]
    assert (
        "Sprint: Sprint 9" in story
        and "Assigned: John Carver, Ann Lee" in story
        and "Tasks (1):\n- #51 [New] Card form" in story
    )
    task = (await taiga_mcp.get_item("22", 51))[0]
    assert "Task in Website Redesign" in task and "In story: #50 Checkout" in task
    with pytest.raises(ToolError, match="#60 is an epic"):
        await taiga_mcp.get_item("22", 60)
    with pytest.raises(ToolError, match="No issue, user story or task #9 in Website Redesign"):
        await taiga_mcp.get_item("22", 9)


async def test_an_attachment_that_cannot_be_fetched_is_noted_and_the_token_stays_on_taiga(fake):
    text, image = await taiga_mcp.get_item("22", 42)
    assert "- gone.png (10 bytes) (could not be loaded)" in text
    assert "- mic.png (0 bytes)" in text and image.data == b"\x89PNG"
    assert fake.media_auth == [None, None]


async def test_an_item_is_created_with_names_turned_into_ids(fake):
    assert (
        await taiga_mcp.create_item("22", "issue", " Mic missing ")
        == "Created issue #77 Mic missing in Website Redesign."
    )
    await taiga_mcp.create_item("22", "story", "Pay", "As a *buyer*", "ready", "hollis", ["shop"])
    await taiga_mcp.create_item("22", "task", "Card form", story=50, assigned_to="unassigned")
    assert fake.writes == [
        ("POST", "issues", {"project": 22, "subject": "Mic missing", "description": "", "tags": []}),
        (
            "POST",
            "userstories",
            {
                "project": 22,
                "subject": "Pay",
                "description": "As a *buyer*",
                "tags": ["shop"],
                "status": 2,
                "assigned_to": 6,
            },
        ),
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
        with pytest.raises(ToolError, match=error):
            await taiga_mcp.create_item(*args)
    assert fake.writes == []


async def test_a_comment_is_sent_exactly_with_the_items_version_and_nothing_else(fake):
    assert (
        await taiga_mcp.add_comment("22", 42, "Checked on dev.\n\nAttachments work.") == "Commented on #42 Mic missing."
    )
    await taiga_mcp.add_comment("22", 50, "Hello")
    assert fake.writes == [
        ("PATCH", "issues/1028", {"comment": "Checked on dev.\n\nAttachments work.", "version": 7}),
        ("PATCH", "userstories/300", {"comment": "Hello", "version": 7}),
    ]
    with pytest.raises(ToolError):
        await taiga_mcp.add_comment("22", 42, "  \n")
    assert len(fake.writes) == 2


async def test_a_status_is_found_by_name_among_those_of_the_items_kind(fake):
    assert await taiga_mcp.set_status("22", 42, "ready for TEST") == "Moved #42 from New to Ready for test."
    assert await taiga_mcp.set_status("22", 51, "Closed") == "Moved #51 from New to Closed."
    assert await taiga_mcp.set_status("22", 42, "New") == "#42 is already New."
    with pytest.raises(ToolError, match="New, Ready for test, Closed, Rejected"):
        await taiga_mcp.set_status("22", 42, "Done")
    assert fake.writes == [
        ("PATCH", "issues/1028", {"status": 2, "version": 7}),
        ("PATCH", "tasks/400", {"status": 2, "version": 7}),
    ]


async def test_an_item_is_assigned_by_part_of_a_name_and_two_matches_are_refused(fake):
    assert await taiga_mcp.assign_item("22", 42, "carver") == "Assigned #42 to John Carver (was unassigned)."
    with pytest.raises(ToolError, match=r"matches 2 members: Adam Brierley \(adamb\), Adam Hollis \(hollis\)\."):
        await taiga_mcp.assign_item("22", 42, "Adam")  # Adam Quist's account is deactivated
    with pytest.raises(ToolError, match="No member matches 'Quist'"):
        await taiga_mcp.assign_item("22", 42, "Quist")
    with pytest.raises(ToolError, match="No name given"):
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


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (
            httpx.Response(301, headers={"location": "https://new.example.com/api/v1/auth"}),
            r"redirects to https://new\.example\.com\. Set TAIGA_BASE_URL to that",
        ),
        (httpx.Response(200, text="<!doctype html>"), "is not Taiga's API"),
        (httpx.Response(404, text="Not found"), "Check TAIGA_BASE_URL"),
        (httpx.Response(401, json={}), "Check TAIGA_USERNAME and TAIGA_PASSWORD"),
        (httpx.ReadTimeout(""), "No answer from Taiga at https://taiga.example.com/api/v1/ to POST /auth: ReadTimeout"),
    ],
)
async def test_a_wrong_address_or_login_says_which_setting_to_check(settings, monkeypatch, response, error):
    def handle(request):
        if isinstance(response, Exception):
            raise response
        return response

    use(monkeypatch, handle)
    with pytest.raises(ToolError, match=error):
        await taiga_mcp.list_items("22", "issue")


def test_a_missing_or_malformed_setting_is_named(settings, monkeypatch):
    monkeypatch.setenv("TAIGA_BASE_URL", "taiga.example.com")
    with pytest.raises(ToolError, match="TAIGA_BASE_URL must start with https://"):
        taiga_mcp.Taiga()
    monkeypatch.setenv("TAIGA_USERNAME", "")
    monkeypatch.delenv("TAIGA_PASSWORD")
    with pytest.raises(ToolError, match=r"Not set: TAIGA_USERNAME, TAIGA_PASSWORD\."):
        taiga_mcp.Taiga()


async def test_a_file_is_uploaded_to_the_item_and_an_image_comes_back_as_markdown_with_its_whole_link(fake, tmp_path):
    shot = tmp_path / "mic [1].png"
    shot.write_bytes(b"\x89PNG data")
    result = await taiga_mcp.attach_file("22", 42, str(shot), "Before the fix")
    assert result == (
        "Attached mic [1].png (9 bytes) to #42 Mic missing.\n"
        # the token and the fragment Taiga's page renews it with are both kept
        "To show it in a comment or description: "
        "![mic \\[1\\].png](https://taiga.example.com/media/attachments/9/mic [1].png?token=abc#_taiga-refresh=def)"
    )
    notes = tmp_path / "notes.txt"
    notes.write_text("steps")
    assert await taiga_mcp.attach_file("22", 51, str(notes)) == "Attached notes.txt (5 bytes) to #51 Card form."
    assert fake.writes == [
        (
            "POST",
            "issues/attachments",
            {
                "project": "22",
                "object_id": "1028",
                "description": "Before the fix",
                "attached_file": ("mic [1].png", "image/png", b"\x89PNG data"),
            },
        ),
        (
            "POST",
            "tasks/attachments",
            {
                "project": "22",
                "object_id": "400",
                "description": "",
                "attached_file": ("notes.txt", "text/plain", b"steps"),
            },
        ),
    ]
    assert fake.conf_auth == [None]  # the site's settings are read once, and without the login


async def test_a_file_that_is_not_regular_or_too_big_is_not_uploaded(fake, tmp_path):
    with pytest.raises(ToolError, match="is not a regular file"):
        await taiga_mcp.attach_file("22", 42, str(tmp_path))
    with pytest.raises(ToolError, match="No file at"):
        await taiga_mcp.attach_file("22", 42, str(tmp_path / "missing.png"))
    big = tmp_path / "big.mov"
    with big.open("wb") as f:
        f.truncate(10 * 1024 * 1024 + 1)
    with pytest.raises(
        ToolError, match=r"big\.mov is 10485761 bytes, over the upload limit of 10485760 bytes \(10 MB\)"
    ):
        await taiga_mcp.attach_file("22", 42, str(big))
    assert fake.writes == []


async def test_a_hidden_file_or_one_in_a_hidden_folder_is_not_uploaded_even_through_a_link(fake, tmp_path):
    (tmp_path / ".ssh").mkdir()
    key = tmp_path / ".ssh" / "id_ed25519"
    key.write_text("secret")
    env = tmp_path / ".env"
    env.write_text("TAIGA_PASSWORD=secret")
    link = tmp_path / "screenshot.png"
    link.symlink_to(key)
    for path in (key, env, link, tmp_path / "x" / ".." / ".env"):
        with pytest.raises(ToolError, match="is a hidden file or in a hidden folder, and is not uploaded"):
            await taiga_mcp.attach_file("22", 42, str(path))
    assert fake.writes == []


async def test_the_sites_own_upload_limit_wins_over_the_default(fake, tmp_path):
    fake.conf = {"maxUploadFileSize": 100}
    (tmp_path / "ok.txt").write_bytes(b"x" * 100)
    (tmp_path / "over.txt").write_bytes(b"x" * 101)
    await taiga_mcp.attach_file("22", 42, str(tmp_path / "ok.txt"))
    with pytest.raises(ToolError, match="over the upload limit of 100 bytes"):
        await taiga_mcp.attach_file("22", 42, str(tmp_path / "over.txt"))
    assert len(fake.writes) == 1


async def test_a_file_taiga_finds_too_big_is_said_so_plainly(fake, tmp_path):
    fake.refuse = 413
    (tmp_path / "a.txt").write_text("x")
    with pytest.raises(ToolError, match=r"^Taiga refused a\.txt \(1 bytes\) as too large\.$"):
        await taiga_mcp.attach_file("22", 42, str(tmp_path / "a.txt"))


async def test_each_comment_is_shown_with_its_id_and_a_deleted_one_not_at_all(fake):
    text = (await taiga_mcp.get_item("22", 42))[0]
    assert (
        "Comments (2, oldest first):\n"
        "- 2026-11-21T08:00 UTC, John Carver [id c1]: Seen on dev.\n"
        "- 2026-11-22T09:30 UTC, Adam Hollis (edited) [id c2]: Fixed?\n"
    ) in text
    assert "Old note" not in text


async def test_the_accounts_own_comment_is_edited_or_deleted_by_its_id(fake):
    assert (
        await taiga_mcp.edit_comment("22", 42, " c1 ", "Seen on dev and prod.")
        == "Edited comment c1 on #42 Mic missing."
    )
    assert await taiga_mcp.delete_comment("22", 42, "c1") == "Deleted comment c1 on #42 Mic missing."
    assert fake.writes == [
        ("POST", "history/issue/1028/edit_comment?id=c1", {"comment": "Seen on dev and prod."}),
        ("POST", "history/issue/1028/delete_comment?id=c1", None),
    ]


async def test_a_comment_that_is_someone_elses_gone_or_unknown_is_not_changed(fake):
    for call, error in (
        (
            taiga_mcp.edit_comment("22", 42, "c2", "x"),
            r"^Comment c2 on #42 is by Adam Hollis\. Only this account's own comments can be changed\.$",
        ),
        (taiga_mcp.delete_comment("22", 42, "c2"), "Only this account's own comments can be changed"),
        (taiga_mcp.delete_comment("22", 42, "h4"), "Comment h4 on #42 has been deleted"),
        (
            taiga_mcp.delete_comment("22", 42, "h3"),
            "#42 has no comment 'h3'. get_item lists each comment with its id",
        ),  # a status change
        (taiga_mcp.edit_comment("22", 42, "c1", " "), "The comment is empty. To remove it, use delete_comment"),
    ):
        with pytest.raises(ToolError, match=error):
            await call
    assert fake.writes == []


async def test_taiga_refusing_a_comment_change_is_said_plainly(fake):
    fake.refuse = 403
    with pytest.raises(
        ToolError, match=r"^Taiga refused: only this account's own comments can be changed, and c1 is not one\.$"
    ):
        await taiga_mcp.delete_comment("22", 42, "c1")


async def test_an_update_sends_every_change_and_the_comment_in_one_patch_with_the_version(fake):
    result = await taiga_mcp.update_item(
        "22",
        42,
        comment="Fixed on dev.",
        status="ready for test",
        assigned_to="carver",
        subject=" Mic gone ",
        description="Steps",
        tags=["audio"],
        severity="critical",
        priority="LOW",
    )
    assert result == (
        "Updated #42 Mic missing: status from New to Ready for test; assigned to John Carver (was unassigned); "
        "severity from Minor to Critical; priority from High to Low; title to 'Mic gone'; description replaced; "
        "tags set to audio; commented."
    )
    await taiga_mcp.update_item("22", 50, comment="Over to nobody", assigned_to="unassigned", tags=[])
    assert fake.writes == [
        (
            "PATCH",
            "issues/1028",
            {
                "version": 7,
                "status": 2,
                "assigned_to": 5,
                "severity": 2,
                "priority": 2,
                "subject": "Mic gone",
                "description": "Steps",
                "tags": ["audio"],
                "comment": "Fixed on dev.",
            },
        ),
        (
            "PATCH",
            "userstories/300",
            {"version": 7, "assigned_to": None, "assigned_users": [], "tags": [], "comment": "Over to nobody"},
        ),
    ]


async def test_an_update_that_cannot_be_made_as_asked_changes_nothing(fake):
    for error, args in (
        (
            r"matches 2 members: Adam Brierley \(adamb\), Adam Hollis \(hollis\)",
            {"assigned_to": "Adam", "comment": "x"},
        ),
        ("No priority 'Urgent'. Priorities: High, Low", {"priority": "Urgent", "comment": "x"}),
        ("No issue status 'Done'", {"status": "Done", "comment": "x"}),
        ("Nothing to change", {}),
        ("The comment is empty", {"comment": " "}),
        ("The subject is empty", {"subject": ""}),
        ('No name given in assigned_to. Use "unassigned"', {"assigned_to": " "}),
    ):
        with pytest.raises(ToolError, match=error):
            await taiga_mcp.update_item("22", 42, **args)
    with pytest.raises(ToolError, match="#51 is a task: only an issue has a severity and a priority"):
        await taiga_mcp.update_item("22", 51, severity="Minor")
    assert fake.writes == []


async def test_a_wide_image_is_shrunk_to_the_width_asked_and_zero_keeps_it_whole(fake):
    from PIL import Image

    fake.media = png(1400, 200)
    _, image = await taiga_mcp.get_item("22", 42)
    assert Image.open(io.BytesIO(image.data)).size == (700, 100)
    _, image = await taiga_mcp.get_item("22", 42, max_image_width=350)
    assert Image.open(io.BytesIO(image.data)).size == (350, 50)
    _, image = await taiga_mcp.get_item("22", 42, max_image_width=0)
    assert image.data == fake.media
    fake.media = png(300, 40)
    assert (await taiga_mcp.get_item("22", 42))[1].data == fake.media  # narrow enough already


async def test_without_pillow_an_image_comes_whole_with_a_note(fake, monkeypatch):
    fake.media = png(1400, 200)
    monkeypatch.setitem(sys.modules, "PIL", None)
    text, image = await taiga_mcp.get_item("22", 42)
    assert image.data == fake.media
    assert "Images are at their own size: shrinking them needs Pillow (pip install 'taiga-mcp-lite[images]')." in text
    assert "Pillow" not in (await taiga_mcp.get_item("22", 42, max_image_width=0))[0]


async def test_statuses_are_listed_in_taigas_order_with_the_closed_ones_marked(fake):
    assert await taiga_mcp.list_statuses("website-redesign", "issue") == (
        "Issue statuses in Website Redesign:\n- New\n- Ready for test\n- Closed (closed)\n- Rejected (closed)"
    )
    assert (
        await taiga_mcp.list_statuses("22", "story")
        == "User story statuses in Website Redesign:\n- New\n- Ready\n- Done (closed)"
    )


async def test_members_are_listed_by_name_with_their_username_and_deactivated_ones_marked(fake):
    assert await taiga_mcp.list_members("22") == (
        "Members of Website Redesign (6):\n- Adam Brierley (adamb)\n- Adam Hollis (hollis)\n"
        "- Adam Quist (quist) (deactivated)\n- Ann Lee (ann)\n- Ann Leeson (leeson)\n- John Carver (john)"
    )


async def test_the_history_shows_status_assignee_and_comment_changes_oldest_first_and_nothing_else(fake):
    assert await taiga_mcp.get_history("22", 42) == (
        "#42 Mic missing: 4 status, assignee and comment changes, oldest first.\n"
        "- 2026-11-20T10:00 UTC, Adam Hollis: status from New to Ready for test; "
        "assignee from unassigned to John Carver\n"
        "- 2026-11-21T08:00 UTC, John Carver: comment [id c1]: Seen on dev.\n"
        "- 2026-11-22T09:30 UTC, Adam Hollis: comment (edited) [id c2]: Fixed?\n"
        "- 2026-11-23T10:00 UTC, John Carver: a comment [id h4], deleted 2026-11-23T11:00 UTC"
    )
    # A story's assignees are all named, from assigned_users rather than its main assignee.
    assert (await taiga_mcp.get_history("22", 50)).endswith(
        "- 2026-11-22T08:00 UTC, John Carver: assignee from John Carver to John Carver, Ann Lee"
    )


async def test_a_listing_shows_each_items_comments_and_the_time_of_the_last(fake):
    lines = (await taiga_mcp.list_items("22", "issue", "all")).splitlines()
    assert lines[1].endswith(
        "| updated 2026-12-02 | 2 comments, last 2026-11-25T14:05 UTC"
    )  # the deleted one is not counted
    assert lines[2].endswith("| no comments")
    assert (await taiga_mcp.list_items("22", "story")).endswith("| no comments")
    assert "history/userstory/300" not in fake.history_reads  # a story's total_comments of 0 is taken at its word


async def test_a_listing_can_keep_to_items_changed_since_a_date(fake):
    listing = await taiga_mcp.list_items("22", "issue", "all", updated_since="2026-12-01")
    assert listing.startswith("1 of 1 issues (all, changed since 2026-12-01).") and refs(listing) == ["#41"]
    assert await taiga_mcp.list_items("22", "issue", updated_since="2027-01-01T00:00:00Z") == (
        "No issue in Website Redesign has changed since 2027-01-01T00:00:00Z."
    )
    with pytest.raises(ToolError, match="updated_since must be an ISO date such as 2026-12-01"):
        await taiga_mcp.list_items("22", "issue", updated_since="last week")


async def test_a_refusal_reaches_the_assistant_word_for_word(fake):
    # mcp shows the assistant only a ToolError's message; any other exception arrives as a bare "Error executing tool".
    with pytest.raises(
        ToolError, match=r"Error executing tool list_items: No project 'nope'\. This account's projects"
    ):
        await taiga_mcp.mcp.call_tool("list_items", {"project": "nope", "kind": "issue"})


def test_one_client_serves_every_call(settings, monkeypatch):
    monkeypatch.setattr(taiga_mcp, "_taiga", None)
    assert taiga_mcp.taiga() is taiga_mcp.taiga()


async def test_read_only_names_every_tool_that_writes():
    writes = {t.name for t in await taiga_mcp.mcp.list_tools() if not t.annotations.read_only_hint}
    assert writes == set(taiga_mcp.WRITE_TOOLS)


@pytest.mark.parametrize(
    ("value", "removed"),
    [("", []), ("0", []), ("1", list(taiga_mcp.WRITE_TOOLS)), (" Yes ", list(taiga_mcp.WRITE_TOOLS))],
)
def test_read_only_leaves_out_the_tools_that_write(monkeypatch, value, removed):
    monkeypatch.setenv("TAIGA_READ_ONLY", value)
    gone: list[str] = []
    monkeypatch.setattr(taiga_mcp.mcp, "remove_tool", gone.append)
    monkeypatch.setattr(taiga_mcp.mcp, "run", lambda: None)
    taiga_mcp.main()
    assert gone == removed


def test_an_unclear_read_only_setting_stops_the_server(monkeypatch):
    monkeypatch.setenv("TAIGA_READ_ONLY", "ture")
    monkeypatch.setattr(taiga_mcp.mcp, "run", lambda: pytest.fail("the server started"))
    with pytest.raises(RuntimeError, match="TAIGA_READ_ONLY is 'ture'"):
        taiga_mcp.main()
