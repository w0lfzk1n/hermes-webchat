# Architecture

Hermes Web Chat is a **platform adapter plugin**, not a separate agent client. Hermes
discovers it under `~/.hermes/plugins/webchat`, calls `register(ctx)`, and from then on
treats the web UI like any other messaging platform: inbound messages arrive as
`MessageEvent`s, outbound messages go through `send()` / `edit_message()` and the other
hooks of `BasePlatformAdapter`.

## Modules

| Module | Responsibility |
|---|---|
| `__init__.py` | `register(ctx)` — registers the platform (`PlatformEntry`: name, check_fn, factory, `standalone_sender_fn`, allow-all env). |
| `adapter.py` | `WebChatAdapter(BasePlatformAdapter)`. Owns the aiohttp app (`WebApp`), the WebSocket clients, the transcript/chat/media stores, approvals/clarify/slash-confirm cards, `set_status_text`, `standalone_send`, and the streaming/commentary routing. |
| `webapp.py` | HTTP routes + `/api/ws`. Every route except `/api/health` and `/` is auth-guarded. Also houses the pure functions for the command list (`_gateway_commands`) and self-update (`_update_status`, `_update_pull`). |
| `auth.py` | `AuthStore` — scrypt password hash (`auth.json`, 0600), HMAC-SHA256 signed session cookies (`username\|issued\|nonce.signature`), per-IP failure throttle. |
| `store.py` | `ChatStore` (`chats.json`), `TranscriptStore` (`transcripts/<chat>.jsonl`), `MediaStore` (`media/<id><ext>`). Atomic writes, 0600 files / 0700 dirs. |
| `preflight.py` | Preflight for Hermes' own `/update`: `hermes update --check`, local/upstream `compatibility.json` coverage, target-source probe. |
| `compat_probe.py` | Static AST probe of a Hermes source tree for the API surface the plugin imports/hooks (also a standalone CLI). |
| `compatibility.json` | Machine-readable list of Hermes versions this plugin release was verified against (`hermes.verified`). |
| `ui/index.html` | The whole SPA (CSS + JS inline). Re-read from disk when its mtime changes, so UI edits show on reload without a gateway restart. |

## Startup

```
plugin loader → __init__.register(ctx) → gateway constructs WebChatAdapter(config)
  connect()          → builds WebApp, starts aiohttp on host:port, starts broadcaster
  connect() again    → (is_reconnect) keeps state, re-binds if needed
  disconnect()       → stops site + broadcaster
```

The adapter runs on the gateway's event loop. `handle_message(event)` (the base class
pipeline) parses `/slash` commands, runs the agent turn, and streams progress via the
hooks below.

## Gateway → adapter hooks used

| Hook | Purpose here |
|---|---|
| `send(chat_id, content, reply_to, metadata)` | final answers, media captions, standalone/cron delivery. `metadata["_interim_send"]` → commentary row + `commentary` frame. `metadata["expect_edits"]` → id recorded as a streaming answer. |
| `edit_message(chat_id, message_id, content, finalize=)` | streaming answer updates (`kind:"answer"`, transcript row text rewritten in place) or tool-progress chrome (`kind:"progress"`, transcript row dropped). |
| `set_status_text(chat_id, text)` + `supports_status_text = True` | per-tool live status (`tool.started` → phrase, `tool.completed` → clear). The UI groups these into `Tool · <kind>` blobs; phrases are also stored as `tool` transcript rows. |
| `send_typing` / `stop_typing` | typing indicator. |
| `send_image_file`, `send_document`, `send_video`, `send_voice` | outbound media: stored in `MediaStore`, emitted as a `media` frame with an id (bytes fetched by the browser from `/api/media/{id}`). |
| `send_exec_approval` + `_send_exec_approval_prompt` | approval card keyed by `request_id`; `resolve_approval(request_id, choice)` calls the core resolver. |
| `send_clarify`, `retire_clarify_card` + `resolve_clarify` | clarify card with choice buttons / open text. |
| `send_slash_confirm` + `resolve_slash_confirm` | three-option slash confirmation card. |
| `supports_exec_approval_buttons` (classmethod) | declares button support — the gateway probes it on the class. |
| `standalone_send(...)` | out-of-process delivery (`hermes send`, cron in another process): writes transcript directly. |

Commentary, streamed text and progress all arrive through `send()` / `edit_message()`;
the plugin no longer overrides `render_message_event` / `format_tool_event` (removed
from the core in Hermes v1.0.4).

## Browser ⇄ server protocol

Single WebSocket at `/api/ws` (session cookie required). JSON frames.

Client → server (`type`):

