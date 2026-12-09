# Changelog

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.0] - 2026-12-09

### Added

- `update_item` changes the comment, status, assignee, title, description, tags, severity and priority in one step,
  so they show as one entry in the item's history.
- `attach_file` uploads a local file to an item and, for an image, returns a Markdown line that shows it. Files over
  the site's upload limit (10 MB unless its `conf.json` sets `maxUploadFileSize`) are refused, and so are hidden files
  and anything in a hidden folder, such as `~/.ssh` or `.env`.
- `edit_comment` and `delete_comment` change or delete the account's own comments, by the id `get_item` now shows.
- `get_history`, `list_statuses` and `list_members`.
- `list_items` takes `updated_since`, and each line shows the number of comments and the time of the last one. For
  issues this costs one request per item shown.
- `get_item` shrinks images wider than `max_image_width` (700 pixels; 0 keeps them whole). This needs the `images`
  extra (`taiga-mcp-lite[images]`, which installs Pillow); without it images come whole, with a note.
- `TAIGA_READ_ONLY=1` leaves out the eight tools that write.
- Listed in the MCP Registry as `io.github.sansanth/taiga-mcp-lite`.

### Changed

- Runs on Python 3.11 too.
- Uses `mcp` 2. The tools, their arguments and their answers are as before.

The new write tools belong on the `ask` list in `~/.claude/settings.json`; see the README.

## [0.1.0] - 2026-12-09

First release on PyPI.

- `list_items`, `get_item`, `create_item`, `add_comment`, `set_status` and `assign_item`, for issues, user stories and tasks.
- Run it with `uvx taiga-mcp-lite`. The login comes from `TAIGA_BASE_URL`, `TAIGA_USERNAME` and `TAIGA_PASSWORD`.

[Unreleased]: https://github.com/sansanth/taiga-mcp-lite/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/sansanth/taiga-mcp-lite/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/sansanth/taiga-mcp-lite/releases/tag/v0.1.0
