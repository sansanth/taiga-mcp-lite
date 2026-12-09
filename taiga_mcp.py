"""A small Taiga MCP server: list issues, user stories and tasks, read one with its comments, screenshots and history,
create, comment, edit or delete the account's own comments, attach files, change status, assign, and change several
fields at once.

Runs over stdio, started by the MCP client when needed, so there is no server to keep alive and no open port. The Taiga
login comes from TAIGA_BASE_URL, TAIGA_USERNAME and TAIGA_PASSWORD, set by the client or in a .env beside this file, and
is never returned by a tool. TAIGA_READ_ONLY=1 leaves out the tools that write.
"""

from __future__ import annotations

import asyncio
import io
import logging
import mimetypes
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

import httpx
from dotenv import load_dotenv
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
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
WRITE_TOOLS = (
    "create_item",
    "add_comment",
    "set_status",
    "assign_item",
    "update_item",
    "attach_file",
    "edit_comment",
    "delete_comment",
)
# Taiga's web app refuses bigger files unless its conf.json sets maxUploadFileSize.
DEFAULT_UPLOAD_LIMIT = 10 * 1024 * 1024
IMAGE_WIDTH = 700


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
    "story": Kind(
        "user story", "user stories", "userstories", "us", "userstory", "us_statuses", "view_us", ("backlog", "kanban")
    ),
    "task": Kind("task", "tasks", "tasks", "task", "task", "task_statuses", "view_tasks", ("backlog", "kanban")),
}
KindName = Literal["issue", "story", "task"]
Json = dict[str, Any]  # an object as Taiga sends it


class TaigaError(ToolError):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def _api_root(base: str) -> str:
    base = base.strip().rstrip("/")
    if not base.lower().startswith(("http://", "https://")):
        raise ToolError(f"TAIGA_BASE_URL must start with https:// or http://, and is {base!r}.")
    return base if "/api/v" in base else f"{base}/api/v1"