| type | fields | meaning |
|---|---|---|
| `send` | `chat_id`, `text` | new user message (plain text or `/slash` command) |
| `steer` | `chat_id`, `text` | inject guidance into the running turn |
| `stop` | `chat_id` | interrupt the running turn |
| `approve` | `request_id`, `choice`, … | answer an approval card |
| `clarify` | `clarify_id`, `response` | answer a clarify card |
| `slash_confirm` | `confirm_id`, `choice` | answer a slash-confirm card |
| `typing` | `chat_id` | browser is typing (optional) |
| `ping` | — | keepalive (25 s interval); answered with `pong` |

Server → browser (`type`):

| type | fields | meaning |
|---|---|---|
| `hello` | chats, pending cards, … | sent on connect; replays the live state for this browser |
| `user` | chat_id, text, ts | the user's message echoed to every tab |
| `message` | chat_id, message_id, text, ts | an assistant message (final or newly opened bubble) |
| `edit` | chat_id, message_id, kind (`answer` / `progress` / `commentary`), text, finalize | in-place rewrite of an existing bubble/line |
| `commentary` | chat_id, message_id, text, ts | interim assistant text or a gateway status line |
| `status` | chat_id, text | live tool status phrase |
| `typing` | chat_id, on | typing indicator |
| `approval` / `clarify` / `slash_confirm` | card payload | interactive card |
| `resolved` | kind, … | card settled (e.g. approval expired/timed out) |
| `media` | chat_id, media_id, name, mime, ts | agent → browser attachment |
| `user_media` | … | browser → agent attachment echo |
| `error` | text | transport-level error |
| `pong` | — | ping reply |

(`delta`, `segment_break` and `tool` frames are still understood by the UI for forward
compatibility, but nothing emits them since v1.0.4.)

## HTTP API

| Route | Auth | Purpose |
|---|---|---|
| `GET /` | no | the SPA (re-read on mtime change) |
| `POST /` | no | 303 → `/` (handles challenge-born reloads; other methods still 405) |
| `GET /api/health` | no | liveness probe |
| `POST /api/login` / `POST /api/logout` | no / yes | session lifecycle |
| `GET /api/me` | yes | identity |
| `POST /api/password` | yes | rotate password + signing secret |
| `GET /api/chats` / `POST /api/chats` | yes | list / create chats |
| `GET /api/chats/{id}/messages` | yes | chat + transcript rows |
| `POST /api/chats/{id}/delete` | yes | delete chat |
| `POST /api/chats/{id}/rename` | yes | set title (does not bump `updated`) |
| `POST /api/chats/{id}/pin` | yes | pin/unpin (`{"pinned": bool}`); does not bump `updated` |
| `POST /api/pins/reorder` | yes | set pinned display order (`{"order": [pinned ids]}`; must be a permutation of the pinned set); does not bump `updated` |
| `POST /api/upload` | yes | raw file body; metadata in `X-File-Name`, `X-Caption`, `X-Chat-Id` |
| `GET /api/media/{id}` | yes | attachment bytes (id validated `^[0-9a-f]{16}$`) |
| `GET /api/commands` | yes | gateway-runnable slash commands (command panel) |
| `GET /api/update` | yes | git status vs upstream (read-only fetch) |
| `POST /api/update` | yes | fast-forward pull; refuses dirty trees |
| `GET /api/hermes/update-check` | yes | preflight for Hermes' own `/update`: update availability, webapp coverage (local + origin/main), static probe of the target source |
| `GET /api/ws` | yes | WebSocket |

## Data on disk (`~/.hermes/webchat/`)

```
auth.json                 hashed credential + token signing secret (0600)
chats.json                [{id, title, created, updated, pinned, pinned_rank}, …]
transcripts/<id>.jsonl    {role, text, ts, message_id?, …} per line
media/<id><ext>           attachment bytes (0600)
```

Transcript roles: `user`, `assistant`, `commentary`, `tool`, `notice` (approval requests
are persisted as notices; legacy `approval` rows are mapped on render). Chat `updated`
is the sort key of the sidebar; renaming deliberately leaves it untouched.

## Attachments

Two stores, two consumers: the gateway's media cache (a host path the agent's tools read)
and `MediaStore` (bytes served to the browser by id). The browser sends a file as a raw
body to `/api/upload`; the adapter caches it via the framework (`cache_media_bytes_async`)
and builds the same `MessageEvent` the Telegram/Discord adapters would
(`media_urls`, `media_filenames`, `media_types`, `media_text_inlined=[False]`,
`message_type=PHOTO|DOCUMENT`). Staging (drop/paste/pick) happens entirely client-side in
`S.staged`; only Send uploads.

## Background tasks

- **Broadcaster** — drains an `asyncio.Queue` of frames to every connected WebSocket;
  adapter hooks call `_emit(frame)` which is safe from other threads (uses
  `call_soon_threadsafe`).
- **Approval watch** — per pending approval an observer on the gateway's wait
  (`observe_gateway_settle`) removes the card on timeout/interrupt and emits `resolved`;
  `_prune_stale_approvals()` runs on every `hello` against
  `list_gateway_approvals()`.
- **WS ping** — 25 s client ping, `pong` reply.
