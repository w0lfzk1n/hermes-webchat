"""Chat index + transcript persistence for webchat.

Kept deliberately separate from the Hermes session store: the web UI lists and
resumes only conversations it owns (`webchat` platform sessions), which is what
the operator asked for. The gateway still owns the agent-side session; this is
just the UI's index and rendered history.

``MediaStore`` is the second half of that split: the gateway's own media cache
holds whatever the *agent* reads (a local path on the ``MessageEvent``), while
this store holds whatever the *browser* renders — so a reloaded chat still shows
an image or a download link instead of an empty row.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("gateway.platforms.webchat.store")

_MAX_TITLE = 80
MAX_TITLE = _MAX_TITLE  # public handle for callers that must reject an over-long title
_MAX_JSONL_BYTES = 4 * 1024 * 1024  # rotate a transcript past ~4 MiB

# A media id is always 16 lowercase hex chars (see MediaStore.put) — matching it
# means a request can never walk out of the media dir.
_MEDIA_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_UNSAFE_NAME_CHARS = re.compile(r"[^\w.\- ]", re.UNICODE)


def _atomic_write(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


class ChatStore:
    """Index of web-UI conversations (id, title, timestamps)."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "chats.json"
        self._chats: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            chats = data.get("chats") if isinstance(data, dict) else None
            self._chats = [c for c in chats if isinstance(c, dict) and c.get("id")] if chats else []
        except FileNotFoundError:
            self._chats = []
        except Exception as exc:
            logger.error("webchat: chat index unreadable (%s); starting empty", exc)
            self._chats = []

    def _save(self) -> None:
        _atomic_write(self.path, {"chats": self._chats})

    def create(self, title: str = "New chat") -> Dict[str, Any]:
        chat = {
            "id": uuid.uuid4().hex[:16],
            "title": title,
            "created": int(time.time()),
            "updated": int(time.time()),
            "pinned": False,
        }
        self._chats.append(chat)
        self._save()
        return chat

    def get(self, chat_id: str) -> Optional[Dict[str, Any]]:
        return next((c for c in self._chats if c.get("id") == chat_id), None)

    def ensure(self, chat_id: str) -> Dict[str, Any]:
        """Get or recreate a chat record (the browser may hold an id after a wipe)."""
        chat = self.get(chat_id)
        if chat:
            return chat
        chat = {"id": chat_id, "title": "New chat", "created": int(time.time()),
                "updated": int(time.time()), "pinned": False}
        self._chats.append(chat)
        self._save()
        return chat

    def list(self, limit: int = 60) -> List[Dict[str, Any]]:
        """Pinned chats first (in their manual pinned_rank order), then by last activity."""
        def key(c: Dict[str, Any]):
            if c.get("pinned"):
                rank = c.get("pinned_rank")
                return (0, rank if isinstance(rank, (int, float)) else 10 ** 12,
                        -(c.get("updated") or 0))
            return (1, 0, -(c.get("updated") or 0))
        return sorted(self._chats, key=key)[:limit]

    def rename(self, chat_id: str, title: str) -> None:
        chat = self.get(chat_id)
        if chat and title:
            chat["title"] = title[:_MAX_TITLE]
            chat["updated"] = int(time.time())
            self._save()

    def set_pinned(self, chat_id: str, pinned: bool) -> Optional[Dict[str, Any]]:
        """Pin a chat to the top of the sidebar, or release it.

        ``updated`` stays untouched on purpose: pinning does not mean "just active",
        and unpinning returns the chat to its real activity position in the list.
        """
        chat = self.get(chat_id)
        if not chat:
            return None
        flag = bool(pinned)
        if bool(chat.get("pinned")) != flag:
            chat["pinned"] = flag
            if flag:
                # A freshly pinned chat goes to the top of the pinned block; the user
                # can then move it with the ▲/▼ controls (POST /api/pins/reorder).
                ranks = [c.get("pinned_rank") for c in self._chats
                         if c.get("pinned") and isinstance(c.get("pinned_rank"), (int, float))]
                chat["pinned_rank"] = (min(ranks) - 1) if ranks else 0
            else:
                chat.pop("pinned_rank", None)
            self._save()
        return chat

    def set_pin_order(self, order: List[str]) -> Optional[List[Dict[str, Any]]]:
        """Apply an explicit order to all currently pinned chats.

        ``order`` must be a permutation of the pinned ids — a partial or stale list
        would silently reshuffle (or lose) other pins. Returns the new chat list, or
        None when the order does not match the pinned set.
        """
        if not isinstance(order, list) or not all(isinstance(x, str) for x in order):
            return None
        pinned = {c["id"] for c in self._chats if c.get("pinned")}
        if len(order) != len(set(order)) or set(order) != pinned:
            return None
        by_id = {c["id"]: c for c in self._chats}
        for idx, cid in enumerate(order):
            by_id[cid]["pinned_rank"] = idx
        self._save()
        return self.list()

    def set_title(self, chat_id: str, title: str) -> Optional[Dict[str, Any]]:
        """Operator-supplied title. Returns the record, or None if nothing changed.

        ``updated`` deliberately stays untouched: the sidebar sorts by last
        activity, and renaming a chat must not launch it to the top. Empty or
        whitespace-only titles are refused here (the caller turns that into a
        400) and the clamp matches the auto-title path.
        """
        chat = self.get(chat_id)
        clean = " ".join(str(title or "").split())
        if not chat or not clean:
            return None
        chat["title"] = clean[:_MAX_TITLE]
        self._save()
        return chat

    def touch(self, chat_id: str) -> None:
        chat = self.ensure(chat_id)
        chat["updated"] = int(time.time())
        self._save()

    def maybe_title_from(self, chat_id: str, text: str) -> None:
        """First user message becomes the title, once."""
        chat = self.get(chat_id)
        if not chat or chat.get("title") not in ("New chat", "", None):
            return
        clean = " ".join((text or "").split())
        if clean:
            self.rename(chat_id, clean[:_MAX_TITLE])

    def delete(self, chat_id: str) -> bool:
        before = len(self._chats)
        self._chats = [c for c in self._chats if c.get("id") != chat_id]
        if len(self._chats) != before:
            self._save()
            return True
        return False