class Taiga:
    """Taiga's REST API with one login, renewed once when Taiga refuses the token."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        missing = [name for name in SETTINGS if not os.environ.get(name)]
        if missing:
            raise ToolError(
                f"Not set: {', '.join(missing)}. Set them in the MCP client's configuration for this server."
            )
        self._client = httpx.AsyncClient(
            base_url=_api_root(os.environ["TAIGA_BASE_URL"]),
            timeout=30.0,
            transport=transport,
            headers={"Accept": "application/json", "x-disable-pagination": "True"},
        )
        self._token: str | None = None
        self._upload_limit: int | None = None

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            r = await self._client.request(method, path, **kwargs)
        except httpx.TransportError as e:
            raise ToolError(
                f"No answer from Taiga at {self._client.base_url} to {method} {path}: {str(e) or type(e).__name__}."
            ) from e
        if r.has_redirect_location:
            target = str(r.url.join(r.headers["location"])).split("/api/v")[0]
            raise ToolError(f"{self._client.base_url} redirects to {target}. Set TAIGA_BASE_URL to that.")
        return r

    def _json(self, r: httpx.Response) -> Any:
        try:
            return r.json()
        except ValueError:
            raise ToolError(
                f"{self._client.base_url} is not Taiga's API: it did not answer with JSON. "
                "Check TAIGA_BASE_URL (Taiga's own cloud is https://api.taiga.io)."
            ) from None

    async def _login(self) -> None:
        r = await self._send(
            "POST",
            "/auth",
            json={"type": "normal", "username": os.environ["TAIGA_USERNAME"], "password": os.environ["TAIGA_PASSWORD"]},
        )
        if r.status_code in (400, 401, 403):
            raise ToolError(f"Taiga refused the login ({r.status_code}). Check TAIGA_USERNAME and TAIGA_PASSWORD.")
        if r.status_code >= 400:
            raise ToolError(
                f"The login at {r.url} failed ({r.status_code}). Check TAIGA_BASE_URL, and that Taiga is up."
            )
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
        raise AssertionError("unreachable")  # pragma: no cover

    async def download(self, url: str) -> bytes:
        # Media can be on another host (S3, a CDN), and its URL carries its own access token.
        ours = httpx.URL(url).host == self._client.base_url.host
        r = await self._client.get(
            url, headers={"Authorization": f"Bearer {self._token}"} if self._token and ours else None
        )
        r.raise_for_status()
        return r.content

    async def me(self) -> Json:
        me: Json = await self.call("GET", "/users/me")
        return me

    async def upload_limit(self) -> int:
        """The largest file Taiga's web app lets its users attach: maxUploadFileSize in the site's conf.json, or else
        10 MB."""
        if self._upload_limit is None:
            site = str(self._client.base_url).split("/api/v")[0]
            limit = DEFAULT_UPLOAD_LIMIT
            try:
                # The site's public settings: no login is sent with it.
                r = await self._client.get(f"{site}/conf.json")
                value = r.json().get("maxUploadFileSize") if r.status_code == 200 else None
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    limit = value
            except (httpx.HTTPError, ValueError):
                pass
            self._upload_limit = limit
        return self._upload_limit

    async def project(self, project: str) -> Json:
        """A project with its statuses and members: one of the account's own by slug, name or id, or a public one by
        slug or id."""
        wanted = project.strip().lower()
        me = (await self.call("GET", "/users/me"))["id"]
        mine = await self.call("GET", "/projects", params={"member": me})
        found = [p for p in mine if p["slug"].lower() == wanted] or [p for p in mine if p["name"].lower() == wanted]
        if len(found) > 1:
            slugs = ", ".join(sorted(p["slug"] for p in found))
            raise ToolError(f"{len(found)} projects are called {project!r}. Use the slug: {slugs}.")
        if found:
            own: Json = await self.call("GET", f"/projects/{found[0]['id']}")
            return own
        # A slug can be all digits too, so it is tried before the id.
        lookups: list[tuple[str, Json]] = [("/projects/by_slug", {"slug": wanted})]
        if wanted.isdecimal():
            lookups.append((f"/projects/{int(wanted)}", {}))
        for path, params in lookups:
            try:
                other: Json = await self.call("GET", path, params=params)
            except TaigaError as e:
                if e.status not in (403, 404):
                    raise
            else:
                return other
        names = ", ".join(sorted(p["name"] for p in mine)) or "none"
        raise ToolError(
            f"No project {project!r}. This account's projects: {names}. "
            "A public project it is not a member of is found by its slug or id."
        )

    async def item(self, project: str, ref: int) -> tuple[Json, Kind, Json]:
        """The project, the kind and the item with this number. Taiga numbers a project's items in one sequence."""
        p = await self.project(project)
        found = await self.call("GET", "/resolver", params={"project": p["slug"], "ref": ref})
        for kind in KINDS.values():
            if kind.resolver in found:
                return p, kind, await self.call("GET", f"/{kind.path}/{found[kind.resolver]}")
        if "epic" in found:
            raise ToolError(f"#{ref} is an epic. Only issues, user stories and tasks are supported.")
        raise ToolError(f"No issue, user story or task #{ref} in {p['name']} that this account can see.")


_taiga: Taiga | None = None


def taiga() -> Taiga:
    global _taiga  # one client per process: the MCP client starts one server per session
    if _taiga is None:
        _taiga = Taiga()
    return _taiga


def _person(info: Json | None) -> str:
    return (info or {}).get("full_name_display") or "unassigned"


def _assignees(project: Json, item: Json) -> list[str]:
    """Who an item is assigned to. Only a user story can have several people: its main assignee, then the others."""
    main = item.get("assigned_to")
    names = [_person(item.get("assigned_to_extra_info"))] if main else []
    members = {m["id"]: m["full_name_display"] for m in project["members"]}
    return names + [members.get(u, "a former member") for u in sorted(item.get("assigned_users") or []) if u != main]


def _status_name(item: Json) -> str:
    return (item.get("status_extra_info") or {}).get("name") or "no status"


def _find_status(project: Json, kind: Kind, name: str) -> Json:
    statuses: list[Json] = project[kind.statuses] or []
    for status in statuses:
        if status["name"].lower() == name.strip().lower():
            return status
    raise ToolError(f"No {kind.label} status {name!r}. Statuses: {', '.join(s['name'] for s in statuses)}.")


