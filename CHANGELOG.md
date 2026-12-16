# Changelog

## 0.5.4 — 2026-12-16

- Composer: **Send**, **Attach (📎)** and **Steer** are one toolbar row under the
  full-width textbox — Attach + Steer left, Send right-aligned — instead of a vertical
  stack taller than the input box.
- README: batched-release and verification policy documented; screenshot refreshed.

## 0.5.3 — 2026-12-16

- `/restart` now asks for confirmation when typed into the composer, not only when
  clicked in the command panel (both share one guard).

## 0.5.2 — 2026-12-16

- The served page cache is keyed on `plugin.yaml`'s mtime as well as `ui/index.html`'s,
  so the header version refreshes after a release bump even when the HTML was not
  touched.

## 0.5.1 — 2026-12-16

Documentation and release tooling — no runtime behaviour change.

- README: table of contents, a disclaimer stating the project is independent and not
  affiliated with Hermes, a Compatibility matrix (Hermes v1.0.0–v1.0.4 verified with
  the smoke suite), a Documentation index and a Contributing section.
- `dev` branch for integration/testing; `main` is the released line followed by the
  in-app Update button.
- GitHub Actions: `release.yml` creates a GitHub release with changelog notes on every
  `v*` tag push; `ci.yml` compiles the Python sources and checks shell scripts.

## 0.5.0 — 2026-12-16

First public release.

- **Command panel**: searchable list of all gateway-runnable Hermes slash commands
  (`GET /api/commands` from `hermes_cli.commands.COMMAND_REGISTRY`), grouped by category;
  click to run, argument-taking commands are placed in the composer, `/restart` confirms
  first.
- **Self-update**: header version + **Update** pill when the git checkout is behind
  upstream (`GET /api/update`), changelog preview, `POST /api/update` fast-forward pull
  (refuses dirty trees), then **Reload page** for UI-only updates or **Restart gateway**
  (runs `/restart`) for backend updates.
- Sidebar buttons renamed to **Password** and **Sign out**.
- Header always shows the plugin version as a link to the GitHub repository;
  the composer hint line is no longer truncated.
- Compatibility with Hermes v1.0.4: commentary via `send(metadata={"_interim_send": True})`,
  streamed answers via `send(expect_edits=True)` + `edit_message()` (transcript row
  rewritten in place, `edit kind:"answer"`), heartbeat lines rewritten in place
  (`edit kind:"commentary"`), removed the dead `stream_events` hooks.
- Default login username is now `admin`; `make_icon.py` takes the render path as an
  argument.
- Install/test scripts (`scripts/install.sh`, `scripts/smoke.sh`, `scripts/e2e.sh`) and
  English documentation (`README.md`, `docs/`).

## 0.4.x — 2026-11 / 2026-12

- Hermes v1.0.0 compatibility: approval modules moved to `approval.*`, Deny-only cards
  lifted by the base on render, no FIFO fallback, request-scoped presses.
- Approval cards: retired on timeout/interrupt via gateway settle observer, pruned on
  reconnect, legacy transcript rows rendered as notices.
- Attachments are staged above the composer (drop/paste/pick) and sent with Send; caption
  goes on the first upload only.
- New chat closes the sidebar drawer.
- `POST /` answers 303 → `/` (managed-challenge reload fix); 400/404/405/413/5xx logged
  with proxy headers.
- Chat rename (inline edit, `POST /api/chats/{id}/rename`) without reordering.
- Out-of-process delivery (`standalone_sender_fn`) for `hermes send` and cron.
- Tool calls grouped per kind into `Tool · <kind>` blobs showing the command/tool used.

## 0.1.0 — 2026-10

- Initial plugin platform adapter: aiohttp HTTP/WebSocket UI with login, chats,
  transcripts, media both ways, approvals, clarify, slash confirm, `/steer`, `/stop`.
