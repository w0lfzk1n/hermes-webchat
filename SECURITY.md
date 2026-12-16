# Security policy

## Reporting a vulnerability

Please report vulnerabilities **privately** — use GitHub's *Security → Report a
vulnerability* (private vulnerability reporting) on this repository, or open a minimal
issue that only asks for a contact channel if that option is unavailable. Do not post
exploit details, live credentials or personal data in a public issue.

## What this project is

Hermes Web Chat is a platform adapter plugin for
[Hermes Agent](https://hermes-agent.nousresearch.com/docs). Anyone who can log in to the
web UI can drive the Hermes agent on that host with the agent's full tool set (terminal,
files, whatever is configured). Treat the login as **root-equivalent** and expose the
port accordingly.

## Posture

- Single-user credential in `~/.hermes/webchat/auth.json` (0600): scrypt password hash,
  HMAC-SHA256 signed session cookie, per-IP login throttling (8 failures → 5 minute
  throttle). Password change rotates the signing secret and invalidates other sessions.
- HTTP only. Use a VPN/overlay network or a TLS-terminating reverse proxy
  (`cookie_secure: true`) — do not expose the port directly to the internet.
- Uploads are size-capped and streamed; the JSON API is capped at 64 KiB per request.
- Media is served by validated 16-hex ids to authenticated sessions only.
- The self-update endpoints run `git fetch` / `git pull --ff-only` inside the plugin
  checkout, require a session cookie, and refuse dirty working trees. They never accept
  user-supplied commands or paths.
- Chat data, transcripts, media and credentials live under `~/.hermes/webchat/` and are
  not part of the repository.

## Supported versions

The latest release on `main` receives fixes. Older versions are not maintained.
