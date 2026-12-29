"""HTTP + WebSocket surface for the webchat plugin.

Owns the login-protected transport only; every action is delegated to the
adapter object (passed in), so this module can be smoke-tested with a stub.

Routes
------
GET  /                        self-contained SPA (ui/index.html)
GET  /api/health              unauthenticated liveness probe
POST /api/login               {username, password} -> session cookie
POST /api/logout              clear cookie
GET  /api/me                  current identity
POST /api/password            {current, new} -> rotate + re-issue cookie
GET  /api/chats               chat index
POST /api/chats               new chat
GET  /api/chats/{id}/messages transcript
POST /api/chats/{id}/delete   drop a chat
POST /api/upload              raw attachment body -> cached + dispatched to the agent
GET  /api/media/{media_id}    attachment bytes for the UI (both directions)
GET  /api/commands            gateway-runnable Hermes slash commands (command panel)
GET  /api/update              is the plugin checkout behind its upstream branch?
POST /api/update              fast-forward the checkout (refuses a dirty tree)
GET  /api/hermes/update-check preflight for Hermes' own /update (harness update):
                              coverage + static API probe of the target version
GET  /api/ws                  live event socket

Two body-size regimes, deliberately: JSON endpoints keep the tight
``MAX_BODY_BYTES`` cap (enforced by aiohttp's ``client_max_size``), while
``/api/upload`` streams the raw payload in bounded chunks under its own,
much larger limit — so raising the upload ceiling never widens the JSON surface.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from . import preflight as _preflight

from aiohttp import WSMsgType, web

from .auth import COOKIE_MAX_AGE, COOKIE_NAME
from .store import MAX_TITLE

logger = logging.getLogger("gateway.platforms.webchat.web")

REPO_URL = "https://github.com/w0lfzk1n/hermes-webchat"

MAX_BODY_BYTES = 64 * 1024
MAX_WS_MSG_BYTES = 128 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024
DEFAULT_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
_WS_COMMANDS = {"send", "approve", "clarify", "slash_confirm", "stop", "steer", "ping", "typing"}
_PLUGIN_DIR = Path(__file__).resolve().parent
_CATEGORY_ORDER = ["Session", "Configuration", "Tools & Skills", "Info", "Plugins", "Context", "Exit"]
_MEDIA_SNIFF: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


@web.middleware
async def _log_problem_requests(request: web.Request, handler: Any) -> web.StreamResponse:
    """Log the failures that carry diagnostic value, with method, path and edge headers.

    Deliberately quiet about 401/403: an unauthenticated page load hits ``/api/me``
    every time and would flood the log. 405 is the interesting one — aiohttp answers it
    with no trace, and a report of "405 on reload" otherwise cannot be traced back to the
    method and URL that caused it (nor to Cloudflare vs. this app).
    """
    def _interesting(status: int) -> bool:
        return status in (400, 404, 405, 413) or status >= 500

    def _log(status: int) -> None:
        logger.warning("webchat: %s %s -> %s ua=%r cf_ray=%r referer=%r", request.method,
                       request.path_qs[:160], status,
                       request.headers.get("User-Agent", "")[:90],
                       request.headers.get("CF-Ray", ""),
                       request.headers.get("Referer", "")[:120])

    try:
        response = await handler(request)
    except web.HTTPException as exc:  # errors raised by handlers
        if _interesting(exc.status):
            _log(exc.status)
        raise
    if _interesting(response.status):
        _log(response.status)
    return response


class _PayloadTooLarge(Exception):
    """Raised by ``_read_capped`` once an upload exceeds the configured cap."""


def _gateway_commands() -> List[Dict[str, Any]]:
    """Hermes slash commands this surface can actually run.

    Sourced from the core registry (``hermes_cli.commands``) with the gateway's own
    filter — ``cli_only`` entries are dropped unless a config gate lifts them — so the
    panel never offers a command the gateway would reject. The gateway still applies
    the per-platform slash-access policy when the command is actually sent.
    """
    try:
        from hermes_cli.commands import COMMAND_REGISTRY, category_label
    except Exception:  # core without the registry (very old / standalone): empty panel
        return []
    out: List[Dict[str, Any]] = []
    for cmd in COMMAND_REGISTRY:
        if getattr(cmd, "cli_only", False) and not getattr(cmd, "gateway_config_gate", None):
            continue
        hint = (getattr(cmd, "args_hint", "") or "").strip()
        try:
            desc = cmd.describe()
        except Exception:
            desc = getattr(cmd, "description", "") or ""
        try:
            label = category_label(getattr(cmd, "category", "") or "")
        except Exception:
            label = getattr(cmd, "category", "") or ""
        out.append({
            "name": cmd.name,
            "slash": f"/{cmd.name}",
            "args": hint,
            "description": desc,
            "category": getattr(cmd, "category", "") or "",
            "category_label": label,
            "aliases": list(getattr(cmd, "aliases", ()) or ()),
            "subcommands": list(getattr(cmd, "subcommands", ()) or ()),
            # ``<arg>`` is mandatory, ``[arg]`` optional (same rule as the core's _requires_argument).
            "needs_args": hint.startswith("<"),
        })
    order = {name: i for i, name in enumerate(_CATEGORY_ORDER)}
    out.sort(key=lambda c: order.get(c["category"], len(order)))
    return out


def _git(*args: str, timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(_PLUGIN_DIR), *args],
                          capture_output=True, text=True, timeout=timeout)


def _plugin_version() -> str:
    try:
        for line in (_PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8").splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def _update_status() -> Dict[str, Any]:
    """Ask git whether the plugin is behind its upstream branch (never modifies the tree)."""
    out: Dict[str, Any] = {"version": _plugin_version(), "git": False}
    if not (_PLUGIN_DIR / ".git").exists():
        return {**out, "error": "not a git checkout — update it the way it was installed"}
    try:
        head = _git("rev-parse", "--short", "HEAD").stdout.strip()
        branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        upstream = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").stdout.strip()
        remote = _git("config", "--get", f"branch.{branch}.remote").stdout.strip() or "origin"
        dirty = bool(_git("status", "--porcelain").stdout.strip())
        fetch = _git("fetch", "--quiet", "--prune", remote, timeout=20)
        fetch_error = "" if fetch.returncode == 0 else (fetch.stderr or fetch.stdout or "").strip()
        behind = ahead = 0
        commits: List[Dict[str, str]] = []
        if not fetch_error and upstream:
            counts = _git("rev-list", "--left-right", "--count", f"HEAD...{upstream}").stdout.split()
            if len(counts) == 2:
                ahead, behind = int(counts[0]), int(counts[1])
            if behind:
                raw = _git("log", "--format=%h%x09%cs%x09%s", f"HEAD..{upstream}", "-n", "25").stdout
                for line in raw.splitlines():
                    parts = line.split("\t", 2)
                    if len(parts) == 3:
                        commits.append({"sha": parts[0], "date": parts[1], "subject": parts[2]})
        return {**out, "git": True, "head": head, "branch": branch, "remote": remote,
                "upstream": upstream, "dirty": dirty, "behind": behind, "ahead": ahead,
                "commits": commits, "fetch_error": fetch_error}
    except Exception as exc:
        return {**out, "git": True, "error": f"{type(exc).__name__}: {exc}"}


def _update_pull() -> Dict[str, Any]:
    """Fast-forward the checkout to its upstream; refuse on a dirty tree or divergence."""
    if not (_PLUGIN_DIR / ".git").exists():
        return {"ok": False, "error": "not a git checkout — update it the way it was installed"}
    before = _git("rev-parse", "--short", "HEAD").stdout.strip()
    version_before = _plugin_version()
    if _git("status", "--porcelain").stdout.strip():
        return {"ok": False, "error": "working tree has local changes — update refused",
                "head": before}
    pull = _git("pull", "--ff-only", timeout=30)
    if pull.returncode != 0:
        return {"ok": False, "error": (pull.stderr or pull.stdout or "git pull failed").strip(),
                "head": before}
    after = _git("rev-parse", "--short", "HEAD").stdout.strip()
    changed: List[str] = []
    if before and after and before != after:
        changed = [p for p in _git("diff", "--name-only", before, after).stdout.splitlines() if p.strip()]
    ui_only = bool(changed) and all(p.startswith("ui/") for p in changed)
    return {"ok": True, "before": before, "after": after, "changed": changed,
            "version_before": version_before, "version_after": _plugin_version(),
            "ui_only": ui_only, "restart_required": bool(changed) and not ui_only}


class WebApp:
    def __init__(self, handler: Any, ui_dir: Path, *, cookie_secure: bool = False) -> None:
        self.handler = handler
        self.ui_dir = Path(ui_dir)
        self.cookie_secure = cookie_secure
        self._index: Optional[str] = None
        self._index_mtime = 0.0

    # ── helpers ──────────────────────────────────────────────────────────
    def _user(self, request: web.Request) -> Optional[str]:
        token = request.cookies.get(COOKIE_NAME)
        if not token:
            return None
        return self.handler.auth.verify_token(token)

    @staticmethod
    def _client_key(request: web.Request) -> str:
        return request.remote or "unknown"

    def _set_cookie(self, response: web.StreamResponse, token: str) -> None:
        response.set_cookie(COOKIE_NAME, token, max_age=COOKIE_MAX_AGE, httponly=True,
                            samesite="Lax", secure=self.cookie_secure, path="/")

    def _clear_cookie(self, response: web.StreamResponse) -> None:
        response.set_cookie(COOKIE_NAME, "", max_age=0, httponly=True, samesite="Lax",
                            secure=self.cookie_secure, path="/")

    async def _body(self, request: web.Request) -> Dict[str, Any]:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def max_upload_bytes(self) -> int:
        try:
            limit = int(getattr(self.handler, "max_upload_bytes", DEFAULT_MAX_UPLOAD_BYTES))
        except (TypeError, ValueError):
            limit = DEFAULT_MAX_UPLOAD_BYTES
        return limit if limit > 0 else DEFAULT_MAX_UPLOAD_BYTES

    @staticmethod
    async def _read_capped(request: web.Request, limit: int) -> bytes:
        """Stream the raw body in bounded chunks, refusing anything over ``limit``.

        Streaming (rather than ``await request.read()``) is what lets this route take a
        multi-megabyte upload while every JSON route stays under the app-wide
        ``client_max_size``: aiohttp only applies that cap to ``read()``/``multipart()``,
        so the ceiling here is ours to set and memory stays bounded by ``limit``.
        """
        buf = bytearray()
        async for chunk in request.content.iter_chunked(UPLOAD_CHUNK_BYTES):
            buf.extend(chunk)
            if len(buf) > limit:
                raise _PayloadTooLarge
        return bytes(buf)

    @staticmethod
    def _sniff_mime(data: bytes, declared: str, name: str) -> str:
        """Trust the client's MIME only as far as the bytes do; else fall back to the name."""
        declared = (declared or "").split(";")[0].strip().lower()
        if declared and declared != "application/octet-stream":
            return declared
        for magic, mime in _MEDIA_SNIFF:
            if data.startswith(magic):
                return mime
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        guessed = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        return {
            "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
            "webp": "image/webp", "pdf": "application/pdf", "txt": "text/plain",
            "md": "text/markdown", "json": "application/json", "csv": "text/csv",
            "zip": "application/zip", "mp4": "video/mp4", "mp3": "audio/mpeg",
            "ogg": "audio/ogg", "wav": "audio/wav",
        }.get(guessed, "application/octet-stream")

    def _index_html(self) -> str:
        path = self.ui_dir / "index.html"
        try:
            mtime = path.stat().st_mtime
            # Key the cache on the manifest too: a release bump changes plugin.yaml
            # without touching the HTML, and the header must not keep the old version.
            try:
                key = (mtime, (_PLUGIN_DIR / "plugin.yaml").stat().st_mtime)
            except OSError:
                key = (mtime, 0.0)
            if self._index is None or key != self._index_mtime:
                raw = path.read_text(encoding="utf-8")
                # The header always shows the running plugin version, linked to the repo;
                # substituted server-side so it is right even before any API call (and
                # when the update check fails).
                raw = (raw.replace("{{VERSION}}", _plugin_version())
                          .replace("{{REPO_URL}}", REPO_URL))
                self._index = raw
                self._index_mtime = key
            return self._index
        except OSError:
            logger.error("webchat: UI file missing at %s", path)
            return "<h1>webchat</h1><p>ui/index.html is missing on the server.</p>"

    # ── routes ───────────────────────────────────────────────────────────
    def build(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY_BYTES, middlewares=[_log_problem_requests])
        app.router.add_get("/", self.handle_index)
        # A POST to the page URL is never ours: Cloudflare's managed challenge
        # (`cf-mitigated: challenge`) can hand the page back as the response to a POST
        # to the page URL, and the next reload resubmits that POST — a GET-only route
        # answers 405 and the browser shows a bare "405: Method Not Allowed".
        app.router.add_post("/", self.handle_index_post)
        app.router.add_get("/favicon.ico", self.handle_favicon)
        for icon_name in ("icon-32.png", "icon-64.png", "icon-192.png", "icon-512.png",
                          "apple-touch-icon.png"):
            app.router.add_get(f"/{icon_name}", self.handle_icon)
        app.router.add_get("/api/health", self.handle_health)
        app.router.add_post("/api/login", self.handle_login)
        app.router.add_post("/api/logout", self.handle_logout)
        app.router.add_get("/api/me", self.handle_me)
        app.router.add_post("/api/password", self.handle_password)
        app.router.add_get("/api/chats", self.handle_chats)
        app.router.add_post("/api/chats", self.handle_new_chat)
        app.router.add_get("/api/chats/{chat_id}/messages", self.handle_messages)
        app.router.add_post("/api/chats/{chat_id}/delete", self.handle_delete_chat)
        app.router.add_post("/api/chats/{chat_id}/rename", self.handle_rename_chat)
        app.router.add_post("/api/chats/{chat_id}/pin", self.handle_pin_chat)
        app.router.add_post("/api/pins/reorder", self.handle_reorder_pins)
        app.router.add_post("/api/upload", self.handle_upload)
        app.router.add_get("/api/media/{media_id}", self.handle_media)
        app.router.add_get("/api/commands", self.handle_commands)
        app.router.add_get("/api/update", self.handle_update_status)
        app.router.add_post("/api/update", self.handle_update_pull)
        app.router.add_get("/api/hermes/update-check", self.handle_hermes_update_check)
        app.router.add_get("/api/ws", self.handle_ws)
        return app

    async def handle_index(self, request: web.Request) -> web.Response:
        return web.Response(text=self._index_html(), content_type="text/html", charset="utf-8")

    async def handle_index_post(self, request: web.Request) -> web.Response:
        """Answer a POST to the page URL with a redirect instead of a 405.

        The app only ever navigates to ``/`` with GET; a POST there comes from outside —
        in practice a Cloudflare managed challenge handing the page back as the response
        to a POST, which the browser then resubmits on reload. 303 normalises the
        document back to a GET so the SPA loads instead of showing "405: Method Not
        Allowed". The body is ignored: nothing here changes state.
        """
        logger.info("webchat: POST %s -> 303 (form/challenge resubmission; ua=%r cf_ray=%r)",
                    request.path_qs[:120], request.headers.get("User-Agent", "")[:80],
                    request.headers.get("CF-Ray", ""))
        raise web.HTTPSeeOther(location="/")

    async def handle_favicon(self, request: web.Request) -> web.Response:
        for name, ctype in (("favicon.ico", "image/x-icon"), ("favicon.png", "image/png")):
            path = self.ui_dir / name
            if path.is_file():
                return web.Response(
                    body=path.read_bytes(),
                    content_type=ctype,
                    headers={"Cache-Control": "public, max-age=604800"},
                )
        return web.Response(status=204)

    async def handle_icon(self, request: web.Request) -> web.Response:
        """Serve the pre-rendered icon PNGs from ui/ (whitelist only)."""
        name = request.path.rsplit("/", 1)[-1]
        if name not in {"icon-32.png", "icon-64.png", "icon-192.png", "icon-512.png",
                        "apple-touch-icon.png"}:
            raise web.HTTPNotFound()
        path = self.ui_dir / name
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.Response(
            body=path.read_bytes(),
            content_type="image/png",
            headers={"Cache-Control": "public, max-age=604800"},
        )

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "platform": "webchat", "ts": int(time.time())})

    async def handle_login(self, request: web.Request) -> web.Response:
        key = self._client_key(request)
        wait = self.handler.auth.is_locked_out(key)
        if wait:
            return web.json_response({"error": f"too many attempts — retry in {wait}s"}, status=429)
        data = await self._body(request)
        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")
        if not self.handler.auth.check_password(username, password):
            self.handler.auth.note_failure(key)
            logger.warning("webchat: failed login for %r from %s", username or "-", key)
            return web.json_response({"error": "invalid credentials"}, status=401)
        self.handler.auth.clear_failures(key)
        token = self.handler.auth.make_token()
        response = web.json_response({"ok": True, "username": self.handler.auth.username})
        self._set_cookie(response, token)
        logger.info("webchat: login succeeded for %r from %s", self.handler.auth.username, key)
        return response

    async def handle_logout(self, request: web.Request) -> web.Response:
        response = web.json_response({"ok": True})
        self._clear_cookie(response)
        return response

    async def handle_me(self, request: web.Request) -> web.Response:
        user = self._user(request)
        if not user:
            return web.json_response({"authenticated": False}, status=401)
        return web.json_response({"authenticated": True, "username": user})

    async def handle_password(self, request: web.Request) -> web.Response:
        user = self._user(request)
        if not user:
            return web.json_response({"error": "unauthorized"}, status=401)
        data = await self._body(request)
        current = str(data.get("current") or "")
        new = str(data.get("new") or "")
        if len(new) < 8:
            return web.json_response({"error": "new password must be at least 8 characters"}, status=400)
        key = self._client_key(request)
        if not self.handler.auth.check_password(user, current):
            self.handler.auth.note_failure(key)
            return web.json_response({"error": "current password is wrong"}, status=403)
        try:
            self.handler.auth.set_password(new)  # rotates the signing secret
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        self.handler.auth.clear_failures(key)
        response = web.json_response({"ok": True, "message": "password changed; other sessions were signed out"})
        self._set_cookie(response, self.handler.auth.make_token())  # keep this browser signed in
        logger.info("webchat: password rotated for %r", user)
        return response

    async def handle_chats(self, request: web.Request) -> web.Response:
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"chats": self.handler.chats.list()})

    async def handle_new_chat(self, request: web.Request) -> web.Response:
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"chat": self.handler.chats.create()})

    async def handle_messages(self, request: web.Request) -> web.Response:
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        chat_id = request.match_info.get("chat_id", "")
        return web.json_response({"chat": self.handler.chats.ensure(chat_id),
                                  "messages": self.handler.transcripts.read(chat_id)})

    async def handle_delete_chat(self, request: web.Request) -> web.Response:
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        chat_id = request.match_info.get("chat_id", "")
        return web.json_response({"ok": self.handler.chats.delete(chat_id)})

    async def handle_rename_chat(self, request: web.Request) -> web.Response:
        """Set an operator-supplied chat title.

        ``set_title`` (not ``rename``) is used on purpose: the sidebar is sorted
        by last activity, and a manual rename must not reshuffle the list.
        """
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        chat_id = request.match_info.get("chat_id", "")
        data = await self._body(request)
        title = " ".join(str(data.get("title") or "").split())
        if not title:
            return web.json_response({"error": "title is required"}, status=400)
        if len(title) > MAX_TITLE:
            return web.json_response(
                {"error": f"title is too long (max {MAX_TITLE} characters)"}, status=400)
        chat = self.handler.chats.set_title(chat_id, title)
        if not chat:
            return web.json_response({"error": "chat not found"}, status=404)
        logger.info("webchat: chat %s renamed to %r", chat_id, chat["title"])
        return web.json_response({"ok": True, "chat": chat})

    async def handle_pin_chat(self, request: web.Request) -> web.Response:
        """Pin a chat to the top of the sidebar (or unpin it)."""
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        chat_id = request.match_info.get("chat_id", "")
        data = await self._body(request)
        if "pinned" not in data:
            return web.json_response({"error": "pinned (true/false) is required"}, status=400)
        chat = self.handler.chats.set_pinned(chat_id, bool(data.get("pinned")))
        if not chat:
            return web.json_response({"error": "chat not found"}, status=404)
        logger.info("webchat: chat %s pinned=%s", chat_id, bool(chat.get("pinned")))
        return web.json_response({"ok": True, "chat": chat})

    async def handle_reorder_pins(self, request: web.Request) -> web.Response:
        """Set the display order of the pinned chats (all pinned ids, no more, no less)."""
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        data = await self._body(request)
        order = data.get("order")
        if not isinstance(order, list) or not all(isinstance(x, str) for x in order):
            return web.json_response({"error": "order (list of pinned chat ids) is required"}, status=400)
        chats = self.handler.chats.set_pin_order(order)
        if chats is None:
            return web.json_response(
                {"error": "order must list every pinned chat exactly once"}, status=400)
        logger.info("webchat: pinned order updated (%d chats)", len(order))
        return web.json_response({"ok": True, "chats": chats})

    async def handle_upload(self, request: web.Request) -> web.Response:
        """Take one attachment body, cache it, and dispatch it into the agent turn.

        The client sends the raw file as the body (no multipart): metadata rides in
        headers, which keeps the server side a straight byte-stream copy with no
        parser to get wrong.
        """
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        limit = self.max_upload_bytes
        declared = request.content_length
        if declared and declared > limit:
            return web.json_response(
                {"error": f"file is too large ({declared} bytes > {limit} bytes)"}, status=413)
        try:
            data = await self._read_capped(request, limit)
        except _PayloadTooLarge:
            return web.json_response(
                {"error": f"file is too large (> {limit // (1024 * 1024)} MiB)"}, status=413)
        if not data:
            return web.json_response({"error": "empty upload"}, status=400)

        name = unquote(request.headers.get("X-File-Name") or "").strip() or "file"
        caption = unquote(request.headers.get("X-Caption") or "")
        chat_id = (request.headers.get("X-Chat-Id") or request.query.get("chat_id") or "").strip()
        mime = self._sniff_mime(data, request.headers.get("Content-Type") or "", name)
        try:
            record = await self.handler.accept_upload(chat_id, name, mime, data, caption)
        except Exception as exc:  # never drop an upload silently
            logger.warning("webchat: upload failed for %r: %s", name, exc, exc_info=True)
            return web.json_response({"error": f"{type(exc).__name__}: {exc}"}, status=500)
        logger.info("webchat: uploaded %r (%s, %d bytes) into chat %s",
                    record.get("name"), record.get("mime"), record.get("size"), chat_id or "-")
        return web.json_response({"ok": True, "media": record})

    async def handle_commands(self, request: web.Request) -> web.Response:
        """Gateway-runnable Hermes slash commands for the UI's command panel."""
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"commands": _gateway_commands()})

    async def handle_update_status(self, request: web.Request) -> web.Response:
        """Is the plugin checkout behind its upstream branch? (fetches, never writes)"""
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        status = await asyncio.to_thread(_update_status)
        logger.info("webchat: update check head=%s behind=%s fetch_error=%r",
                    status.get("head"), status.get("behind"), status.get("fetch_error"))
        return web.json_response(status)

    async def handle_hermes_update_check(self, request: web.Request) -> web.Response:
        """Preflight for Hermes' own /update: webapp coverage + static compat probe."""
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        result = await asyncio.to_thread(_preflight.run_preflight, _PLUGIN_DIR, None)
        logger.info("webchat: hermes update preflight status=%s target=%s",
                    result.get("status"), result.get("target"))
        return web.json_response(result)

    async def handle_update_pull(self, request: web.Request) -> web.Response:
        """Fast-forward the plugin checkout to upstream; a dirty tree is refused."""
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        result = await asyncio.to_thread(_update_pull)
        logger.info("webchat: update pull ok=%s before=%s after=%s error=%r",
                    result.get("ok"), result.get("before") or result.get("head"),
                    result.get("after"), result.get("error"))
        return web.json_response(result, status=200 if result.get("ok") else 409)

    async def handle_media(self, request: web.Request) -> web.StreamResponse:
        """Serve an attachment recorded in a transcript (authenticated, id-validated)."""
        if not self._user(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        path = self.handler.media.path(request.match_info.get("media_id", ""))
        if path is None or not path.is_file():
            return web.json_response({"error": "not found"}, status=404)
        return web.FileResponse(
            path,
            headers={"Cache-Control": "private, max-age=604800",
                     "Content-Disposition": f'inline; filename="{path.name}"'},
        )

    async def handle_ws(self, request: web.Request) -> web.StreamResponse:
        user = self._user(request)
        if not user:
            return web.json_response({"error": "unauthorized"}, status=401)
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=MAX_WS_MSG_BYTES)
        await ws.prepare(request)
        self.handler.register_client(ws)
        try:
            await ws.send_json(self.handler.hello_payload())
            async for msg in ws:
                if msg.type is not WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                if str(data.get("type") or "") not in _WS_COMMANDS:
                    continue
                try:
                    await self.handler.handle_client_message(data, ws)
                except Exception as exc:  # one bad frame must not kill the socket
                    logger.warning("webchat: client message failed: %s", exc, exc_info=True)
                    with_suppress = getattr(ws, "send_json", None)
                    if with_suppress and not ws.closed:
                        try:
                            await ws.send_json({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
                        except Exception:
                            pass
        finally:
            self.handler.unregister_client(ws)
            if not ws.closed:
                await ws.close()
        return ws
