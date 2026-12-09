# taiga-mcp-lite

<!-- mcp-name: io.github.sansanth/taiga-mcp-lite -->

[![CI](https://github.com/sansanth/taiga-mcp-lite/actions/workflows/ci.yml/badge.svg)](https://github.com/sansanth/taiga-mcp-lite/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/taiga-mcp-lite)](https://pypi.org/project/taiga-mcp-lite/)

A small [MCP](https://modelcontextprotocol.io) server that lets an AI assistant (Claude Code, Claude Desktop, or any MCP client) work with the issues, user stories and tasks of a [Taiga](https://taiga.io) project, cloud or self-hosted.

It runs over stdio: the client starts it when needed, so there is no server to keep running and no open port.

## Tools

| Tool | What it does | Writes |
|---|---|---|
| `list_items` | A project's issues, user stories or tasks, filtered by `open`, `closed`, `all` or a status name, an assignee, words in the title, or `updated_since` a date; the newest 50 unless `limit` says otherwise. Each line shows how many comments the item has and when the last was posted | No |
| `get_item` | One of them by its number: details, description, every comment with its id, a story's tasks, and its image attachments as images, shrunk to `max_image_width` (700 pixels unless set; 0 for their own size) | No |
| `get_history` | What happened to an item, oldest first: who changed its status or assignee, or commented, and when | No |
| `list_statuses` | The statuses an issue, a user story or a task can have in a project, and which count as closed | No |
| `list_members` | A project's members: full name and username | No |
| `create_item` | Creates an issue, a user story, or a task (in a story or on its own), with a description, status, assignee and tags | Yes |
| `add_comment` | Posts a comment, exactly as given; changes nothing else | Yes |
| `set_status` | Moves an item to a status by its name ("Ready for test") | Yes |
| `assign_item` | Assigns an item to a project member found by part of their name or their username, in place of whoever has it, or `unassigned`; two matching members are refused | Yes |
| `update_item` | Changes several things at once (a comment, the status, the assignee, the title, the description, the tags, an issue's severity and priority) in one step, so they show as one entry in the item's history | Yes |
| `attach_file` | Uploads a file from this computer to an item; for an image, returns a Markdown line that shows it in a comment or description. Files over the site's upload limit (10 MB unless the site sets one) are refused, and so are hidden files and anything in a hidden folder such as `~/.ssh` | Yes |
| `edit_comment` | Replaces the text of one of the account's own comments, named by the id `get_item` shows | Yes |
| `delete_comment` | Deletes one of the account's own comments | Yes |

A project can be named by its slug, its name or its id. A public project the account is not a member of is found by its slug or id.

Only the account's own comments can be edited or deleted; nothing else is ever deleted. Epics, sprints and the wiki are not covered.

For issues, the comment column of `list_items` costs one request to Taiga per item shown, as Taiga's list of issues does not count their comments. A smaller `limit`, or `updated_since`, keeps it quick.

Shrinking images needs [Pillow](https://pypi.org/project/pillow/): run `uvx 'taiga-mcp-lite[images]'` (or `pip install 'taiga-mcp-lite[images]'`). Without it, images come at their own size, with a note.

## Set up

Needs [uv](https://docs.astral.sh/uv/), which fetches Python 3.11 or later if you have none. To use pip instead, see below.

For Claude Code:

```sh
claude mcp add --scope user taiga \
  -e TAIGA_BASE_URL=https://taiga.example.com \
  -e TAIGA_USERNAME=your-username \
  -e TAIGA_PASSWORD='your-password' \
  -- uvx taiga-mcp-lite
```

For Claude Desktop, Cursor and other clients that take a JSON configuration:

```json
{
  "mcpServers": {
    "taiga": {
      "command": "uvx",
      "args": ["taiga-mcp-lite"],
      "env": {
        "TAIGA_BASE_URL": "https://taiga.example.com",
        "TAIGA_USERNAME": "your-username",
        "TAIGA_PASSWORD": "your-password"
      }
    }
  }
}
```

For VS Code, in `.vscode/mcp.json` or the user `mcp.json`, which asks for the password instead of storing it:

```json
{
  "inputs": [{ "type": "promptString", "id": "taiga-password", "description": "Taiga password", "password": true }],
  "servers": {
    "taiga": {
      "type": "stdio",
      "command": "uvx",
      "args": ["taiga-mcp-lite"],
      "env": {
        "TAIGA_BASE_URL": "https://taiga.example.com",
        "TAIGA_USERNAME": "your-username",
        "TAIGA_PASSWORD": "${input:taiga-password}"
      }
    }
  }
}
```

For Codex, in `~/.codex/config.toml`:

```toml
[mcp_servers.taiga]
command = "uvx"
args = ["taiga-mcp-lite"]
env = { TAIGA_BASE_URL = "https://taiga.example.com", TAIGA_USERNAME = "your-username", TAIGA_PASSWORD = "your-password" }
```

`TAIGA_BASE_URL` is the site, or its `/api/v1`. For Taiga's own cloud it is `https://api.taiga.io`. The login is a Taiga username or email and its password; signing in through GitHub, GitLab or LDAP is not supported.

The client keeps the password as plain text in its configuration file. A Taiga account of its own, with access only to the projects it needs, is the safer choice: the write tools act as that account.

`uvx` keeps using the version it first downloaded. `uvx taiga-mcp-lite@latest` as the command checks for a newer one at each start.

A self-hosted Taiga whose certificate comes from your own certificate authority needs `SSL_CERT_FILE` set, beside the other settings, to the path of that authority's certificate (a PEM file).

### Read only

`TAIGA_READ_ONLY=1` leaves out every tool marked "Yes" under Writes above, so the assistant can read but never change anything, in any client. For Claude Code, add `-e TAIGA_READ_ONLY=1` to the command above.

### With pip instead of uv

This needs Python 3.11 or later (`python3 --version`). Install it in a virtual environment of its own, and give the client the full path to its command:

```sh
python3 -m venv ~/.venvs/taiga-mcp
~/.venvs/taiga-mcp/bin/pip install taiga-mcp-lite
claude mcp add --scope user taiga \
  -e TAIGA_BASE_URL=https://taiga.example.com \
  -e TAIGA_USERNAME=your-username \
  -e TAIGA_PASSWORD='your-password' \
  -- ~/.venvs/taiga-mcp/bin/taiga-mcp-lite
```

In a JSON configuration, `command` is that path written out in full, such as `/Users/you/.venvs/taiga-mcp/bin/taiga-mcp-lite`, with no `args`. On Windows the command is `%USERPROFILE%\.venvs\taiga-mcp\Scripts\taiga-mcp-lite.exe`, after `python -m venv %USERPROFILE%\.venvs\taiga-mcp`. `pipx install taiga-mcp-lite` works too; `which taiga-mcp-lite` (`where` on Windows) then prints the path. Update with `~/.venvs/taiga-mcp/bin/pip install -U taiga-mcp-lite`.

## Ask before writing

To have Claude Code ask every time before it changes anything in Taiga, add every write tool to the `ask` list in `~/.claude/settings.json`. Each tool marked "Yes" under Writes above belongs there, the newer `update_item`, `attach_file`, `edit_comment` and `delete_comment` included:

```json
{
  "permissions": {
    "ask": [
      "mcp__taiga__create_item", "mcp__taiga__add_comment", "mcp__taiga__set_status", "mcp__taiga__assign_item",
      "mcp__taiga__update_item", "mcp__taiga__attach_file", "mcp__taiga__edit_comment", "mcp__taiga__delete_comment"
    ]
  }
}
```

## Develop

Only for working on the server itself; using it needs no clone.

```sh
git clone https://github.com/sansanth/taiga-mcp-lite && cd taiga-mcp-lite
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest --cov
```

The tests run the tools against a fake Taiga; they make no network call. CI runs the same checks on Python 3.11 to 3.14.

To try a change in Claude Code, register the clone in place of the package:

```sh
claude mcp add --scope user taiga -- "$PWD/.venv/bin/python" "$PWD/taiga_mcp.py"
```

The three settings can then be in a `.env` beside `taiga_mcp.py`. It is git-ignored; keep it private with `chmod 600 .env`.

## Licence

MIT. See [LICENSE](https://github.com/sansanth/taiga-mcp-lite/blob/main/LICENSE).