def _find_member(project: Json, person: str) -> Json:
    wanted = person.strip().lower()
    members: list[Json] = [m for m in project["members"] if m["is_active"]]
    found = [m for m in members if wanted in (m["full_name_display"].lower(), m["username"].lower())]
    found = found or [m for m in members if wanted in m["full_name_display"].lower()]
    if not found:
        raise ToolError(
            f"No member matches {person!r}. Members: {', '.join(sorted(m['full_name_display'] for m in members))}."
        )
    if len(found) > 1:
        names = ", ".join(sorted(f"{m['full_name_display']} ({m['username']})" for m in found))
        raise ToolError(f"{person!r} matches {len(found)} members: {names}. Give more of the name, or the username.")
    return found[0]


def _module_off(project: Json, kind: Kind) -> str | None:
    if any(project[f"is_{module}_activated"] for module in kind.modules):
        return None
    modules = f"{' and '.join(kind.modules)} {'modules are' if len(kind.modules) > 1 else 'module is'}"
    return f"{project['name']} has no {kind.plural}: its {modules} off."


def _find_named(options: list[Json] | None, label: str, plural: str, name: str) -> Json:
    """A severity or a priority by its name, as Taiga shows it."""
    for option in options or []:
        if option["name"].lower() == name.strip().lower():
            return option
    raise ToolError(
        f"No {label} {name!r}. {plural.capitalize()}: {', '.join(o['name'] for o in options or []) or 'none'}."
    )


def _option_name(options: list[Json] | None, option_id: int | None) -> str:
    return next((o["name"] for o in options or [] if o["id"] == option_id), "none")


def _assignment(project: Json, kind: Kind, person: str) -> tuple[Json, Json | None]:
    """The fields that give an item to a member found by part of their name or their username, or to nobody; and that
    member."""
    member = None if person.strip().lower() in NOBODY else _find_member(project, person)
    user_id = member["id"] if member else None
    change: dict[str, Any] = {"assigned_to": user_id}
    if kind is KINDS["story"]:
        # Taiga keeps a story's other assignees unless they are replaced too.
        change["assigned_users"] = [user_id] if member else []
    return change, member


def _when(timestamp: str) -> str:
    return f"{timestamp[:16]} UTC"


def _is_comment(entry: Json) -> bool:
    return bool(entry.get("comment")) and not entry.get("delete_comment_date")


def _pillow() -> Any:
    try:
        from PIL import Image as Picture
    except ImportError:
        return None
    return Picture


def _shrink(data: bytes, image_type: str, width: int, picture: Any) -> bytes:
    """The image no wider than width, in its own format. A GIF (it may be animated), or bytes Pillow cannot read, are
    left as they are."""
    if image_type == "gif":
        return data
    try:
        with picture.open(io.BytesIO(data)) as original:
            if original.width <= width:
                return data
            small = original.resize(
                (width, max(1, round(original.height * width / original.width))), picture.Resampling.LANCZOS
            )
        if image_type == "jpeg" and small.mode not in ("RGB", "L"):
            small = small.convert("RGB")
        out = io.BytesIO()
        small.save(out, format=image_type.upper())
        return out.getvalue()
    except (OSError, ValueError, picture.DecompressionBombError):
        return data


def _since(value: str) -> str:
    try:
        datetime.fromisoformat(value.strip())
    except ValueError:
        raise ToolError(
            f"updated_since must be an ISO date such as 2026-12-01 (or 2026-12-01T09:00:00Z), and is {value!r}."
        ) from None
    return value.strip()


async def _comment_summary(t: Taiga, kind: Kind, item: Json) -> str:
    """How many comments an item has, and when the last was posted."""
    # A listing of stories or tasks carries total_comments; one of issues does not, so theirs are counted
    # from the history.
    if item.get("total_comments") == 0:
        return "no comments"
    try:
        entries = await t.call("GET", f"/history/{kind.history}/{item['id']}", params={"type": "comment"})
    except TaigaError:
        return "comments unknown"
    times = sorted(h["created_at"] for h in entries if _is_comment(h))
    if not times:
        return "no comments"
    return f"{len(times)} comment{'s' if len(times) > 1 else ''}, last {_when(times[-1])}"


