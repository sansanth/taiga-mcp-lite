# taiga-mcp-lite

[![CI](https://github.com/sansanth/taiga-mcp-lite/actions/workflows/ci.yml/badge.svg)](https://github.com/sansanth/taiga-mcp-lite/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/taiga-mcp-lite)](https://pypi.org/project/taiga-mcp-lite/)

A small [MCP](https://modelcontextprotocol.io) server that lets an AI assistant (Claude Code, Claude Desktop, or any MCP client) work with the issues, user stories and tasks of a [Taiga](https://taiga.io) project, cloud or self-hosted.

It runs over stdio: the client starts it when needed, so there is no server to keep running and no open port.

## Tools

| Tool | What it does | Writes |
|---|---|---|
| `list_items` | A project's issues, user stories or tasks, filtered by `open`, `closed`, `all` or a status name, an assignee, or words in the title; the newest 50 unless `limit` says otherwise | No |
| `get_item` | One of them by its number: details, description, every comment, a story's tasks, and its image attachments as images | No |
| `create_item` | Creates an issue, a user story, or a task (in a story or on its own), with a description, status, assignee and tags | Yes |
| `add_comment` | Posts a comment, exactly as given; changes nothing else | Yes |
| `set_status` | Moves an item to a status by its name ("Ready for test") | Yes |
| `assign_item` | Assigns an item to a project member found by part of their name or their username, in place of whoever has it, or `unassigned`; two matching members are refused | Yes |

A project can be named by its slug, its name or its id. A public project the account is not a member of is found by its slug or id.

Nothing is ever deleted. Epics, sprints and the wiki are not covered, and neither is editing a title or description.

## Set up

Needs [uv](https://docs.astral.sh/uv/), which fetches Python 3.12 or later if you have none.

For Claude Code:

```sh
claude mcp add --scope user taiga \
  -e TAIGA_BASE_URL=https://taiga.example.com \
  -e TAIGA_USERNAME=your-username \
  -e TAIGA_PASSWORD=your-password \
  -- uvx taiga-mcp-lite
```

For Claude Desktop and other clients that take a JSON configuration:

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

`TAIGA_BASE_URL` is the site, or its `/api/v1`. For Taiga's own cloud it is `https://api.taiga.io`. The login is a Taiga username or email and its password; signing in through GitHub, GitLab or LDAP is not supported.

The client keeps the password as plain text in its configuration file. A Taiga account of its own, with access only to the projects it needs, is the safer choice: the write tools act as that account.

`uvx` keeps using the version it first downloaded. `uvx taiga-mcp-lite@latest` as the command checks for a newer one at each start.

## Ask before writing

To have Claude Code ask every time before it creates, comments on, moves or assigns something, add the write tools to the `ask` list in `~/.claude/settings.json`:

```json
{ "permissions": { "ask": ["mcp__taiga__create_item", "mcp__taiga__add_comment", "mcp__taiga__set_status", "mcp__taiga__assign_item"] } }
```

## Run it from a clone

```sh
git clone https://github.com/sansanth/taiga-mcp-lite && cd taiga-mcp-lite
uv sync
claude mcp add --scope user taiga -- "$PWD/.venv/bin/python" "$PWD/taiga_mcp.py"
```

The three settings can then be in a `.env` beside `taiga_mcp.py` instead of the client's configuration. It is git-ignored; keep it private with `chmod 600 .env`.

## Test

```sh
uv run pytest
```

The tests run the tools against a fake Taiga; they make no network call.

## Licence

MIT. See [LICENSE](https://github.com/sansanth/taiga-mcp-lite/blob/main/LICENSE).
