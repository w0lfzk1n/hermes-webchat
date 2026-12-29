# Compatibility with Hermes core

The plugin lives outside the Hermes source tree and only talks to the gateway through
`BasePlatformAdapter` plus a handful of documented/private module seams. This file
records every core change that required an adapter change, so the next audit has a
checklist.

**Last verified against:** Hermes **v1.0.4** (`3158e0779ad`, 2026-12-16) —
`smoke_test.py` green, `hermes plugins validate` + `hermes plugins doctor webchat` pass.

`compatibility.json` holds the machine-readable verified list (`hermes.verified`). The
webapp `/update` preflight reads it (local checkout and `origin/main`) and, when a newer
Hermes release is not listed, runs `compat_probe.py` against the target commit's source
before letting Hermes' own updater run. Update the manifest in the same release that
verifies a new Hermes version.

## Core seams used

| Seam | Used for |
|---|---|
| `gateway.platforms.base.BasePlatformAdapter` | base class + hooks (`send`, `edit_message`, `set_status_text`, `send_*` media, approvals, clarify, slash confirm) |
| `gateway.platform_registry.PlatformEntry` / `platform_registry` | registration in `register()` |
| `gateway.config.PlatformConfig` | config object handed to the adapter |
| `hermes_cli.commands.COMMAND_REGISTRY` | command panel list (optional import; panel is empty if absent) |
| `approval.gate.clarify_gateway` (older: `tools.clarify_gateway`) | slash-confirm resolution |
| `approval.gate` (older: `tools.approval`) | approvals: `resolve_gateway_approval_card`, `list_gateway_approvals`, `observe_gateway_settle` |
| `gateway.platforms.event.MessageEvent` | inbound event shape |

`adapter._core_module("approval.gate", "tools.approval")` resolves new paths first and
falls back to legacy shims, so both layouts work. `hermes plugins validate` flags these
private imports under its catalog rule — they are the seams the plugin needs; the smoke
suite is what catches a move.

## Hermes v1.0.4 — `gateway.stream_events` removed

- `gateway/stream_events.py` was deleted, together with the base hooks
  `render_message_event()` / `format_tool_event()`. The overrides were dead code that
  imported a missing module and were removed. The browser still understands the old
  `delta` / `segment_break` / `tool` frames in case a future core reintroduces them.
- **Commentary** is now a plain `send(metadata={"_interim_send": True})`. `send()`
  recognises it and emits the `commentary` frame + a transcript row with role
  `"commentary"`, instead of storing it as an assistant answer.
- **Streaming** is `send(metadata={"expect_edits": True})` followed by repeated
  `edit_message()` on that id. `edit_message()` tracks those ids, rewrites the transcript
  row in place (`TranscriptStore.replace_text`) and emits `edit kind:"answer"`. Edits of
  an untracked id stay the tool-progress lane (row dropped, `kind:"progress"`). Before
  this change every edit dropped the row, so with streaming enabled the final answer
  would have vanished from history.
- The **"⏳ Working — N min" heartbeat** is an interim send that the gateway then *edits*.
  Those ids are tracked too: the edit drops the ephemeral commentary row and emits
  `edit kind:"commentary"`, so the UI rewrites one line in place instead of stacking a
  chip per minute.
- Re-verified unchanged: `supports_status_text` / `set_status_text`,
  `display.platforms.webchat.tool_progress`, the approval chain, clarify / slash-confirm
  hooks, `MessageEvent` (additive fields only), `standalone_sender_fn`, registration.

## Hermes v1.0.0 (`2e0157dd930`) — approval stack moved

| before | now |
|---|---|
| `tools.approval` | `approval.gate` |
| `tools.approval_gateway_wait` | `approval.gateway_wait` |
| `tools.clarify_gateway` | `approval.clarify_gateway` |

Old paths remain as shims returning the same module object. Two contract changes:

- **Deny-only until the card renders the full command.** Approval entries start with
  `card_deny_only = True`; an approve press returns 0 until the base lifts the restriction
  inside `send_exec_approval()` via `card_shows_whole_command()`. The adapter only
  overrides `_send_exec_approval_prompt()`, so the lift happens automatically. Deny
  always works. Smoke covers: refused while restricted → base render lifts → press lands.
- **No FIFO fallback.** A press without a `request_id` resolves nothing.
  `resolve_gateway_approval_card` takes `actor_id`, `admin_ids`, `extra`, `admitted`
  (keyword-only); `actor_id=None` skips the authority check (single-user surface).

## Gateway update `bf0203a794` → `2bd378ed1b` (2026-11-05)

- **Request-scoped approvals** — `ExecApprovalPrompt.request_id` is the id a button
  surface answers with. Cards are keyed by request id (two queued approvals no longer
  overwrite each other) and the browser echoes the id on the press.
- **`MessageEvent.media_filenames`** — parallel list carrying original display names;
  populated from `CachedMedia.display_name`.
- **`SendResult.raw_response["failure_notice_sent"]`** — a media adapter that posted its
  own failure notice sets it; this adapter returns `success=False` and lets the base
  handle notices.
- Hermes ships a **native Webapp listener** (`gateway/webapp_listener.py`, config
  `webapp.enabled`, default `127.0.0.1:9120` — the same port this plugin uses by
  default). Keep `webapp.enabled` off or move one of the two ports. Its token lives in
  `~/.hermes/webapp/`; this plugin's data stays in `~/.hermes/webchat/`.

## Behaviour notes that are not version-specific

- A top-level `platforms:` key in `config.yaml` **wins** over `gateway.platforms:`
  (`gateway/config.py:from_dict.pick`).
- Tool progress text is dropped unless the adapter overrides `edit_message`; this plugin
  does, and additionally disables the text lane per platform
  (`display.platforms.webchat.tool_progress: false`) in favour of the live status hook.
- `supports_exec_approval_buttons` is probed **on the class** — it must be a
  `@classmethod`, or the gateway refuses to deliver approval cards.
- `AuthStore` reads `auth.json` once at construction; a credential created after the
  gateway started needs a gateway restart.
- `web.Application(client_max_size=…)` is global and only enforced by `read()` /
  `multipart()`; `/api/upload` therefore streams `request.content.iter_chunked()` under
  its own cap so the JSON surface keeps its 64 KiB ceiling.

## Re-auditing after a Hermes update

1. `git -C ~/.hermes/hermes-agent log --oneline <last-audited>..HEAD -- gateway/ approval/ hermes_cli/commands.py`
2. `scripts/smoke.sh` against the new core (no gateway needed).
3. Check the base class hooks this plugin overrides still exist and are still called
   (`grep -n "def <hook>" gateway/platforms/base.py` and call sites under `gateway/`).
4. `scripts/e2e.sh` against a running gateway for the live paths (approval card, slash
   command, `/stop`).
5. Update this file + the "Verified against" line in `README.md`.