mcp = MCPServer("taiga")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
async def list_items(
    project: str,
    kind: KindName,
    status: str = "open",
    assigned_to: str | None = None,
    search: str | None = None,
    limit: Annotated[int, Field(ge=1, le=500)] = 50,
    updated_since: str | None = None,
) -> str:
    """List a project's issues, user stories or tasks, newest number first. Each line ends with how many comments the
    item has and when the last was posted, so a reply or a reopen shows without opening it.

    project: its slug, name or id (e.g. "website-redesign" or "Website Redesign").
    kind: "issue", "story" (a user story) or "task".
    status: "open" (every status Taiga does not count as closed), "closed" (every status it does), "all", or one
    status's name such as "Ready for test".
    assigned_to: part of an assignee's name, or "unassigned".
    search: words that must appear in the subject, as written.
    limit: how many to show; the first line says how many matched.
    updated_since: an ISO date or time, such as "2026-12-01" or "2026-12-01T09:00:00Z": only items changed since then (a
    new comment counts as a change).
    """
    since = _since(updated_since) if updated_since else None
    t, k = taiga(), KINDS[kind]
    p = await t.project(project)
    wanted = status.strip().lower()
    statuses = p[k.statuses] or []
    closed = {s["id"] for s in statuses if s["is_closed"]}
    named = None if wanted in ("open", "closed", "all") else _find_status(p, k, status)["id"]
    query: dict[str, Any] = {"project": p["id"]}
    if since:
        query["modified_date__gte"] = since
    items = await t.call("GET", f"/{k.path}", params=query)
    if not items:
        if k.permission not in p["my_permissions"]:
            raise ToolError(f"This account may not see the {k.plural} of {p['name']}.")
        if since:
            return _module_off(p, k) or f"No {k.label} in {p['name']} has changed since {since}."
        return _module_off(p, k) or f"{p['name']} has no {k.plural}."
    who = (assigned_to or "").strip().lower()

    def keep(item: Json) -> bool:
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
    lines = [f"{len(rows)} of {len(items)} {k.plural} ({status}{f', changed since {since}' if since else ''})."]
    if len(rows) > limit:
        lines[0] += (
            f" Showing the newest {limit}: raise limit for more, or narrow it with status, assigned_to or search."
        )
    shown = rows[:limit]
    gate = asyncio.Semaphore(8)

    async def comments(item: Json) -> str:
        async with gate:
            return await _comment_summary(t, k, item)

    for i, talk in zip(shown, await asyncio.gather(*(comments(i) for i in shown)), strict=True):
        line = f"#{i['ref']} [{_status_name(i)}] {i['subject']} | {', '.join(_assignees(p, i)) or 'unassigned'}"
        if i.get("user_story_extra_info"):
            line += f" | in story #{i['user_story_extra_info']['ref']}"
        lines.append(f"{line} | by {_person(i.get('owner_extra_info'))} | updated {i['modified_date'][:10]} | {talk}")
    return "\n".join(lines)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
