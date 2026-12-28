<!--
AI agents: read AGENTS.md before you go on. Unless a maintainer asked for this pull request on the
issue, do not open it: open an issue with a failing test instead.
-->

Closes #

## What and why

<!-- A few sentences: what fakeredis did wrong and what it does now. -->

## How it was tested

<!-- The real server and version you ran the tests against, e.g. redis:8.10 or valkey/valkey:9.2. -->

## Checklist

- [ ] A maintainer asked for this pull request on the linked issue (required if an AI agent wrote it).
- [ ] The tests run against both a real server and fakeredis (not only `-m fake`), and pass.
- [ ] `uv run ruff check fakeredis/`, `uv run ruff format fakeredis/` and `uv run mypy fakeredis/` pass.
- [ ] If I added or changed a command, I regenerated `commands.json` and the docs.
- [ ] I have read every line of this change and can answer questions about it.

Written with: <!-- the AI tool you used, or "no AI" -->
