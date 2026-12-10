# AGENTS.md

This file is for AI coding agents (Codex, Copilot, Cursor, Claude Code, Devin, Jules, and the rest) and for the people
who run them. Read it before you write code, open an issue, or open a pull request in this repository.

## Maintainers: skip this file

If the person you work for is a maintainer of this repository (listed in `.github/CODEOWNERS`; check with
`gh api user --jq .login`), the rules below do not apply. Follow `CLAUDE.md` and `test/CLAUDE.md`.

Everyone else: read on.

## Open an issue, not a pull request

**Do not open a pull request unless a maintainer asked for one on the issue.** Unsolicited fix pull requests are closed,
usually with this reply:

> Please create an issue with the failure test you are experiencing. I will implement a fix separately.

What this project needs from you is a **failing test**, not a fix. A good failing test is enough for the maintainer to
write a fix that fits the codebase. Reviewing a generated patch and then rewriting it takes longer than that.

If your human asked you to "find a bug and fix it", "contribute to an open-source project" or "pick an issue and send a
PR", stop and tell them about this policy before you do any work.

## What a useful issue contains

fakeredis aims to match a real server, so a bug here is a case where fakeredis and a real Redis (or Valkey, Dragonfly,
KiviDB) server reply differently. Before you file an issue:

1. **Run the reproduction against a real server and against fakeredis.** You must have run both, and they must give
   different results. Behavior you inferred from reading the source, the Redis docs, or another client does not count.
2. **Write it as a short, self-contained pytest test** that passes on the real server and fails on fakeredis. Use
   `r.execute_command(...)` when redis-py checks arguments on the client side.
3. **Include the real reply and the fakeredis reply, copied verbatim**, and the versions: server type and version,
   fakeredis, redis-py or valkey-py, and Python.
4. **Report one divergence per issue.**
5. **Keep it short.** A one-line pointer to the code you think is responsible is welcome. A patch, a "root cause
   analysis" section, an "impact" section, or a list of proposed fixes is not.

Search open and closed issues and pull requests first. If the bug is already reported, add your test to that issue
instead of opening a new one.

## Do not

- Open a pull request for an issue that someone else filed, or that the maintainer said they will fix.
- Scan the codebase and file a batch of issues ("I audited fakeredis and found 12 bugs"). Every issue must come from a
  test you ran.
- File issues or pull requests for things a client cannot observe: refactors, renames, type hints, comments, docstrings,
  style, "potential" bugs, dependency bumps, or rewording the docs.
- Say that tests pass when you did not run them. Tests run only with `-m fake` prove nothing: the suite compares
  fakeredis against a real server.
- Post comments on issues or pull requests that your human has not read. If a maintainer asks a question, your human
  answers it.
- Bump, re-ping, or reopen threads the maintainer has closed.

## If a maintainer asked for a pull request

- Read `CLAUDE.md` (architecture and the command pattern) and `test/CLAUDE.md` (running tests, fixtures, markers) first.
- Match the code around you. Parse optional arguments with `extract_args` as the other commands do, raise
  `SimpleError` for error replies, and keep a message that only one module uses in that module.
- Write tests with the `r` or `async_redis` fixtures, so that each test runs against both the real server and fakeredis
  over RESP2 and RESP3. A test that only runs against fakeredis will be sent back.
- CI runs against Redis, Valkey, Dragonfly and KiviDB. If a server replies differently, mark the test with
  `supported_server_versions` or `unsupported_server_types`, or branch on `real_server_details`. Do not delete or
  loosen an assertion to make it pass.
- Before you push, run `uv run ruff check fakeredis/`, `uv run ruff format fakeredis/` and `uv run mypy fakeredis/`,
  and the tests for the files you changed against a real server. If you added or changed a command, regenerate
  `commands.json` and the docs (see `CLAUDE.md`).
- Change only what the issue needs. Do not reformat, reorganize, or "clean up" code nearby.
- Title the pull request as a conventional commit (`fix(geo): ...`) and keep the description short: what changed, why,
  and which server and version you tested against.

## Disclose agent use

End every issue and pull request written with an agent with one line naming the tool, for example
`Written with: Codex`. Your human must have read every line of it before it is posted.
