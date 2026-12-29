# Hermes Web Chat

A self-hosted web frontend for [Hermes Agent](https://hermes-agent.nousresearch.com/docs).
It ships as a **platform adapter plugin**: Hermes loads it like the bundled Discord or
Telegram adapters, and it serves a login-protected HTTP/WebSocket chat UI on its own port.
Drive Hermes from any browser — laptop, tablet, phone — with no client install, no build
step and no CDN.

![Hermes Web Chat](docs/screenshot.png)

```
browser  ──HTTP/WS──►  webchat platform adapter (aiohttp, inside hermes-gateway)
                            │  handle_message(event)
                            ▼
                      gateway runner → agent → tools
                            ▲
                            └── send() / edit_message() / approvals / clarify / media
```

## Table of Contents

- [Disclaimer](#disclaimer)
- [Features](#features)
- [Requirements](#requirements)
- [Compatibility](#compatibility)
- [Install](#install)
- [Configuration](#configuration)
- [Using the UI](#using-the-ui)
- [Self-update](#self-update)
- [Proactive delivery](#proactive-delivery)
- [Security](#security)
- [Development](#development)
- [Documentation](#documentation)
- [License](#license)
- [Contributing](#contributing)

## Disclaimer

Hermes Agent ships its own web interface — I know that, and this is not it. I built this
webchat because I wanted a **dedicated, self-contained web frontend** for Hermes that I
control end to end: one page, its own login and chat history, a command panel and a
built-in update flow, packaged as a platform plugin instead of a separate client.

- **Not affiliated with Hermes.** This is an independent community project. It is not
  part of, endorsed by, or connected to the Hermes Agent project or its authors.
- **Tracks Hermes releases.** Core updates are followed shortly after release: when a
  change touches an interface this plugin relies on, the adapter is patched and a new
  version published. The last verified core version is stated under
  [Requirements](#requirements), and every compatibility change is recorded in
  [docs/compatibility.md](docs/compatibility.md).
- **Always free.** MIT licensed — free to use, modify and share, with no paid tier or
  account. See [LICENSE](LICENSE).

## Features

- **One page, zero dependencies** — the whole UI is a single `ui/index.html` (vanilla JS,
  dark theme, works offline). The server side is `aiohttp`, which Hermes already ships.
- **Real platform parity** — sessions, streamed answers, interim commentary, tool trace,
  exec approvals, clarify prompts, slash confirmations, `/steer`, `/stop`, scheduled
  delivery and background notifications behave like on any other Hermes platform.
- **Command panel** — a searchable list of every gateway-runnable Hermes slash command
  from the core registry (`/restart`, `/model`, `/new`, `/status`, …), grouped by
  category. Click a no-argument command to run it; commands that take arguments are
  placed in the composer. `/restart` and `/update` (clicked or typed in the composer)
  ask for confirmation first: `/update` updates the Hermes harness on the host — not
  the webapp plugin — and the gateway restarts afterwards.
- **Built-in self-update** — when the plugin checkout is behind its upstream branch a
  small **Update** pill appears in the header. It shows the pending changelog, pulls
  with `git pull --ff-only`, and then either reloads the page (UI-only change) or offers
  a **Restart gateway** button (backend change).
- **Attachments both ways, staged never auto-sent** — drag & drop, paste or 📎 only
  *stage* files above the composer; they are uploaded with Send (composer text is the
  caption). Files the agent sends back arrive as download links (served by id, never
  inline base64) and survive a reload.
- **Approval cards you can trust** — keyed by request id, retired when the gateway
  settles (timeout, interrupt, another surface), pruned on every reconnect, and never
  replayed from history as live buttons.
- **Proactive delivery** — a chat is a delivery target: in-gateway cron pushes live to
  open tabs, and `hermes send -t webchat:<chat>` works from scripts and systemd units
  via the plugin's standalone sender.
- **Small, auditable auth** — scrypt password hash, HMAC-signed session cookie, per-IP
  login throttling, one-user model. Password rotation invalidates every other session.

## Requirements

- A working [Hermes Agent](https://hermes-agent.nousresearch.com/docs) install with the
  gateway (`hermes-gateway` service or `hermes gateway run`). The plugin imports the
  gateway's base adapter, so it must run **inside** the Hermes gateway process.
- Python from the Hermes virtualenv (it already has `aiohttp`).
- For the update button: the plugin directory should be a git checkout with an upstream
  branch (true for both `hermes plugins install` and a cloned repo).

Verified against Hermes **v1.1.2** (`d8778557d325`, 2026-12-29). Compatibility notes for
every core change that touched the plugin live in
[docs/compatibility.md](docs/compatibility.md).

## Compatibility

Tested against each Hermes release with the plugin's own smoke suite (164 checks
on current `dev`) run against the tagged core checkout:

| Hermes Agent | Result |
|---|---|
| **v1.1.2** (current) | Verified — smoke suite green |
| v1.0.4 | Verified — smoke suite green |
| v1.0.3 | Verified — smoke suite green |
| v1.0.2 | Verified — smoke suite green |
| v1.0.1 | Verified — smoke suite green |
| v1.0.0 | Verified — smoke suite green |
| v0.23.x and older | Not supported — the approval API moved in v1.0.0; use an older plugin revision |

Every core change handled by the adapter is recorded in
[docs/compatibility.md](docs/compatibility.md). When a new Hermes release lands the
plugin is re-tested and patched shortly after, with a new plugin release if anything moved.

## Install

### A. `hermes plugins install` (recommended)

```bash
hermes plugins install <owner>/<repo> --enable
```

Then configure the platform and the one required environment variable:

```bash
hermes config set platforms.webchat.enabled true
hermes config set platforms.webchat.host 127.0.0.1     # or 0.0.0.0 / a VPN address
hermes config set platforms.webchat.port 9120

# inbound events must pass gateway authorization; the HTTP login is the real gate
grep -q '^WEBCHAT_ALLOW_ALL_USERS=' ~/.hermes/.env || \
  echo 'WEBCHAT_ALLOW_ALL_USERS=true' >> ~/.hermes/.env

hermes gateway restart        # from a shell outside the gateway
```

`plugins.enabled` is a real gate: without the entry the plugin is discovered but never
loaded. `--enable` writes it.

Also switch the platform's tool-progress text lane off so tools show up in the live
status line instead of as fake assistant bubbles:

```bash
hermes config set display.platforms.webchat.tool_progress false
```

### B. Development checkout

```bash
git clone <repo-url> ~/dev/webchat
cd ~/dev/webchat
scripts/install.sh                 # validates, symlinks into ~/.hermes/plugins/webchat, sets config
```

Or do it by hand:

```bash
ln -s ~/dev/webchat ~/.hermes/plugins/webchat
hermes plugins validate ~/dev/webchat     # manifest + register() probe
hermes plugins doctor webchat             # runtime import check
hermes plugins enable webchat
```

### First login

The UI starts with **no credentials** and shows the login card. Create the first
password from the host (no echo):

```bash
python ~/dev/webchat/reset-password.py
# or non-interactively:
WEBCHAT_NEW_PASSWORD='at-least-8-chars' python ~/dev/webchat/reset-password.py --from-env
```

The default username is `admin` (override with `--username`). Afterwards the password
can be changed from the sidebar (**Password**) — that rotates the signing secret too,
so every other signed-in browser is logged out.

## Configuration

`~/.hermes/config.yaml` — put the platform under the **top-level** `platforms:` key
(a top-level key wins over `gateway.platforms:`):

```yaml
platforms:
  webchat:
    enabled: true
    host: 0.0.0.0
    port: 9120
    # cookie_secure: false   # set true only when TLS terminates in front (reverse proxy)
    # max_upload_mb: 25      # per-file cap for browser uploads (also bounded by the
    #                        # framework's inbound-media limit, whichever is smaller)
    # max_media_mb: 25       # per-file cap for files the agent sends back
```

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | platform on/off |
| `host` | `127.0.0.1` | bind address (`0.0.0.0` for LAN + VPN, a VPN IP for VPN only) |
| `port` | `9120` | listen port |
| `cookie_secure` | `false` | mark the session cookie `Secure` (only with TLS in front) |
| `max_upload_mb` | `25` | browser → agent attachment limit |
| `max_media_mb` | `25` | agent → browser attachment limit |

All plugin state lives under `~/.hermes/webchat/` (owner-only): `auth.json` (hashed
credential + token secret), `chats.json`, `transcripts/*.jsonl`, `media/`. It is
independent from the other Hermes surfaces and never written to git.

## Using the UI

| Element | What it does |
|---|---|
| **+ New** | new chat (closes the sidebar drawer on narrow screens) |
| chat title | click to rename; renaming does not reorder the activity-sorted sidebar |
| chat ★ / ☆ | pin a chat to the top of the sidebar (pinned chats stay above the rest; pinning does not count as activity) |
| pinned ▲ / ▼ | move a pinned chat up or down inside the pinned block (order is persisted) |
| **/ Commands** | searchable panel of all gateway-runnable slash commands |
| **Stop** / **Steer** | stop / steer the running turn |
| **Password** | rotate password + signing secret (other sessions are signed out) |
| **Sign out** | clear the session cookie |
| **Update (N)** | appears when the git checkout is behind upstream |
| header version | always shown, links to the GitHub repository |

**Attachments.** Drop, paste or pick files — they appear in a strip above the composer
with a thumbnail, name, size and ×. Nothing is uploaded until **Send**; any text in the
composer becomes the caption of that message. Staged files are cleared when you switch
chat or start a new one.

**Approvals & clarify.** Exec approvals render as a card with the command and buttons
(Approve once / Always / Deny). The card is tied to its request id: clicking a button
resolves exactly that request, and the card is disabled/removed when the gateway settles
it elsewhere (timeout, `/approve` on another surface, interrupt).

**Command panel.** The list is built from `hermes_cli.commands.COMMAND_REGISTRY` with
the same filter the gateway uses (CLI-only commands are excluded unless a config gate
lifts them), so it only offers commands the gateway will accept. Typing filters by name,
description or alias; `Enter` runs the first match, `Esc` closes. The gateway still
applies its own per-platform slash policy when a command is sent.

## Self-update

The **Update** pill calls two small endpoints (both authenticated):

- `GET /api/update` — runs `git fetch`, reports `{version, head, branch, upstream,
  dirty, behind, ahead, commits[]}`. Read-only.
- `POST /api/update` — refuses on a dirty working tree, runs `git pull --ff-only`, then
  reports `{before, after, changed[], version_before, version_after, ui_only,
  restart_required}`.

After a successful pull the dialog behaves differently depending on what changed:

- only `ui/` changed → **Reload page** (the UI is re-read from disk on mtime);
- anything else changed → **Restart gateway**, which sends `/restart` through the normal
  message path. The page reconnects automatically when the gateway is back.

Because adapter code lives in the gateway process, the restart step is what actually
loads backend changes. The update button is skipped (with an explanation) when the
plugin directory is not a git checkout.

### Preflight for Hermes' own `/update`

`/update` is Hermes' harness updater, not the plugin update above. Before the browser
hands it to the gateway it calls `GET /api/hermes/update-check`:

1. `hermes update --check` reports whether an update exists and which version/commit
   it would install; no update → nothing is sent.
2. `compatibility.json` — first this checkout, then `origin/main` of the plugin repo —
   is checked for that Hermes version in `hermes.verified`:
   - listed locally → **covered**, confirm and send `/update`;
   - listed upstream → **covered by a webapp update**, confirm (update the plugin
     afterwards via the header Update button).
3. If no manifest entry covers it, `compat_probe.py` inspects the target Hermes source
   (pure AST on a `git archive` of the target commit — no checkout, no imports):
   - every module/class/function/field the webapp depends on is present → **no known
     breakage**, the user chooses whether to update anyway;
   - something is missing → **refused**, the missing APIs are listed and nothing is
     sent.

`compatibility.json` is the machine-readable counterpart of the Compatibility table;
bump `hermes.verified` when a Hermes release has been smoke-tested. The probe covers
the import seams (`BasePlatformAdapter`, `MessageEvent`/`MessageType`, approval and
clarify gateways, `slash_confirm`, `get_hermes_home`) and the `register_platform` /
`PlatformEntry` contract.

## Proactive delivery

```bash
# in-gateway cron: pushed live to every open tab and persisted
hermes cron create "every 15m" --deliver webchat:<chat-id>

# out-of-process (scripts, systemd, watchers): persisted, shows on next load
hermes send -t webchat:<chat-id> "watcher: job finished"
```

- In-gateway cron resolves the live adapter and calls `send()`.
- Out-of-process delivery uses the plugin's `standalone_sender_fn`: it writes the
  transcript row and bumps the chat's `updated` (no port, no co-resident gateway).
- Unknown chat ids are auto-created, so a target does not have to exist beforehand.
- Bare `webchat` (restart notices, unauthorized-user alerts) needs a home channel:
  send `/sethome` in the chat that should receive them.

## Security

- This UI grants **full agent control** — terminal, files, whatever the agent's tools can
  reach. Treat the login as root-equivalent.
- Traffic is plain HTTP. Run it over a VPN/ZeroTier/Tailscale network or behind a
  TLS-terminating reverse proxy with `cookie_secure: true`. Never expose it directly to
  the internet.
- Bind scope is the strongest network control you have: prefer `127.0.0.1` or a VPN
  address when you do not need LAN access.
- 8 failed logins from one IP throttle that IP for 5 minutes. Password rotation and
  sign-out invalidate tokens by rotating the signing secret.
- Upload bodies stream to disk under a hard cap; the JSON surface stays capped at 64 KiB.
- Media is served only with a session cookie and an id validated against
  `^[0-9a-f]{16}$` (no path traversal).
- Reporting a vulnerability: see [SECURITY.md](SECURITY.md).

## Development

`main` is the released line — the in-app **Update** button follows it. `dev` is the
integration branch for testing changes before they land on `main`.

Releases are cut in batches, not per commit: changes accumulate on `dev`, are verified
with `scripts/smoke.sh` plus the behaviour they touch, and only then is a release made —
`dev` fast-forwarded into `main`, `plugin.yaml` and `CHANGELOG.md` bumped, and a `vX.Y.Z`
tag pushed (the release workflow publishes the GitHub release from the changelog).

```bash
scripts/smoke.sh          # or: python smoke_test.py        (no gateway needed)
scripts/e2e.sh            # or: python e2e_live_test.py [url] [password]  (needs a live gateway)
```

- `smoke_test.py` boots the real adapter + real HTTP app against a throwaway
  `HERMES_HOME` on `127.0.0.1:9121` (override with `WEBCHAT_TEST_PORT`). It covers
  login/throttling/cookies, chat CRUD and rename, WebSocket handshake, inbound dispatch,
  attachments, approvals (including the Deny-only default), clarify/slash hooks,
  commentary/streaming routing, the command list and the update logic (against a
  throwaway local git remote).
- `e2e_live_test.py` drives a **real** gateway end to end: login, WS, a prompt that
  forces a tool call, an approval click, a slash command, then `/stop`.
- `HERMES_PYTHON` overrides the interpreter used by the scripts, `HERMES_AGENT_PATH`
  overrides the core path if Hermes is not at `~/.hermes/hermes-agent`.

### Repository layout

| Path | Purpose |
|---|---|
| `plugin.yaml` | manifest (`kind: platform`) |
| `__init__.py` | plugin loader entry (`register()`) |
| `adapter.py` | `WebChatAdapter` — all gateway integration, frames, approvals, update state |
| `webapp.py` | HTTP routes + WebSocket (auth-guarded, delegates to the adapter) |
| `auth.py` | scrypt hashing, HMAC session cookie, login throttling |
| `store.py` | chat index, JSONL transcripts, attachment store |
| `ui/index.html` | the entire SPA |
| `tools/make_icon.py` | regenerate the icon set from a source render |
| `reset-password.py` | CLI credential set/reset |
| `smoke_test.py`, `e2e_live_test.py` | test suites |
| `scripts/` | `install.sh`, `smoke.sh`, `e2e.sh` |
| `docs/` | [architecture](docs/architecture.md), [compatibility](docs/compatibility.md), [troubleshooting](docs/troubleshooting.md) |

## Documentation

- [docs/architecture.md](docs/architecture.md) — modules, gateway hooks, WebSocket frames,
  HTTP API, on-disk layout
- [docs/compatibility.md](docs/compatibility.md) — core seams used and every Hermes
  update that required an adapter change
- [docs/troubleshooting.md](docs/troubleshooting.md) — login, proxy/405, streaming,
  approvals, update, port conflicts

## License

MIT — see [LICENSE](LICENSE).

## Contributing

Contributions are open — improvements, fixes and bug reports are all welcome.

- **Bug report / feature idea** — open an
  [issue](https://github.com/w0lfzk1n/hermes-webchat/issues) and include the Hermes Agent
  version, the plugin version, what you did and what you saw (logs help).
- **Code or docs** — open a
  [pull request](https://github.com/w0lfzk1n/hermes-webchat/pulls) against the `dev`
  branch (reference the issue if there is one). Keep `scripts/smoke.sh` green.
- Don't open public issues for security problems — see [SECURITY.md](SECURITY.md).
