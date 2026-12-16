#!/usr/bin/env python3
"""Live end-to-end test: drives the webchat plugin against a REAL gateway.

Assumes a gateway is running with the webchat platform enabled, and credentials
exist in that HERMES_HOME. Acts exactly like the browser: logs in, opens the
WebSocket, sends a prompt that forces a tool call, clicks the approval button,
runs a slash command, then interrupts a run with /stop.

    python e2e_live_test.py [base_url] [password]
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

from aiohttp import ClientSession, CookieJar, WSMsgType

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("WEBCHAT_URL", "http://127.0.0.1:9120")
PASSWORD = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("WEBCHAT_PASSWORD", "webchat-e2e-pw")
USER = os.environ.get("WEBCHAT_USER", "admin")

SEEN: dict = {"typing": 0, "tool": [], "message": [], "commentary": 0,
              "approval": 0, "user": [], "error": [], "resolved": []}


async def drain(ws, seconds: float, *, auto_approve: bool = True, until_quiet: bool = True) -> None:
    """Collect frames for up to `seconds`, printing them as they arrive."""
    deadline = time.time() + seconds
    quiet_since = time.time()
    while time.time() < deadline:
        remaining = min(deadline - time.time(), 5)
        if remaining <= 0:
            break
        try:
            msg = await ws.receive(timeout=remaining)
        except asyncio.TimeoutError:
            if until_quiet and time.time() - quiet_since > 12:
                break
            continue
        if msg.type is not WSMsgType.TEXT:
            continue
        quiet_since = time.time()
        f = json.loads(msg.data)
        kind = f.get("type")
        text = (f.get("text") or "")
        if kind == "typing":
            SEEN["typing"] += 1
            print(f"    ← typing {f.get('on')}")
        elif kind == "status":
            txt = (f.get("text") or "").strip()
            if txt:
                SEEN["tool"].append(txt)
                print(f"    ← status: {txt[:80]}")
            else:
                print("    ← status: (clear)")
        elif kind == "tool":
            SEEN["tool"].append(f.get("name"))
            print(f"    ← tool: {f.get('name')} — {(f.get('preview') or '')[:70]}")
        elif kind in ("message", "user"):
            SEEN[kind].append(text)
            print(f"    ← {kind}: {text[:160]!r}")
        elif kind == "commentary":
            SEEN["commentary"] += 1
            print(f"    ← commentary: {text[:100]!r}")
        elif kind == "approval":
            SEEN["approval"] += 1
            print(f"    ← APPROVAL: {(f.get('command') or '')[:70]!r} actions="
                  f"{[a['choice'] for a in f.get('actions', [])]}")
            if auto_approve:
                await ws.send_json({"type": "approve", "session_key": f.get("session_key"), "choice": "once"})
                print("    → clicked: Allow Once")
        elif kind == "error":
            SEEN["error"].append(text or json.dumps(f))
            print(f"    ← ERROR: {f}")
        elif kind == "resolved":
            SEEN["resolved"].append(f.get("kind"))
            print(f"    ← resolved {f.get('kind')}")
        else:
            print(f"    ← {kind}")


async def main() -> int:
    async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as s:
        async with s.post(f"{BASE}/api/login", json={"username": USER, "password": PASSWORD}) as r:
            if r.status != 200:
                print(f"login failed: HTTP {r.status} {await r.text()}")
                return 2
            print(f"• logged in ({USER})")
        async with s.get(f"{BASE}/") as r:
            print(f"• SPA: HTTP {r.status}, {(await r.text()).count('Hermes')} brand hits")
        async with s.post(f"{BASE}/api/chats") as r:
            chat = (await r.json())["chat"]["id"]
        print(f"• chat: {chat}")

        ws = await s.ws_connect(f"{BASE}/api/ws", heartbeat=None)
        hello = json.loads((await ws.receive(timeout=5)).data)
        print(f"• ws hello: user={hello.get('username')} chats={len(hello.get('chats', []))}")

        print("\n── phase 1: tool call + real agent turn ──────────────────────")
        await ws.send_json({"type": "send", "chat_id": chat,
                            "text": "Use the terminal tool to run exactly: echo webchat-e2e-ok\n"
                                    "Then reply with just that output, nothing else."})
        await drain(ws, 150)

        print("\n── phase 2: exec approval (destructive command) ─────────────")
        await ws.send_json({"type": "send", "chat_id": chat,
                            "text": "Use the terminal tool to run exactly: rm -rf /tmp/webchat-approval-probe"})
        await drain(ws, 150)

        print("\n── phase 3: slash command ───────────────────────────────────")
        await ws.send_json({"type": "send", "chat_id": chat, "text": "/status"})
        await drain(ws, 90)

        print("\n── phase 4: long run + /stop ────────────────────────────────")
        await ws.send_json({"type": "send", "chat_id": chat,
                            "text": "Run the terminal command `sleep 45` and then tell me it finished."})
        await asyncio.sleep(12)
        await ws.send_json({"type": "stop", "chat_id": chat})
        print("    → sent /stop mid-run")
        await drain(ws, 90)

        await ws.close()

    print("\n════════ RESULT ════════")
    checks = [
        ("agent turn streamed typing", SEEN["typing"] > 0, SEEN["typing"]),
        ("tool activity surfaced", bool(SEEN["tool"]), SEEN["tool"]),
        ("assistant messages delivered", bool(SEEN["message"]), len(SEEN["message"])),
        ("exec approval surfaced", SEEN["approval"] > 0, SEEN["approval"]),
        ("approval resolved", "approval" in SEEN["resolved"], SEEN["resolved"]),
        ("no bridge errors", not SEEN["error"], SEEN["error"]),
    ]
    ok = True
    for name, passed, detail in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name} — {detail}")
        ok = ok and passed
    print("\nSample assistant text:")
    for m in SEEN["message"][:4]:
        print("   •", m[:200].replace("\n", " ⏎ "))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
