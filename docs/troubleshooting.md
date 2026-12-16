# Troubleshooting

## Login

**"login rejected" with a correct password.** `AuthStore` reads `auth.json` once when
the gateway starts. If you created or reset the credential afterwards, restart the
gateway. `python reset-password.py --status` shows the configured state.

**Locked out.** 8 failed logins from one IP throttle that IP for 5 minutes. To reset the
credential from the host:

```bash
python reset-password.py                 # prompts for a new password (no echo)
WEBCHAT_NEW_PASSWORD='…' python reset-password.py --from-env
```

Reset also rotates the signing secret, so all browser sessions are signed out.

## UI shows old code

`ui/index.html` is re-read from disk when its mtime changes — editing it only needs a
page reload. Python modules (`adapter.py`, `webapp.py`, `store.py`, `auth.py`) are loaded
once by the gateway; after changing them, restart the gateway (the **Update** dialog's
**Restart gateway** button or `/restart` in chat). Until then you may see the new
frontend against the old backend.

`hermes gateway restart` cannot be run from a shell that the gateway spawned (it kills its
own children); use a separate terminal or the `/restart` command.

## "405: Method Not Allowed" on reload behind a reverse proxy

If the site sits behind a proxy that runs a **managed browser challenge** (Cloudflare
managed challenge is the common one), the challenge flow hands the real page back as the
**response to a POST to the page URL**. The browser's document is then POST-born, so a
reload resubmits the POST. The app answers that with `POST /` → **303 to `/`** (body
ignored) and still returns 405 for every other method on `/`.

If you see 405s about other paths, or the WebSocket (`/api/ws`) keeps reconnecting, the
challenge is also hitting `/api/ws` — the app has its own login, so either skip the
managed challenge for this hostname or gate it with your proxy's identity layer
(Cloudflare Access or equivalent) instead. Any 400/404/405/413/5xx is logged with method,
path, user agent and proxy headers to make this visible.

Also set `cookie_secure: true` when TLS terminates in front, and make sure the proxy
forwards WebSocket upgrades for `/api/ws`.

## Command panel is empty or says "could not load commands"

`GET /api/commands` reads `hermes_cli.commands.COMMAND_REGISTRY` from the installed
Hermes core. An empty list means the import failed (unsupported core layout) — the panel
is optional and simply stays empty; `hermes plugins doctor webchat` shows import errors.
Commands the gateway disallows for this platform are enforced when sent, not in the panel.

## Update button

- **No Update button** — the checkout is not behind its upstream branch, or the plugin
  dir is not a git checkout (`hermes plugins install` and `git clone` both are).
- **"Could not reach the remote"** — `git fetch` failed; check the `origin` remote and
  credentials. The error text from git is shown in the dialog.
- **"Update refused: working tree has local changes"** — commit or stash local edits
  first; the updater never merges or overwrites uncommitted work.
- **"Update refused" with a divergence error** — the local branch and upstream have
  diverged (`git pull --ff-only` refuses); resolve manually on the host.
- After a backend update the page waits for **Restart gateway**; the WebSocket reconnects
  on its own when the gateway is back (backoff up to 15 s).

## Attachments

- Uploads over `max_upload_mb` (or the framework's inbound-media limit) get `413`.
- A dropped file is only **staged** until Send; if nothing was sent, check the strip above
  the composer.
- Files the agent sends back are served by id from `/api/media/{id}`; they require the
  session cookie, so pasting a media URL into another browser gets `401`.

## Approvals

- A card disabled with **"Expired — no longer pending"** means the gateway settled the
  request elsewhere (timeout, interrupt, `/approve` on another surface). That is
  intentional; no action is needed.
- A press without a request id resolves nothing (no FIFO fallback since v1.0.0). Cards
  from an older build must be answered with `/approve` in chat.
- Approval prompts are persisted in the transcript as a plain notice, never as a live
  card, so history reloads clean.

## Streaming and commentary

- Streamed answers need Hermes streaming enabled (`streaming.enabled: true` in
  `config.yaml`). Streaming arrives as `send()` then repeated `edit_message()` — the UI
  updates the bubble in place.
- Interim assistant text and gateway status lines ("⏳ Working — N min") arrive as
  commentary; heartbeat lines are ephemeral and are removed from the transcript once they
  start updating.
- Tool calls show in the header status line and as grouped `Tool · <kind>` blobs. Keep
  `display.platforms.webchat.tool_progress: false` so tools do not also post as bubbles.

## Port conflict

The plugin's default port `9120` is the same default as Hermes' built-in webapp listener
(`webapp.enabled`, bound to `127.0.0.1:9120`). If both are enabled, move one of them:
`hermes config set platforms.webchat.port 9130` or change `webapp.port`.

## Tests

```bash
scripts/smoke.sh                      # no gateway needed; uses a throwaway HERMES_HOME
scripts/e2e.sh [url] [password]       # needs a live gateway with this plugin enabled
```

If `smoke_test.py` cannot import the Hermes modules, set `HERMES_AGENT_PATH` to the core
directory (default `~/.hermes/hermes-agent`) and run it with the Hermes virtualenv's
Python (`HERMES_PYTHON` overrides it for the scripts).