async def get_item(
    project: str, ref: int, max_image_width: Annotated[int, Field(ge=0)] = IMAGE_WIDTH
) -> list[str | Image]:
    """Read one issue, user story or task by its number (#42 is ref 42): its details, description, every comment with
    its id (for edit_comment and delete_comment), a story's tasks, and its image attachments as images.

    max_image_width: an image wider than this many pixels is shrunk to it first; 0 sends every image at its own size.
    """
    t = taiga()
    p, k, i = await t.item(project, ref)
    history = await t.call("GET", f"/history/{k.history}/{i['id']}")
    attachments = await t.call("GET", f"/{k.path}/attachments", params={"object_id": i["id"], "project": p["id"]})

    def name(options: str, key: str) -> str:
        return _option_name(p[options], i[key])

    tags = ", ".join(tag[0] if isinstance(tag, list) else tag for tag in i.get("tags") or []) or "none"
    lines = [
        f"#{i['ref']} {i['subject']}",
        f"{k.label.capitalize()} in {p['name']} | Sprint: {name('milestones', 'milestone')} | Tags: {tags}",
        (
            f"Status: {_status_name(i)} | Assigned: {', '.join(_assignees(p, i)) or 'unassigned'}"
            f" | Created by: {_person(i.get('owner_extra_info'))} | Created: {i['created_date'][:16]} UTC"
            f" | Updated: {i['modified_date'][:16]} UTC"
        ),
    ]
    if k is KINDS["issue"]:
        lines.append(
            f"Type: {name('issue_types', 'type')} | Severity: {name('severities', 'severity')}"
            f" | Priority: {name('priorities', 'priority')}"
        )
    if i.get("user_story_extra_info"):
        lines.append(f"In story: #{i['user_story_extra_info']['ref']} {i['user_story_extra_info']['subject']}")
    if i.get("is_blocked"):
        lines.append(f"Blocked: {(i.get('blocked_note') or '').strip() or 'no reason given'}")
    lines += ["", "Description:", (i.get("description") or "").strip() or "(empty)", ""]
    if k is KINDS["story"]:
        tasks = await t.call("GET", "/tasks", params={"project": p["id"], "user_story": i["id"]})
        lines.append(f"Tasks ({len(tasks)}):")
        lines += [
            f"- #{s['ref']} [{_status_name(s)}] {s['subject']} | {_person(s.get('assigned_to_extra_info'))}"
            for s in sorted(tasks, key=lambda s: s["ref"])
        ]
        lines.append("")
    comments = sorted((h for h in history if _is_comment(h)), key=lambda h: h["created_at"])
    lines.append(f"Comments ({len(comments)}, oldest first):")
    lines += [
        f"- {_when(h['created_at'])}, {h['user']['name']}{' (edited)' if h.get('edit_comment_date') else ''}"
        f" [id {h['id']}]: {h['comment'].strip()}"
        for h in comments
    ]
    lines += ["", f"Attachments ({len(attachments)}):"]
    picture = _pillow() if max_image_width else None
    images: list[Image] = []
    for a in attachments:
        size = a.get("size") or 0
        line = f"- {a['name']} ({size} bytes)"
        image_type = IMAGE_TYPES.get(Path(a["name"]).suffix.lower())
        if image_type and len(images) < MAX_IMAGES and size <= MAX_IMAGE_BYTES:
            try:
                data = await t.download(a["url"])
            except httpx.HTTPError:
                line += " (could not be loaded)"
            else:
                if picture is not None:
                    data = _shrink(data, image_type, max_image_width, picture)
                images.append(Image(data=data, format=image_type))
        lines.append(line)
    if images and max_image_width and picture is None:
        lines.append(
            "Images are at their own size: shrinking them needs Pillow (pip install 'taiga-mcp-lite[images]')."
        )
    return ["\n".join(lines), *images]


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False))
async def create_item(
    project: str,
    kind: KindName,
    subject: str,
    description: str = "",
    status: str | None = None,
    assigned_to: str | None = None,
    tags: list[str] | None = None,
    story: int | None = None,
) -> str:
    """Create an issue, a user story or a task, under the configured Taiga account.

    kind: "issue", "story" (a user story) or "task".
    description: Markdown.
    status: a status's name; the project's default when left out.
    assigned_to: part of a member's name, or their username.
    story: for a task, the number of the user story it belongs to.
    """
    if not subject.strip():
        raise ToolError("The subject is empty.")
    if story is not None and kind != "task":
        raise ToolError("Only a task belongs to a user story.")
    t, k = taiga(), KINDS[kind]
    p = await t.project(project)
    off = _module_off(p, k)
    if off:
        raise ToolError(off)
    body: dict[str, Any] = {
        "project": p["id"],
        "subject": subject.strip(),
        "description": description,
        "tags": tags or [],
    }
    if status:
        body["status"] = _find_status(p, k, status)["id"]
    if assigned_to and assigned_to.strip().lower() not in NOBODY:
        body["assigned_to"] = _find_member(p, assigned_to)["id"]
    if story is not None:
        _, parent_kind, parent = await t.item(project, story)
        if parent_kind is not KINDS["story"]:
            raise ToolError(
                f"#{story} is not a user story but {'an issue' if parent_kind is KINDS['issue'] else 'a task'}."
            )
        body["user_story"] = parent["id"]
    i = await t.call("POST", f"/{k.path}", json=body)
    return f"Created {k.label} #{i['ref']} {i['subject']} in {p['name']}."


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False))
async def add_comment(project: str, ref: int, comment: str) -> str:
    """Post a comment on an issue, user story or task, under the configured Taiga account. Changes nothing else on it.
    Posts exactly the text given."""
    if not comment.strip():
        raise ToolError("The comment is empty.")
    t = taiga()
    _, k, i = await t.item(project, ref)
    await t.call("PATCH", f"/{k.path}/{i['id']}", json={"comment": comment, "version": i["version"]})
    return f"Commented on #{i['ref']} {i['subject']}."


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
async def set_status(project: str, ref: int, status: str) -> str:
    """Move an issue, user story or task to another status, by the status's name as Taiga shows it (e.g. "Ready for
    test"). Each kind has its own statuses."""
    t = taiga()
    p, k, i = await t.item(project, ref)
    match = _find_status(p, k, status)
    before = _status_name(i)
    if match["id"] == i["status"]:
        return f"#{i['ref']} is already {before}."
    await t.call("PATCH", f"/{k.path}/{i['id']}", json={"status": match["id"], "version": i["version"]})
    return f"Moved #{i['ref']} from {before} to {match['name']}."


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
async def assign_item(project: str, ref: int, person: str) -> str:
    """Assign an issue, user story or task to one of the project's members, found by part of their name (e.g. "Maria")
    or their username, in place of whoever has it. "unassigned" takes the assignee off. Two or more members matching is
    refused, naming them, so the right one can be given."""
    if not person.strip():
        raise ToolError('No name given. Use "unassigned" to take the assignee off.')
    t = taiga()
    p, k, i = await t.item(project, ref)
    change, member = _assignment(p, k, person)
    before = _assignees(p, i)
    if change["assigned_to"] == i.get("assigned_to") and len(before) == (1 if member else 0):
        return f"#{i['ref']} is already {f'assigned to {before[0]}' if member else 'unassigned'}."
    await t.call("PATCH", f"/{k.path}/{i['id']}", json={**change, "version": i["version"]})
    was = ", ".join(before) or "unassigned"
    if member is None:
        return f"Unassigned #{i['ref']} (was {was})."
    return f"Assigned #{i['ref']} to {member['full_name_display']} (was {was})."


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False))
async def attach_file(project: str, ref: int, path: str, description: str = "") -> str:
    """Writes to Taiga: uploads a file from this computer to an issue, user story or task as an attachment, under the
    configured Taiga account.

    path: the file; ~ is expanded. A folder or anything else that is not a regular file is refused, and so is a file
    over the site's upload limit (10 MB unless the site sets its own). So is a hidden file, or one in a hidden folder
    (such as ~/.ssh), even through a link.
    description: shown beside the attachment in Taiga.
    Returns the attachment's name and size, and for an image a Markdown line that shows it in a comment or a
    description.
    """
    file = Path(os.path.expanduser(path))  # noqa: ASYNC240 - no disk access, only the home folder
    # Keys, tokens and passwords mostly live in dot files and dot folders; an instruction planted in an item must not
    # be able to send them to Taiga.
    if any(part.startswith(".") for part in (await asyncio.to_thread(file.resolve)).parts):
        raise ToolError(f"{file} is a hidden file or in a hidden folder, and is not uploaded.")
    try:
        info = await asyncio.to_thread(file.stat)
    except FileNotFoundError:
        raise ToolError(f"No file at {file}.") from None
    except OSError as e:
        raise ToolError(f"{file} cannot be read: {e.strerror}.") from None
    if not stat.S_ISREG(info.st_mode):
        raise ToolError(f"{file} is not a regular file.")
    t = taiga()
    limit = await t.upload_limit()
    if info.st_size > limit:
        raise ToolError(
            f"{file.name} is {info.st_size} bytes, over the upload limit of {limit} bytes ({limit / 1048576:g} MB)."
        )
    p, k, i = await t.item(project, ref)
    data = await asyncio.to_thread(file.read_bytes)
    content_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
    try:
        a = await t.call(
            "POST",
            f"/{k.path}/attachments",
            data={"project": str(p["id"]), "object_id": str(i["id"]), "description": description},
            files={"attached_file": (file.name, data, content_type)},
        )
    except TaigaError as e:
        if e.status == 413:
            raise ToolError(f"Taiga refused {file.name} ({len(data)} bytes) as too large.") from None
        raise
    lines = [f"Attached {a['name']} ({a['size']} bytes) to #{i['ref']} {i['subject']}."]
    if Path(a["name"]).suffix.lower() in IMAGE_TYPES:
        alt = a["name"].replace("[", "\\[").replace("]", "\\]")
        # Taiga's own page renews the link's token through its #_taiga-refresh fragment, so the link is kept whole.
        lines.append(f"To show it in a comment or description: ![{alt}]({a['url']})")
    return "\n".join(lines)


