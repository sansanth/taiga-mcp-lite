"""A small Taiga MCP server: list issues, user stories and tasks, read one with its comments and screenshots, create, comment,
change status, assign.

Runs over stdio, started by the MCP client when needed, so there is no server to keep alive and no open port. The Taiga login
comes from TAIGA_BASE_URL, TAIGA_USERNAME and TAIGA_PASSWORD, set by the client or in a .env beside this file, and is never
returned by a tool.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

import httpx
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from pydantic import Field

load_dotenv(Path(__file__).with_name(".env"))
# httpx logs each request's address, and an attachment's carries its access token.
logging.getLogger("httpx").setLevel(logging.WARNING)

MAX_IMAGES = 6
MAX_IMAGE_BYTES = 4 * 1024 * 1024
IMAGE_TYPES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif", ".webp": "webp"}
NOBODY = ("unassigned", "nobody", "none")
SETTINGS = ("TAIGA_BASE_URL", "TAIGA_USERNAME", "TAIGA_PASSWORD")


class Kind(NamedTuple):
    """Where Taiga keeps one kind of item, and what it calls it there."""

    label: str
    plural: str
    path: str
    resolver: str
    history: str
    statuses: str
    permission: str
    modules: tuple[str, ...]


KINDS = {
    "issue": Kind("issue", "issues", "issues", "issue", "issue", "issue_statuses", "view_issues", ("issues",)),
    "story": Kind("user story", "user stories", "userstories", "us", "userstory", "us_statuses", "view_us", ("backlog", "kanban")),
    "task": Kind("task", "tasks", "tasks", "task", "task", "task_statuses", "view_tasks", ("backlog", "kanban")),
}
KindName = Literal["issue", "story", "task"]


class TaigaError(RuntimeError):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def _api_root(base: str) -> str:
    base = base.strip().rstrip("/")
    if not base.lower().startswith(("http://", "https://")):
        raise RuntimeError(f"TAIGA_BASE_URL must start with https:// or http://, and is {base!r}.")
    return base if "/api/v" in base else f"{base}/api/v1"


class Taiga:
    """Taiga's REST API with one login, renewed once when Taiga refuses the token."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        missing = [name for name in SETTINGS if not os.environ.get(name)]
        if missing:
            raise RuntimeError(f"Not set: {', '.join(missing)}. Set them in the MCP client's configuration for this server.")
        self._client = httpx.AsyncClient(
            base_url=_api_root(os.environ["TAIGA_BASE_URL"]), timeout=30.0, transport=transport,
            headers={"Accept": "application/json", "x-disable-pagination": "True"},
        )
        self._token: str | None = None

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            r = await self._client.request(method, path, **kwargs)
        except httpx.TransportError as e:
            raise RuntimeError(f"No answer from Taiga at {self._client.base_url} to {method} {path}: {str(e) or type(e).__name__}.") from e
        if r.has_redirect_location:
            target = str(r.url.join(r.headers["location"])).split("/api/v")[0]
            raise RuntimeError(f"{self._client.base_url} redirects to {target}. Set TAIGA_BASE_URL to that.")
        return r

    def _json(self, r: httpx.Response) -> Any:
        try:
            return r.json()
        except ValueError:
            raise RuntimeError(
                f"{self._client.base_url} is not Taiga's API: it did not answer with JSON. Check TAIGA_BASE_URL (Taiga's own cloud is https://api.taiga.io)."
            ) from None

    async def _login(self) -> None:
        r = await self._send("POST", "/auth", json={"type": "normal", "username": os.environ["TAIGA_USERNAME"], "password": os.environ["TAIGA_PASSWORD"]})
        if r.status_code in (400, 401, 403):
            raise RuntimeError(f"Taiga refused the login ({r.status_code}). Check TAIGA_USERNAME and TAIGA_PASSWORD.")
        if r.status_code >= 400:
            raise RuntimeError(f"The login at {r.url} failed ({r.status_code}). Check TAIGA_BASE_URL, and that Taiga is up.")
        self._token = self._json(r)["auth_token"]

    async def call(self, method: str, path: str, **kwargs: Any) -> Any:
        for attempt in (1, 2):
            if self._token is None:
                await self._login()
            r = await self._send(method, path, headers={"Authorization": f"Bearer {self._token}"}, **kwargs)
            if r.status_code == 401 and attempt == 1:
                self._token = None
                continue
            if r.status_code >= 400:
                raise TaigaError(f"Taiga {method} {path} failed ({r.status_code}): {r.text[:300]}", r.status_code)
            return self._json(r) if r.content else None
        raise AssertionError("unreachable")

    async def download(self, url: str) -> bytes:
        # Media can be on another host (S3, a CDN), and its URL carries its own access token.
        ours = httpx.URL(url).host == self._client.base_url.host
        r = await self._client.get(url, headers={"Authorization": f"Bearer {self._token}"} if self._token and ours else None)
        r.raise_for_status()
        return r.content

    async def project(self, project: str) -> dict:
        """A project with its statuses and members: one of the account's own by slug, name or id, or a public one by slug or id."""
        wanted = project.strip().lower()
        me = (await self.call("GET", "/users/me"))["id"]
        mine = await self.call("GET", "/projects", params={"member": me})
        found = [p for p in mine if p["slug"].lower() == wanted] or [p for p in mine if p["name"].lower() == wanted]
        if len(found) > 1:
            raise ValueError(f"{len(found)} projects are called {project!r}. Use the slug: {', '.join(sorted(p['slug'] for p in found))}.")
        if found:
            return await self.call("GET", f"/projects/{found[0]['id']}")
        # A slug can be all digits too, so it is tried before the id.
        lookups: list[tuple[str, dict]] = [("/projects/by_slug", {"slug": wanted})]
        if wanted.isdecimal():
            lookups.append((f"/projects/{int(wanted)}", {}))
        for path, params in lookups:
            try:
                return await self.call("GET", path, params=params)
            except TaigaError as e:
                if e.status not in (403, 404):
                    raise
        names = ", ".join(sorted(p["name"] for p in mine)) or "none"
        raise ValueError(f"No project {project!r}. This account's projects: {names}. A public project it is not a member of is found by its slug or id.")

    async def item(self, project: str, ref: int) -> tuple[dict, Kind, dict]:
        """The project, the kind and the item with this number. Taiga numbers all of a project's items in one sequence."""
        p = await self.project(project)
        found = await self.call("GET", "/resolver", params={"project": p["slug"], "ref": ref})
        for kind in KINDS.values():
            if kind.resolver in found:
                return p, kind, await self.call("GET", f"/{kind.path}/{found[kind.resolver]}")
        if "epic" in found:
            raise ValueError(f"#{ref} is an epic. Only issues, user stories and tasks are supported.")
        raise ValueError(f"No issue, user story or task #{ref} in {p['name']} that this account can see.")


