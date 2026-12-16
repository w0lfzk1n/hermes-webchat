"""webchat — a self-hosted browser frontend for Hermes.

A plugin platform adapter: the gateway treats this exactly like Telegram or
Discord, except the transport is an aiohttp server this adapter binds itself.
That means sessions, tool calls, exec approvals, clarify prompts, `/steer` and
`/stop` all behave like every other platform, with zero core changes.

Security posture (deliberate):
  * the HTTP login is the real gate — the adapter does not accept anonymous
    inbound traffic, and the bind address is operator-configured;
  * the transport may be plain HTTP (encrypted only where the network is:
    ZeroTier). Keep it off the public internet;
  * inbound events still pass gateway authorization, so set
    ``WEBCHAT_ALLOW_ALL_USERS=true`` (or WEBCHAT_ALLOWED_USERS) once.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import logging
import mimetypes
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType

from .auth import AuthStore
from .store import ChatStore, MediaStore, TranscriptStore
from .webapp import WebApp

logger = logging.getLogger("gateway.platforms.webchat")

PLATFORM_NAME = "webchat"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 9120
DEFAULT_MAX_UPLOAD_MB = 25   # inbound: what the browser may POST to /api/upload
DEFAULT_MAX_MEDIA_MB = 25    # outbound: what the agent may hand the browser

_MESSAGE_TYPE_BY_KIND = {
    "image": MessageType.PHOTO,
    "video": MessageType.VIDEO,
    "audio": MessageType.AUDIO,
    "document": MessageType.DOCUMENT,
}


def _core_module(*names: str) -> Any:
    """First importable module of ``names`` — the core moved several tools modules.

    Hermes v1.0.0 reorganized the approval stack: ``tools.approval`` → ``approval.gate``,
    ``tools.approval_gateway_wait`` → ``approval.gateway_wait``,
    ``tools.clarify_gateway`` → ``approval.clarify_gateway``. The old paths still work as
    generated shims, but a shim can vanish; ask for the new path first and keep the old
    one as the fallback so the plugin survives either layout.
    """
    for name in names:
        try:
            return importlib.import_module(name)
        except Exception:
            continue
    return None


def _approval_gate() -> Any:
    return _core_module("approval.gate", "tools.approval")


def _mb_to_bytes(value: Any, default_mb: int) -> int:
    """Coerce a config-safe megabyte setting into bytes (0/garbage -> the default)."""
    try:
        mb = int(value)
    except (TypeError, ValueError):
        mb = default_mb
    return (mb if mb > 0 else default_mb) * 1024 * 1024


def _inbound_media_ceiling() -> int:
    """The framework's own inbound-attachment cap, so the web UI never accepts a file
    the gateway would then refuse to cache."""
    fallback = DEFAULT_MAX_UPLOAD_MB * 1024 * 1024
    try:
        from gateway.platforms.base import get_inbound_media_max_bytes

        limit = int(get_inbound_media_max_bytes())
        return limit if limit > 0 else fallback
    except Exception:
        return fallback

PLATFORM_HINT = (
    "You are talking to the operator through a self-hosted web chat UI. It renders "
    "GitHub-flavoured markdown (headings, lists, tables, fenced code), shows your tool "
    "calls as collapsible cards, and renders exec approvals and clarify questions as "
    "buttons. Long answers are fine — do not truncate to fit a message cap."
)


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home  # type: ignore

        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def check_requirements() -> bool:
    """PASSIVE probe: aiohttp importable? (never installs anything)"""
    return importlib.util.find_spec("aiohttp") is not None


def validate_config(config: Any) -> bool:
    return bool(getattr(config, "enabled", False))


def is_connected(config: Any) -> bool:
    """A plugin platform with no token: enabled in config.yaml == connected."""
    return bool(getattr(config, "enabled", False))


class WebChatAdapter(BasePlatformAdapter):
    def __init__(self, config: PlatformConfig) -> None:
        super().__init__(config, Platform(PLATFORM_NAME))
        extra: Dict[str, Any] = dict(getattr(config, "extra", None) or {})
        self.host = str(extra.get("host") or DEFAULT_HOST)
        self.port = int(extra.get("port") or DEFAULT_PORT)
        self.cookie_secure = bool(extra.get("cookie_secure", False))
        self._interim_ids: Set[str] = set()
        # Attachment ceilings, both directions; the inbound one is additionally bounded
        # by the framework's inbound-media limit, whichever is smaller.
        self.max_upload_bytes = min(_mb_to_bytes(extra.get("max_upload_mb"), DEFAULT_MAX_UPLOAD_MB),
                                    _inbound_media_ceiling())
        self.max_media_bytes = _mb_to_bytes(extra.get("max_media_mb"), DEFAULT_MAX_MEDIA_MB)

        data_dir = _hermes_home() / "webchat"
        self.auth = AuthStore(data_dir)
        self.chats = ChatStore(data_dir)
        self.transcripts = TranscriptStore(data_dir)
        self.media = MediaStore(data_dir)

        self._web: Optional[WebApp] = None
        self._app: Any = None
        self._runner: Any = None
        self._site: Any = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._outbox: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        self._broadcaster: Optional[asyncio.Task] = None
        self._clients: Set[Any] = set()
        self._active_chat: Optional[str] = None
        self._pending_approvals: Dict[str, Dict[str, Any]] = {}
        self._pending_clarifies: Dict[str, Dict[str, Any]] = {}
        self._approval_watch: Set[str] = set()
        self._typing_sent: Dict[str, bool] = {}
        self._progress_ids: Set[str] = set()
        self._stream_ids: Set[str] = set()

    # ── lifecycle ────────────────────────────────────────────────────────
    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if self._runner is not None:
            return True
        from aiohttp import web  # lazy: keeps import errors local and explicit

        self._loop = asyncio.get_running_loop()
        try:
            self._web = WebApp(self, Path(__file__).parent / "ui", cookie_secure=self.cookie_secure)
            self._app = self._web.build()
            self._runner = web.AppRunner(self._app, access_log=None)
            await self._runner.setup()
            self._site = web.TCPSite(self._runner, self.host, self.port)
            await self._site.start()
        except Exception as exc:
            logger.error("[webchat] could not bind %s:%s: %s", self.host, self.port, exc)
            await self._teardown()
            self._set_fatal_error("webchat_bind_failed", str(exc), retryable=True)
            return False

        self._broadcaster = asyncio.create_task(self._broadcast_loop(), name="webchat-broadcast")
        self._mark_connected(listener_base=f"http://{self.host}:{self.port}")
        logger.info("[webchat] listening on http://%s:%s (login user: %r)",
                    self.host, self.port, self.auth.username or "<unset>")
        if not self.auth.configured:
            logger.warning("[webchat] no credentials configured yet — run "
                           "`python ~/dev/hermes-webchat/reset-password.py` to set one")
        return True

    async def disconnect(self) -> None:
        await self._teardown()
        self._mark_disconnected()

    async def _teardown(self) -> None:
        for ws in list(self._clients):
            try:
                if not ws.closed:
                    await ws.close(code=1001, message=b"server shutting down")
            except Exception:
                pass
        self._clients.clear()
        if self._broadcaster is not None:
            self._broadcaster.cancel()
            self._broadcaster = None
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
        self._runner = self._site = self._app = self._web = None
        self._loop = None

    # ── client registry / framing ────────────────────────────────────────
    def register_client(self, ws: Any) -> None:
        self._clients.add(ws)

    def unregister_client(self, ws: Any) -> None:
        self._clients.discard(ws)

    def hello_payload(self) -> Dict[str, Any]:
        # Replay only what the gateway still has queued: a card whose wait already ended
        # (timeout, answered elsewhere, interrupt) must not come back on every reconnect.
        self._prune_stale_approvals()
        return {
            "type": "hello",
            "username": self.auth.username,
            "chats": self.chats.list(),
            "pending_approvals": list(self._pending_approvals.values()),
            "pending_clarifies": list(self._pending_clarifies.values()),
            "ts": int(time.time()),
        }

    def _watch_approval(self, session_key: str, request_id: str) -> None:
        """Clear the card when the gateway's wait ends by ANY path, not just a button.

        A timeout — or an approval answered from another surface, or an interrupt —
        never calls ``resolve_approval``. Without this hook the card stayed in
        ``_pending_approvals`` for the life of the process, so every reconnect replayed it
        into the chat: the same expired approval appeared again and again.
        """
        if request_id in self._approval_watch:
            return

        def _settled(reason: str = "") -> None:
            frame = self._pending_approvals.pop(request_id, None)
            self._approval_watch.discard(request_id)
            if frame is None:  # already answered through the UI (resolve_approval)
                return
            self._emit({"type": "resolved", "kind": "approval", "request_id": request_id,
                        "session_key": session_key, "chat_id": frame.get("chat_id", ""),
                        "expired": True, "reason": str(reason or ""), "ts": int(time.time())})

        try:
            from approval.gate import observe_gateway_settle  # type: ignore
        except Exception:
            try:
                from tools.approval import observe_gateway_settle  # type: ignore
            except Exception:
                return
        try:
            if observe_gateway_settle(session_key, request_id, _settled):
                self._approval_watch.add(request_id)
        except Exception:
            pass

    def _prune_stale_approvals(self) -> None:
        """Drop and retire cards the gateway no longer has queued.

        Cheap authoritative check before every hello: a settle hook can be missed (an
        approval registered before the hook existed, a gateway-side queue reset, a reload
        of this plugin while cards are up), and a stale card would otherwise be replayed
        forever.
        """
        if not self._pending_approvals:
            return
        try:
            from approval.gate import list_gateway_approvals  # type: ignore
        except Exception:
            try:
                from tools.approval import list_gateway_approvals  # type: ignore
            except Exception:
                return
        live: Dict[str, Optional[Set[str]]] = {}
        for rid, frame in list(self._pending_approvals.items()):
            sk = str(frame.get("session_key") or "")
            if sk not in live:
                try:
                    live[sk] = {str(a.get("request_id") or "") for a in list_gateway_approvals(sk)}
                except Exception:
                    live[sk] = None  # unknown: keep the card rather than guess
            queued = live[sk]
            if queued is None:
                self._watch_approval(sk, rid)  # at least make sure it can still settle
                continue
            if rid in queued:
                self._watch_approval(sk, rid)
                continue
            self._pending_approvals.pop(rid, None)
            self._approval_watch.discard(rid)
            self._emit({"type": "resolved", "kind": "approval", "request_id": rid,
                        "session_key": sk, "chat_id": frame.get("chat_id", ""),
                        "expired": True, "reason": "no longer queued", "ts": int(time.time())})

    def _emit(self, frame: Dict[str, Any]) -> None:
        """Queue a frame from any thread (tool events arrive off-loop)."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._outbox.put_nowait(frame)
            return
        try:
            loop.call_soon_threadsafe(self._outbox.put_nowait, frame)
        except RuntimeError:
            pass

    async def _broadcast_loop(self) -> None:
        while True:
            frame = await self._outbox.get()
            batch = [frame]
            while len(batch) < 50:  # coalesce bursty tool events
                try:
                    batch.append(self._outbox.get_nowait())
                except asyncio.QueueEmpty:
                    break
            await self._fanout(batch)

    async def _fanout(self, frames: List[Dict[str, Any]]) -> None:
        dead = []
        for ws in list(self._clients):
            if getattr(ws, "closed", True):
                dead.append(ws)
                continue
            for frame in frames:
                try:
                    await ws.send_json(frame)
                except Exception:
                    dead.append(ws)
                    break
        for ws in dead:
            self._clients.discard(ws)

    def _note_assistant(self, chat_id: str, text: str, message_id: Optional[str] = None) -> None:
        if chat_id:
            self.transcripts.append(chat_id, "assistant", text, message_id=message_id)
            self.chats.touch(chat_id)

    # ── outbound (gateway -> browser) ────────────────────────────────────
    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        text = content if isinstance(content, str) else str(content)
        md = metadata if isinstance(metadata, dict) else {}
        self._active_chat = chat_id or self._active_chat
        self._typing_sent.pop(chat_id, None)
        message_id = uuid.uuid4().hex[:12]
        # Interim sends — the stream consumer's completed commentary and the gateway's
        # mid-turn notices — carry ``_interim_send``. They are not the answer, so they
        # must not land in the assistant role (Hermes v1.0.0 routes commentary through
        # send() after ``gateway.stream_events`` was removed).
        if md.get("_interim_send"):
            row = self.transcripts.append(chat_id, "commentary", text, message_id=message_id)
            self._interim_ids.add(message_id)
            if chat_id:
                self.chats.touch(chat_id)
            self._emit({"type": "commentary", "chat_id": chat_id, "text": text,
                        "message_id": message_id, "ts": row.get("ts") or int(time.time())})
            return SendResult(success=True, message_id=message_id)
        self._note_assistant(chat_id, text, message_id)
        # ``expect_edits`` marks a streaming preview: later edits of this id are the
        # same answer, not progress chrome — see edit_message.
        if md.get("expect_edits"):
            self._stream_ids.add(message_id)
        self._emit({"type": "message", "chat_id": chat_id, "text": text,
                    "message_id": message_id, "ts": int(time.time())})
        return SendResult(success=True, message_id=message_id)

    # ── live tool status (the deterministic tool signal on this platform) ──
    supports_status_text = True  # class gate read by run_turn.py:_live_status_adapter

    def set_status_text(self, chat_id: str, text: Optional[str]) -> None:
        """Called by the gateway on every ``tool.started`` (phrase) and
        ``tool.completed`` (None), from the agent worker thread.

        This is the reliable tool-call signal for webchat: the text tool-progress
        lane is switched off for this platform (``display.platforms.webchat.tool_progress``),
        so tool activity arrives here exactly once per tool instead of as
        assistant-looking chat bubbles. Non-None phrases are also appended to the
        transcript as ``tool`` rows so the UI keeps a tool trace across reloads.
        """
        phrase = (text or "").strip()
        if not chat_id:
            return
        self._active_chat = chat_id or self._active_chat
        if phrase:
            try:
                self.transcripts.append(chat_id, "tool", phrase)
            except Exception:
                logger.debug("[webchat] tool trace append failed", exc_info=True)
        self._emit({"type": "status", "chat_id": chat_id, "text": phrase,
                    "ts": int(time.time())})

    async def edit_message(self, chat_id: str, message_id: str, content: str, *,
                           finalize: bool = False) -> SendResult:
        """Edit a previously sent message.

        Two different things arrive here, and mixing them up corrupts history:

        * **The streaming answer** — since Hermes v1.0.0 streamed text is ``send()``
          with ``metadata={"expect_edits": True}`` followed by repeated edits of that
          id (``gateway.stream_events`` / ``render_message_event`` no longer exist).
          That row IS the answer: rewrite its text in place and send the browser an
          ``edit`` with ``kind:"answer"``.
        * **Tool-progress chrome** — a bubble the gateway keeps editing; never part of
          the conversation, so its transcript row is dropped and the browser gets
          ``kind:"progress"`` (styled as a chip). ``display.platforms.webchat.tool_progress``
          is off, so in practice this lane stays quiet; ``set_status_text`` carries the
          tool signal instead.
        """
        text = content if isinstance(content, str) else str(content)
        if message_id in self._interim_ids:
            # A status line the gateway keeps editing — the "⏳ Working — N min" heartbeat
            # goes out as an interim send and is then edited. Ephemeral: drop its row and
            # let the browser rewrite the same commentary line in place.
            self._interim_ids.discard(message_id)
            self.transcripts.drop(chat_id, message_id)
            self._emit({"type": "edit", "kind": "commentary", "chat_id": chat_id,
                        "message_id": message_id, "text": text,
                        "finalize": bool(finalize), "ts": int(time.time())})
            return SendResult(success=True, message_id=message_id)
        if message_id in self._stream_ids:
            self.transcripts.replace_text(chat_id, message_id, text)
            if finalize:
                self._stream_ids.discard(message_id)
            self._emit({"type": "edit", "kind": "answer", "chat_id": chat_id,
                        "message_id": message_id, "text": text,
                        "finalize": bool(finalize), "ts": int(time.time())})
            return SendResult(success=True, message_id=message_id)
        if message_id not in self._progress_ids:
            self._progress_ids.add(message_id)
            self.transcripts.drop(chat_id, message_id)
        self._emit({"type": "edit", "kind": "progress", "chat_id": chat_id,
                    "message_id": message_id, "text": text,
                    "finalize": bool(finalize), "ts": int(time.time())})
        return SendResult(success=True, message_id=message_id)

    async def send_typing(self, chat_id: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        self._active_chat = chat_id or self._active_chat
        if self._typing_sent.get(chat_id):
            return
        self._typing_sent[chat_id] = True
        self._emit({"type": "typing", "chat_id": chat_id, "on": True})

    async def stop_typing(self, chat_id: str) -> None:
        self._typing_sent.pop(chat_id, None)
        self._emit({"type": "typing", "chat_id": chat_id, "on": False})

    async def send_image_file(self, chat_id: str, image_path: Optional[str] = None,
                              caption: Optional[str] = None, **kwargs: Any) -> SendResult:
        # BasePlatformAdapter.send_multiple_images (the MEDIA: path in the gateway) calls
        # this as send_image_file(chat_id=..., image_path=...). Keep file_path=/positional
        # working for direct callers.
        path = image_path or kwargs.get("file_path")
        if not path:
            return SendResult(success=False, error="no image path")
        return await self._send_local_media(chat_id, str(path), caption)

    async def send_document(self, chat_id: str, file_path: str, caption: Optional[str] = None,
                            **kwargs: Any) -> SendResult:
        return await self._send_local_media(chat_id, file_path, caption)

    async def _send_local_media(self, chat_id: str, file_path: str, caption: Optional[str]) -> SendResult:
        """Send a local file to the browser.

        The bytes go into ``MediaStore`` and are referenced by id, NOT inlined into the
        event: a socket frame carrying base64 would have to be re-sent to every open
        tab and could not be replayed from the transcript later, so the browser instead
        fetches ``/api/media/{id}`` — the same path a reloaded chat uses.
        """
        try:
            path = Path(file_path)
            raw = path.read_bytes()
        except OSError as exc:
            return SendResult(success=False, error=str(exc))
        if len(raw) > self.max_media_bytes:
            return SendResult(success=False,
                              error=f"file too large for the web UI ({len(raw)} bytes > "
                                    f"{self.max_media_bytes} bytes)")
        mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        record = self.media.put(raw, name=path.name, mime=mime)
        self.transcripts.append(chat_id, "media", caption or "", media_id=record["id"],
                                name=record["name"], mime=record["mime"], size=record["size"],
                                direction="out")
        if chat_id:
            self.chats.touch(chat_id)
        self._emit({"type": "media", "chat_id": chat_id, "media": record,
                    "caption": caption or "", "ts": int(time.time())})
        return SendResult(success=True, message_id=uuid.uuid4().hex[:12])

    # ── inbound attachments (browser -> gateway) ─────────────────────────
    async def accept_upload(self, chat_id: str, name: str, mime: str, data: bytes,
                            caption: str = "") -> Dict[str, Any]:
        """Store an uploaded attachment, echo it to every browser, and dispatch it.

        Two stores, two consumers: ``self.media`` is what the browser renders back by id
        (so the attachment survives a reload), while the gateway's media cache yields the
        host *path* the agent reads — that path is what rides on
        ``MessageEvent.media_urls``, exactly as the Telegram/Discord adapters do it.
        """
        caption = (caption or "").strip()
        if not chat_id:
            chat_id = self.chats.create()["id"]
        chat = self.chats.ensure(chat_id)
        self._active_chat = chat_id

        record = self.media.put(data, name=name, mime=mime)
        self.transcripts.append(chat_id, "media", caption, media_id=record["id"],
                                name=record["name"], mime=record["mime"],
                                size=record["size"], direction="in")
        self.chats.maybe_title_from(chat_id, caption or record["name"])
        self.chats.touch(chat_id)
        self._emit({"type": "user_media", "chat_id": chat_id, "media": record,
                    "caption": caption, "ts": int(time.time())})

        cached = None
        try:
            from gateway.platforms.base import cache_media_bytes_async

            cached = await cache_media_bytes_async(data, filename=record["name"],
                                                   mime_type=record["mime"])
        except Exception:
            logger.warning("[webchat] could not cache attachment for the agent", exc_info=True)

        if cached is None:
            # Never dispatch a silent empty turn: the agent gets told either way.
            message_type = MessageType.TEXT
            media_urls: List[str] = []
            media_types: List[str] = []
            media_filenames: List[str] = []
            inlined: List[Optional[bool]] = []
            note = (f"[Attachment '{record['name']}' ({record['mime']}, {record['size']} bytes) "
                    f"could not be cached as a local file; it is only visible in the web UI.]")
        else:
            message_type = _MESSAGE_TYPE_BY_KIND.get(cached.kind, MessageType.DOCUMENT)
            media_urls = [cached.path]
            media_types = [cached.media_type]
            # The display name travels beside the random cache path, so the agent (and every
            # log it writes) sees "screenshot.png", not "9f2c…e1.png".
            media_filenames = [cached.display_name or record.get("name") or ""]
            inlined = [False]  # images arrive as native parts / via a tool, never as inlined text
            note = cached.context_note()
        text = f"{caption}\n\n{note}" if caption else note

        message_id = uuid.uuid4().hex[:12]
        user = self.auth.username or "operator"
        source = self.build_source(chat_id=chat_id, chat_name=str(chat.get("title") or chat_id),
                                   chat_type="dm", user_id=user, user_name=user,
                                   message_id=message_id)
        event = MessageEvent(
            text=text, message_type=message_type, source=source, message_id=message_id,
            user_id=user, user_name=user,
            raw_message={"webchat": True, "attachment": record["name"]},
            timestamp=datetime.now(tz=timezone.utc),
            media_urls=media_urls, media_types=media_types, media_text_inlined=inlined,
            media_filenames=media_filenames,
        )
        logger.info("[webchat] attachment %r (%s) -> %s", record["name"], record["mime"],
                    cached.path if cached else "not cached (UI only)")
        await self.handle_message(event)
        return record

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        chat = self.chats.get(chat_id) or {}
        return {"name": chat.get("title") or chat_id, "type": "dm", "chat_id": chat_id}

    # ── streaming / commentary (Hermes v1.0.0 routing) ───────────────────
    # ``gateway.stream_events`` and the ``render_message_event`` / ``format_tool_event``
    # hooks were removed in v1.0.0: commentary arrives as send(metadata={"_interim_send":
    # True}) and streamed text as send(expect_edits=True) + edit_message() on the same
    # id. Both are handled in send()/edit_message(); the old overrides were dead code
    # that imported a module which no longer exists.

    # ── approvals / clarify / slash confirm ──────────────────────────────
    @classmethod
    def supports_exec_approval_buttons(cls) -> bool:
        """Approve/deny render as native buttons.

        The runner probes this on the CLASS (`_renders_exec_approval_buttons`),
        so it must be a classmethod — an instance method makes the probe raise
        TypeError and the gateway then refuses to deliver the approval card.
        """
        return True

    async def _send_exec_approval_prompt(self, prompt: Any) -> SendResult:
        # The gateway hands us the id of the approval this card answers
        # (``ExecApprovalPrompt.request_id``); a press must resolve THAT request and no
        # other. A locally invented id keeps older gateways working, but then the card
        # can only fall back to FIFO — see resolve_approval.
        request_id = str(getattr(prompt, "request_id", None) or uuid.uuid4().hex[:12])
        frame = {
            "type": "approval", "request_id": request_id, "chat_id": prompt.chat_id,
            "session_key": prompt.session_key, "command": prompt.command,
            "description": prompt.description, "text": prompt.text,
            "smart_denied": bool(getattr(prompt, "smart_denied", False)),
            "actions": [{"label": label, "choice": choice, "style": style}
                        for label, choice, style in prompt.actions],
            "ts": int(time.time()),
        }
        # Keyed by request id, not session: two approvals can queue in one session and
        # the second must not silently replace the first card.
        self._pending_approvals[request_id] = frame
        # The transcript keeps the command for the log, but as a plain notice: an
        # "approval" row is re-rendered as a clickable card on every page load, so
        # persisting it that way made closed approvals reappear (with dead buttons) each
        # time the chat was opened.
        self.transcripts.append(prompt.chat_id, "notice",
                                prompt.text + "\n\n_(approval request — logged)_")
        self._watch_approval(prompt.session_key, request_id)
        self._emit(frame)
        return SendResult(success=True, message_id=f"appr-{request_id}")

    async def send_clarify(self, chat_id: str, question: str, choices: Optional[list],
                           clarify_id: str, session_key: str,
                           metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        multi = False
        try:
            from tools import clarify_gateway as _cg

            with _cg._lock:
                multi = bool(getattr(_cg._entries.get(clarify_id), "multi_select", False))
        except Exception:
            multi = False
        frame = {"type": "clarify", "chat_id": chat_id, "clarify_id": clarify_id,
                 "session_key": session_key, "question": question,
                 "choices": list(choices or []), "multi_select": multi,
                 "ts": int(time.time())}
        self._pending_clarifies[clarify_id] = frame
        self.transcripts.append(chat_id, "clarify", question)
        self._emit(frame)
        return SendResult(success=True, message_id=f"clr-{clarify_id}")

    async def retire_clarify_card(self, clarify_id: str, notice: Optional[str] = None) -> None:
        frame = self._pending_clarifies.pop(clarify_id, None)
        if frame is not None:
            self._emit({"type": "clarify_retired", "clarify_id": clarify_id,
                        "chat_id": frame.get("chat_id", ""), "notice": notice or ""})

    async def send_slash_confirm(self, chat_id: str, title: str, message: str, session_key: str,
                                 confirm_id: str, metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        self._emit({"type": "slash_confirm", "chat_id": chat_id, "session_key": session_key,
                    "confirm_id": confirm_id, "title": title, "message": message,
                    "ts": int(time.time())})
        return SendResult(success=True, message_id=f"sc-{confirm_id}")

    # ── inbound (browser -> gateway) ─────────────────────────────────────
    async def handle_client_message(self, data: Dict[str, Any], ws: Any) -> None:
        kind = str(data.get("type") or "")
        if kind == "ping":
            await ws.send_json({"type": "pong", "ts": int(time.time())})
            return
        if kind == "typing":
            return
        if kind == "send":
            await self.submit(str(data.get("chat_id") or ""), str(data.get("text") or ""))
            return
        if kind == "stop":
            await self.submit(str(data.get("chat_id") or ""), "/stop")
            return
        if kind == "steer":
            text = str(data.get("text") or "").strip()
            if text:
                await self.submit(str(data.get("chat_id") or ""), f"/steer {text}")
            return
        if kind == "approve":
            # The card's own request id: the gateway resolves only that request
            # (``resolve_gateway_approval_card``), never the next one in FIFO order.
            self.resolve_approval(str(data.get("session_key") or ""), str(data.get("choice") or ""),
                                  str(data.get("request_id") or ""))
            return
        if kind == "clarify":
            self.resolve_clarify(str(data.get("clarify_id") or ""), str(data.get("response") or ""))
            return
        if kind == "slash_confirm":
            await self.resolve_slash_confirm(str(data.get("session_key") or ""),
                                             str(data.get("confirm_id") or ""),
                                             str(data.get("choice") or ""))
            return

    async def submit(self, chat_id: str, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        if not chat_id:
            chat_id = self.chats.create()["id"]
        chat = self.chats.ensure(chat_id)
        self.chats.maybe_title_from(chat_id, text)
        self.chats.touch(chat_id)
        self._active_chat = chat_id
        self.transcripts.append(chat_id, "user", text)
        self._emit({"type": "user", "chat_id": chat_id, "text": text, "ts": int(time.time())})

        message_id = uuid.uuid4().hex[:12]
        source = self.build_source(
            chat_id=chat_id, chat_name=str(chat.get("title") or chat_id), chat_type="dm",
            user_id=self.auth.username or "operator", user_name=self.auth.username or "operator",
            message_id=message_id,
        )
        event = MessageEvent(
            text=text, message_type=MessageType.TEXT, source=source, message_id=message_id,
            user_id=self.auth.username or "operator", user_name=self.auth.username or "operator",
            raw_message={"webchat": True}, timestamp=datetime.now(tz=timezone.utc),
        )
        await self.handle_message(event)

    def resolve_approval(self, session_key: str, choice: str, request_id: str = "") -> int:
        """Answer the approval one card showed.

        ``resolve_gateway_approval_card`` is the gateway's contract for button surfaces:
        only the card's own request id can resolve, so a stale or replayed card does
        nothing. Since Hermes v1.0.0 a press **without** an id resolves nothing at all
        (no FIFO fallback exists any more) — the old client-side "drop the oldest card"
        shim is gone, because it could approve the next queued command.
        """
        gate = _approval_gate()
        rid = str(request_id or "")
        if gate is None or not rid:
            return 0
        count = gate.resolve_gateway_approval_card(session_key, choice, rid)
        if count:
            self._pending_approvals.pop(rid, None)
            self._approval_watch.discard(rid)
            self._emit({"type": "resolved", "kind": "approval", "session_key": session_key,
                        "request_id": rid, "choice": choice, "expired": False,
                        "ts": int(time.time())})
        return count

    def resolve_clarify(self, clarify_id: str, response: str) -> bool:
        mod = _core_module("approval.clarify_gateway", "tools.clarify_gateway")
        if mod is None:
            return False
        ok = mod.resolve_gateway_clarify(clarify_id, response)
        if ok:
            self._pending_clarifies.pop(clarify_id, None)
            self._emit({"type": "resolved", "kind": "clarify", "clarify_id": clarify_id,
                        "ts": int(time.time())})
        return ok

    async def resolve_slash_confirm(self, session_key: str, confirm_id: str, choice: str) -> Optional[str]:
        from tools import slash_confirm as slash_confirm_mod

        result = await slash_confirm_mod.resolve(session_key, confirm_id, choice)
        self._emit({"type": "resolved", "kind": "slash_confirm", "confirm_id": confirm_id,
                    "choice": choice, "ts": int(time.time())})
        return result


async def standalone_send(pconfig: Any, chat_id: str, message: str, *, thread_id: Any = None,
                          media_files: Any = None, force_document: bool = False) -> Dict[str, Any]:
    """Out-of-process delivery: ``hermes send -t webchat:<chat>`` and cron in another process.

    Registered as the platform's ``standalone_sender_fn``. The UI's stores are plain
    files, so this needs neither the listening port nor a co-resident gateway: the row
    lands in the transcript (exactly what a reloaded page renders) and the chat's
    ``updated`` moves so the sidebar reorders. An open tab gets no live frame — another
    process cannot reach its socket — so the message shows up on the tab's next load;
    in-gateway cron delivery still pushes it live through ``send()``.
    """
    chat = str(chat_id or "").strip()
    text = str(message or "")
    if not chat:
        return {"error": "no chat_id for webchat delivery"}
    message_id = uuid.uuid4().hex[:12]
    try:
        data_dir = _hermes_home() / "webchat"
        chats, transcripts, media = ChatStore(data_dir), TranscriptStore(data_dir), MediaStore(data_dir)
        chats.ensure(chat)
        if text or not media_files:
            # a media-only send must not leave an empty assistant bubble
            transcripts.append(chat, "assistant", text, message_id=message_id)
        for path in (media_files or []):
            try:
                p = Path(str(path))
                record = media.put(p.read_bytes(), name=p.name,
                                   mime=mimetypes.guess_type(p.name)[0] or "")
            except OSError as exc:
                logger.warning("[webchat] standalone media %s skipped: %s", path, exc)
                continue
            transcripts.append(chat, "media", "", media_id=record["id"], name=record["name"],
                               mime=record["mime"], size=record["size"], direction="out")
        chats.touch(chat)
    except Exception as exc:  # a failed delivery must be reported, never silently dropped
        logger.error("[webchat] standalone send failed for %s: %s", chat, exc)
        return {"error": f"webchat delivery failed: {exc}"}
    return {"success": True, "message_id": message_id, "chat_id": chat}


def register(ctx: Any) -> None:
    """Plugin entry point (called by the Hermes plugin system)."""
    ctx.register_platform(
        name=PLATFORM_NAME,
        label="Web Chat",
        adapter_factory=WebChatAdapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        allowed_users_env="WEBCHAT_ALLOWED_USERS",
        allow_all_env="WEBCHAT_ALLOW_ALL_USERS",
        max_message_length=0,
        platform_hint=PLATFORM_HINT,
        emoji="🖥️",
        standalone_sender_fn=standalone_send,   # hermes send / cron in a separate process
    )
    logger.debug("webchat: platform registered")