class TranscriptStore:
    """Append-only JSONL transcript per chat (roles: user/assistant/tool/notice)."""

    def __init__(self, data_dir: Path) -> None:
        self.dir = Path(data_dir) / "transcripts"
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, chat_id: str) -> Path:
        safe = "".join(ch for ch in str(chat_id) if ch.isalnum() or ch in "-_")[:64]
        return self.dir / f"{safe or 'unknown'}.jsonl"

    def append(self, chat_id: str, role: str, text: str, **meta: Any) -> Dict[str, Any]:
        row = {"role": role, "text": text, "ts": int(time.time())}
        if meta:
            row.update(meta)
        path = self._path(chat_id)
        try:
            if path.exists() and path.stat().st_size > _MAX_JSONL_BYTES:
                path.replace(path.with_suffix(".jsonl.1"))
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("webchat: cannot append transcript for %s: %s", chat_id, exc)
        return row

    def read(self, chat_id: str, limit: int = 400) -> List[Dict[str, Any]]:
        path = self._path(chat_id)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.warning("webchat: cannot read transcript for %s: %s", chat_id, exc)
            return []
        out: List[Dict[str, Any]] = []
        for line in lines[-limit:]:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
        return out

    def drop(self, chat_id: str, message_id: str) -> None:
        """Delete rows carrying ``message_id`` — used when a sent message turns out
        to be tool-progress chrome (the gateway edits it), so the transcript keeps
        only real conversation turns."""
        target = str(message_id or "")
        if not target:
            return
        path = self._path(chat_id)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        keep: List[str] = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                keep.append(line)
                continue
            if isinstance(row, dict) and str(row.get("message_id") or "") == target:
                continue
            keep.append(line)
        if len(keep) == len(lines):
            return
        tmp = path.with_suffix(".jsonl.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for line in keep:
                    fh.write(line + "\n")
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("webchat: cannot rewrite transcript for %s: %s", chat_id, exc)


    def replace_text(self, chat_id: str, message_id: str, text: str) -> bool:
        """Rewrite the text of a row carrying ``message_id`` in place.

        Used for a streaming answer: Hermes v1.0.0 delivers streamed text as ``send()``
        followed by repeated ``edit_message()`` on the same id, so the row written by
        the first send IS the answer and must be updated, not dropped. Returns False
        when no row carries that id.
        """
        target = str(message_id or "")
        if not target:
            return False
        path = self._path(chat_id)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        hit = False
        out: List[str] = []
        for line in lines:
            if hit:
                out.append(line)
                continue
            try:
                row = json.loads(line)
            except ValueError:
                out.append(line)
                continue
            if isinstance(row, dict) and str(row.get("message_id") or "") == target:
                row["text"] = text
                hit = True
                out.append(json.dumps(row, ensure_ascii=False))
            else:
                out.append(line)
        if not hit:
            return False
        tmp = path.with_suffix(".jsonl.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for line in out:
                    fh.write(line + "\n")
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("webchat: cannot rewrite transcript for %s: %s", chat_id, exc)
            return False
        return True


class MediaStore:
    """Attachment bytes for the web UI, in both directions.

    Two stores, two jobs, on purpose:

    * the gateway media cache (``cache_media_bytes_async``) is what the *agent*
      reaches for — a local path carried on the ``MessageEvent``;
    * this store is what the *browser* renders — served back by id over
      ``GET /api/media/{id}`` so chat history survives a reload without stuffing
      base64 into the transcript or the socket.

    Files are ``<id><ext>``, owner-only, under ``<data_dir>/media``.
    """

    def __init__(self, data_dir: Path) -> None:
        self.dir = Path(data_dir) / "media"
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass

    @staticmethod
    def clean_name(name: str) -> str:
        """Strip any path component and hostile characters from a client-supplied name."""
        base = os.path.basename(str(name or "").replace("\\", "/")).strip()
        base = _UNSAFE_NAME_CHARS.sub("_", base)[:120]
        return base or "file"

    def put(self, data: bytes, name: str = "", mime: str = "") -> Dict[str, Any]:
        """Persist ``data`` and return its public record (no filesystem path)."""
        display = self.clean_name(name)
        ext = Path(display).suffix.lower()
        if not _SAFE_EXT_RE.match(ext):
            ext = (mimetypes.guess_extension(mime or "") or "").lower()[:11]
            if not _SAFE_EXT_RE.match(ext):
                ext = ".bin"
        media_id = uuid.uuid4().hex[:16]
        path = self.dir / f"{media_id}{ext}"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return {"id": media_id, "name": display, "mime": mime or "application/octet-stream",
                "size": len(data)}

    def path(self, media_id: str) -> Optional[Path]:
        """Resolve a media id to its file, or None. Ids are validated, never joined."""
        mid = str(media_id or "").strip()
        if not _MEDIA_ID_RE.match(mid):
            return None
        matches = sorted(self.dir.glob(mid + ".*"))
        return matches[0] if matches else None