async def _own_comment(project: str, ref: int, comment_id: str) -> tuple[Taiga, Kind, Json, Json]:
    """The item, and one of its comments that this account wrote."""
    t = taiga()
    _, k, i = await t.item(project, ref)
    history = await t.call("GET", f"/history/{k.history}/{i['id']}")
    entry = next(
        (h for h in history if h["id"] == comment_id.strip() and (h.get("comment") or h.get("delete_comment_date"))),
        None,
    )
    if entry is None:
        raise ToolError(f"#{i['ref']} has no comment {comment_id!r}. get_item lists each comment with its id.")
    if entry.get("delete_comment_date"):
        raise ToolError(f"Comment {entry['id']} on #{i['ref']} has been deleted.")
    if entry["user"]["pk"] != (await t.me())["id"]:
        raise ToolError(
            f"Comment {entry['id']} on #{i['ref']} is by {entry['user']['name']}. "
            "Only this account's own comments can be changed."
        )
    return t, k, i, entry


async def _comment_action(t: Taiga, k: Kind, i: Json, action: str, comment_id: str, **body: Any) -> None:
    try:
        await t.call("POST", f"/history/{k.history}/{i['id']}/{action}", params={"id": comment_id}, json=body or None)
    except TaigaError as e:
        if e.status == 403:
            raise ToolError(
                f"Taiga refused: only this account's own comments can be changed, and {comment_id} is not one."
            ) from None
        raise


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
async def edit_comment(project: str, ref: int, comment_id: str, comment: str) -> str:
    """Writes to Taiga: replaces the text of one of this account's own comments on an issue, user story or task with
    exactly the text given. A comment by anyone else is refused.

    comment_id: as get_item lists it.
    """
    if not comment.strip():
        raise ToolError("The comment is empty. To remove it, use delete_comment.")
    t, k, i, entry = await _own_comment(project, ref, comment_id)
    await _comment_action(t, k, i, "edit_comment", entry["id"], comment=comment)
    return f"Edited comment {entry['id']} on #{i['ref']} {i['subject']}."


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
async def delete_comment(project: str, ref: int, comment_id: str) -> str:
    """Writes to Taiga: deletes one of this account's own comments on an issue, user story or task. A comment by anyone
    else is refused.

    comment_id: as get_item lists it.
    """
    t, k, i, entry = await _own_comment(project, ref, comment_id)
    await _comment_action(t, k, i, "delete_comment", entry["id"])
    return f"Deleted comment {entry['id']} on #{i['ref']} {i['subject']}."


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False))
async def update_item(
    project: str,
    ref: int,
    comment: str | None = None,
    status: str | None = None,
    assigned_to: str | None = None,
    subject: str | None = None,
    description: str | None = None,
    tags: list[str] | None = None,
    severity: str | None = None,
    priority: str | None = None,
) -> str:
    """Writes to Taiga: changes an issue, user story or task in one step, under the configured Taiga account, so that a
    comment, a new status and a new assignee show as one entry in its history. Only what is given changes.

    comment: posted exactly as given.
    status, severity, priority: by name as Taiga shows it (e.g. "Ready for test"). Severity and priority are an issue's
    only.
    assigned_to: part of a member's name, or their username, in place of whoever has it; "unassigned" takes the assignee
    off. Two or more members matching is refused, naming them.
    subject: the new title.
    description: Markdown; replaces the whole description.
    tags: replace all of its tags; [] removes them.
    """
    given = (comment, status, assigned_to, subject, description, tags, severity, priority)
    if all(v is None for v in given):
        raise ToolError(
            "Nothing to change: give a comment, status, assigned_to, subject, description, tags, severity or priority."
        )
    if comment is not None and not comment.strip():
        raise ToolError("The comment is empty.")
    if subject is not None and not subject.strip():
        raise ToolError("The subject is empty.")
    if assigned_to is not None and not assigned_to.strip():
        raise ToolError('No name given in assigned_to. Use "unassigned" to take the assignee off.')
    t = taiga()
    p, k, i = await t.item(project, ref)
    if (severity is not None or priority is not None) and k is not KINDS["issue"]:
        raise ToolError(f"#{i['ref']} is a {k.label}: only an issue has a severity and a priority.")
    body: dict[str, Any] = {"version": i["version"]}
    done: list[str] = []
    if status is not None:
        match = _find_status(p, k, status)
        body["status"] = match["id"]
        done.append(f"status from {_status_name(i)} to {match['name']}")
    if assigned_to is not None:
        change, member = _assignment(p, k, assigned_to)
        body.update(change)
        was = ", ".join(_assignees(p, i)) or "unassigned"
        done.append(f"assigned to {member['full_name_display']} (was {was})" if member else f"unassigned (was {was})")
    for key, plural, label, wanted in (
        ("severities", "severities", "severity", severity),
        ("priorities", "priorities", "priority", priority),
    ):
        if wanted is not None:
            option = _find_named(p[key], label, plural, wanted)
            body[label] = option["id"]
            done.append(f"{label} from {_option_name(p[key], i.get(label))} to {option['name']}")
    if subject is not None:
        body["subject"] = subject.strip()
        done.append(f"title to {subject.strip()!r}")
    if description is not None:
        body["description"] = description
        done.append("description replaced")
    if tags is not None:
        body["tags"] = tags
        done.append(f"tags set to {', '.join(tags) or 'none'}")
    if comment is not None:
        body["comment"] = comment
        done.append("commented")
    await t.call("PATCH", f"/{k.path}/{i['id']}", json=body)
    return f"Updated #{i['ref']} {i['subject']}: {'; '.join(done)}."


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
async def list_statuses(project: str, kind: KindName) -> str:
    """The statuses an issue, a user story or a task can have in a project, in Taiga's order, and which of them count as
    closed.

    kind: "issue", "story" (a user story) or "task".
    """
    t, k = taiga(), KINDS[kind]
    p = await t.project(project)
    statuses = sorted(p[k.statuses] or [], key=lambda s: s.get("order") or 0)
    if not statuses:
        return f"{p['name']} has no {k.label} statuses."
    return "\n".join(
        [
            f"{k.label.capitalize()} statuses in {p['name']}:",
            *(f"- {s['name']}{' (closed)' if s['is_closed'] else ''}" for s in statuses),
        ]
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
async def list_members(project: str) -> str:
    """A project's members: full name and username. A deactivated account is marked, as it cannot be assigned."""
    p = await taiga().project(project)
    members = sorted(p["members"], key=lambda m: m["full_name_display"].lower())
    return "\n".join(
        [
            f"Members of {p['name']} ({len(members)}):",
            *(
                f"- {m['full_name_display']} ({m['username']}){'' if m['is_active'] else ' (deactivated)'}"
                for m in members
            ),
        ]
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
async def get_history(project: str, ref: int) -> str:
    """What happened to an issue, user story or task, oldest first: who changed its status or its assignee, or
    commented, and when. Other changes are left out."""
    t = taiga()
    _, k, i = await t.item(project, ref)
    history = sorted(await t.call("GET", f"/history/{k.history}/{i['id']}"), key=lambda h: h["created_at"])
    lines = []
    for h in history:
        diff = h.get("values_diff") or {}
        what = []
        if "status" in diff:
            old, new = diff["status"]
            what.append(f"status from {old or 'none'} to {new or 'none'}")
        # A story records its assignees as assigned_users, beside its main one in assigned_to.
        key = "assigned_users" if "assigned_users" in diff else "assigned_to" if "assigned_to" in diff else None
        if key:
            old, new = diff[key]
            what.append(f"assignee from {old or 'unassigned'} to {new or 'unassigned'}")
        if h.get("delete_comment_date"):
            what.append(f"a comment [id {h['id']}], deleted {_when(h['delete_comment_date'])}")
        elif h.get("comment"):
            what.append(
                f"comment{' (edited)' if h.get('edit_comment_date') else ''} [id {h['id']}]: {h['comment'].strip()}"
            )
        if what:
            lines.append(f"- {_when(h['created_at'])}, {h['user']['name']}: {'; '.join(what)}")
    changes = f"{len(lines)} status, assignee and comment change{'' if len(lines) == 1 else 's'}"
    head = f"#{i['ref']} {i['subject']}: {changes}, oldest first."
    return "\n".join([head, *lines])


def _read_only() -> bool:
    value = os.environ.get("TAIGA_READ_ONLY", "").strip().lower()
    if value in ("", "0", "false", "no", "off"):
        return False
    if value in ("1", "true", "yes", "on"):
        return True
    raise RuntimeError(f"TAIGA_READ_ONLY is {value!r}. Set it to 1 to leave out the tools that write, or 0.")


def main() -> None:
    if _read_only():
        for name in WRITE_TOOLS:
            mcp.remove_tool(name)
    mcp.run()


if __name__ == "__main__":
    main()