_taiga: Taiga | None = None


def taiga() -> Taiga:
    global _taiga  # one client per process: the MCP client starts one server per session
    if _taiga is None:
        _taiga = Taiga()
    return _taiga


def _person(info: dict | None) -> str:
    return (info or {}).get("full_name_display") or "unassigned"


def _assignees(project: dict, item: dict) -> list[str]:
    """Who an item is assigned to. Only a user story can have several people: its main assignee, then the others."""
    main = item.get("assigned_to")
    names = [_person(item.get("assigned_to_extra_info"))] if main else []
    members = {m["id"]: m["full_name_display"] for m in project["members"]}
    return names + [members.get(u, "a former member") for u in sorted(item.get("assigned_users") or []) if u != main]


def _status_name(item: dict) -> str:
    return (item.get("status_extra_info") or {}).get("name") or "no status"


def _find_status(project: dict, kind: Kind, name: str) -> dict:
    statuses = project[kind.statuses] or []
    for status in statuses:
        if status["name"].lower() == name.strip().lower():
            return status
    raise ValueError(f"No {kind.label} status {name!r}. Statuses: {', '.join(s['name'] for s in statuses)}.")


def _find_member(project: dict, person: str) -> dict:
    wanted = person.strip().lower()
    members = [m for m in project["members"] if m["is_active"]]
    found = [m for m in members if wanted in (m["full_name_display"].lower(), m["username"].lower())]
    found = found or [m for m in members if wanted in m["full_name_display"].lower()]
    if not found:
        raise ValueError(f"No member matches {person!r}. Members: {', '.join(sorted(m['full_name_display'] for m in members))}.")
    if len(found) > 1:
        names = ", ".join(sorted(f"{m['full_name_display']} ({m['username']})" for m in found))
        raise ValueError(f"{person!r} matches {len(found)} members: {names}. Give more of the name, or the username.")
    return found[0]


def _module_off(project: dict, kind: Kind) -> str | None:
    if any(project[f"is_{module}_activated"] for module in kind.modules):
        return None
    return f"{project['name']} has no {kind.plural}: its {' and '.join(kind.modules)} {'modules are' if len(kind.modules) > 1 else 'module is'} off."


mcp = FastMCP("taiga")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def list_items(
    project: str, kind: KindName, status: str = "open", assigned_to: str | None = None, search: str | None = None,
    limit: Annotated[int, Field(ge=1, le=500)] = 50,
) -> str:
    """List a project's issues, user stories or tasks, newest number first.

    project: its slug, name or id (e.g. "website-redesign" or "Website Redesign").
    kind: "issue", "story" (a user story) or "task".
    status: "open" (every status Taiga does not count as closed), "closed" (every status it does), "all", or one status's name
    such as "Ready for test".
    assigned_to: part of an assignee's name, or "unassigned".
    search: words that must appear in the subject, as written.
    limit: how many to show; the first line says how many matched.
    """
    t, k = taiga(), KINDS[kind]
    p = await t.project(project)
    wanted = status.strip().lower()
    statuses = p[k.statuses] or []
    closed = {s["id"] for s in statuses if s["is_closed"]}
    named = None if wanted in ("open", "closed", "all") else _find_status(p, k, status)["id"]
    items = await t.call("GET", f"/{k.path}", params={"project": p["id"]})
    if not items:
        if k.permission not in p["my_permissions"]:
            raise ValueError(f"This account may not see the {k.plural} of {p['name']}.")
        return _module_off(p, k) or f"{p['name']} has no {k.plural}."
    who = (assigned_to or "").strip().lower()

    def keep(item: dict) -> bool:
        if wanted in ("open", "closed") and (item["status"] in closed) != (wanted == "closed"):
            return False
        if named is not None and item["status"] != named:
            return False
        names = _assignees(p, item)
        if who in NOBODY and names:
            return False
        if who and who not in NOBODY and not any(who in name.lower() for name in names):
            return False
        return not search or search.strip().lower() in item["subject"].lower()

    rows = sorted((i for i in items if keep(i)), key=lambda i: i["ref"], reverse=True)
    lines = [f"{len(rows)} of {len(items)} {k.plural} ({status})."]
    if len(rows) > limit:
        lines[0] += f" Showing the newest {limit}: raise limit for more, or narrow it with status, assigned_to or search."
    for i in rows[:limit]:
        line = f"#{i['ref']} [{_status_name(i)}] {i['subject']} | {', '.join(_assignees(p, i)) or 'unassigned'}"
        if i.get("user_story_extra_info"):
            line += f" | in story #{i['user_story_extra_info']['ref']}"
        lines.append(f"{line} | by {_person(i.get('owner_extra_info'))} | updated {i['modified_date'][:10]}")
    return "\n".join(lines)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def get_item(project: str, ref: int) -> list:
    """Read one issue, user story or task by its number (#42 is ref 42): its details, description, every comment, a story's tasks,
    and its image attachments as images."""
    t = taiga()
    p, k, i = await t.item(project, ref)
    history = await t.call("GET", f"/history/{k.history}/{i['id']}")
    attachments = await t.call("GET", f"/{k.path}/attachments", params={"object_id": i["id"], "project": p["id"]})

    def name(options: str, key: str) -> str:
        return next((o["name"] for o in p[options] or [] if o["id"] == i[key]), "none")

    tags = ", ".join(tag[0] if isinstance(tag, list) else tag for tag in i.get("tags") or []) or "none"
    lines = [
        f"#{i['ref']} {i['subject']}",
        f"{k.label.capitalize()} in {p['name']} | Sprint: {name('milestones', 'milestone')} | Tags: {tags}",
        f"Status: {_status_name(i)} | Assigned: {', '.join(_assignees(p, i)) or 'unassigned'}"
        f" | Created by: {_person(i.get('owner_extra_info'))} | Created: {i['created_date'][:16]} UTC | Updated: {i['modified_date'][:16]} UTC",
    ]
    if k is KINDS["issue"]:
        lines.append(f"Type: {name('issue_types', 'type')} | Severity: {name('severities', 'severity')} | Priority: {name('priorities', 'priority')}")
    if i.get("user_story_extra_info"):
        lines.append(f"In story: #{i['user_story_extra_info']['ref']} {i['user_story_extra_info']['subject']}")
    if i.get("is_blocked"):
        lines.append(f"Blocked: {(i.get('blocked_note') or '').strip() or 'no reason given'}")
    lines += ["", "Description:", (i.get("description") or "").strip() or "(empty)", ""]
    if k is KINDS["story"]:
        tasks = await t.call("GET", "/tasks", params={"project": p["id"], "user_story": i["id"]})
        lines.append(f"Tasks ({len(tasks)}):")
        lines += [f"- #{s['ref']} [{_status_name(s)}] {s['subject']} | {_person(s.get('assigned_to_extra_info'))}" for s in sorted(tasks, key=lambda s: s["ref"])]
        lines.append("")
    comments = sorted((h for h in history if h.get("comment") and not h.get("delete_comment_date")), key=lambda h: h["created_at"])
    lines.append(f"Comments ({len(comments)}, oldest first):")
    lines += [f"- {h['created_at'][:16]} UTC, {h['user']['name']}: {h['comment'].strip()}" for h in comments]
    lines += ["", f"Attachments ({len(attachments)}):"]
    images: list = []
    for a in attachments:
        size = a.get("size") or 0
        line = f"- {a['name']} ({size} bytes)"
        image_type = IMAGE_TYPES.get(Path(a["name"]).suffix.lower())
        if image_type and len(images) < MAX_IMAGES and size <= MAX_IMAGE_BYTES:
            try:
                images.append(Image(data=await t.download(a["url"]), format=image_type))
            except httpx.HTTPError:
                line += " (could not be loaded)"
        lines.append(line)
    return ["\n".join(lines), *images]


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False))
async def create_item(
    project: str, kind: KindName, subject: str, description: str = "", status: str | None = None, assigned_to: str | None = None,
    tags: list[str] | None = None, story: int | None = None,
) -> str:
    """Create an issue, a user story or a task, under the configured Taiga account.

    kind: "issue", "story" (a user story) or "task".
    description: Markdown.
    status: a status's name; the project's default when left out.
    assigned_to: part of a member's name, or their username.
    story: for a task, the number of the user story it belongs to.
    """
    if not subject.strip():
        raise ValueError("The subject is empty.")
    if story is not None and kind != "task":
        raise ValueError("Only a task belongs to a user story.")
    t, k = taiga(), KINDS[kind]
    p = await t.project(project)
    off = _module_off(p, k)
    if off:
        raise ValueError(off)
    body: dict[str, Any] = {"project": p["id"], "subject": subject.strip(), "description": description, "tags": tags or []}
    if status:
        body["status"] = _find_status(p, k, status)["id"]
    if assigned_to and assigned_to.strip().lower() not in NOBODY:
        body["assigned_to"] = _find_member(p, assigned_to)["id"]
    if story is not None:
        _, parent_kind, parent = await t.item(project, story)
        if parent_kind is not KINDS["story"]:
            raise ValueError(f"#{story} is not a user story but {'an issue' if parent_kind is KINDS['issue'] else 'a task'}.")
        body["user_story"] = parent["id"]
    i = await t.call("POST", f"/{k.path}", json=body)
    return f"Created {k.label} #{i['ref']} {i['subject']} in {p['name']}."


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False))
async def add_comment(project: str, ref: int, comment: str) -> str:
    """Post a comment on an issue, user story or task, under the configured Taiga account. Changes nothing else on it. Posts exactly
    the text given."""
    if not comment.strip():
        raise ValueError("The comment is empty.")
    t = taiga()
    _, k, i = await t.item(project, ref)
    await t.call("PATCH", f"/{k.path}/{i['id']}", json={"comment": comment, "version": i["version"]})
    return f"Commented on #{i['ref']} {i['subject']}."


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
async def set_status(project: str, ref: int, status: str) -> str:
    """Move an issue, user story or task to another status, by the status's name as Taiga shows it (e.g. "Ready for test"). Each kind
    has its own statuses."""
    t = taiga()
    p, k, i = await t.item(project, ref)
    match = _find_status(p, k, status)
    before = _status_name(i)
    if match["id"] == i["status"]:
        return f"#{i['ref']} is already {before}."
    await t.call("PATCH", f"/{k.path}/{i['id']}", json={"status": match["id"], "version": i["version"]})
    return f"Moved #{i['ref']} from {before} to {match['name']}."


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
async def assign_item(project: str, ref: int, person: str) -> str:
    """Assign an issue, user story or task to one of the project's members, found by part of their name (e.g. "Maria") or their
    username, in place of whoever has it. "unassigned" takes the assignee off. Two or more members matching is refused, naming
    them, so the right one can be given."""
    wanted = person.strip().lower()
    if not wanted:
        raise ValueError('No name given. Use "unassigned" to take the assignee off.')
    t = taiga()
    p, k, i = await t.item(project, ref)
    member = None if wanted in NOBODY else _find_member(p, person)
    before = _assignees(p, i)
    user_id = member["id"] if member else None
    if user_id == i.get("assigned_to") and len(before) == (1 if member else 0):
        return f"#{i['ref']} is already {f'assigned to {before[0]}' if member else 'unassigned'}."
    change: dict[str, Any] = {"assigned_to": user_id, "version": i["version"]}
    if k is KINDS["story"]:
        # Taiga keeps a story's other assignees unless they are replaced too.
        change["assigned_users"] = [user_id] if member else []
    await t.call("PATCH", f"/{k.path}/{i['id']}", json=change)
    was = ", ".join(before) or "unassigned"
    if member is None:
        return f"Unassigned #{i['ref']} (was {was})."
    return f"Assigned #{i['ref']} to {member['full_name_display']} (was {was})."


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
