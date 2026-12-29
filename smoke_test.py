#!/usr/bin/env python3
"""End-to-end smoke test for the webchat transport (no gateway required).

Boots the real adapter + real HTTP app against a throwaway HERMES_HOME on
127.0.0.1, then exercises login, throttling, cookie auth, chat CRUD, the
WebSocket handshake, inbound dispatch, and password rotation.

    python smoke_test.py            # with the Hermes venv's python

Set HERMES_AGENT_PATH if the Hermes core lives somewhere other than
~/.hermes/hermes-agent.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, os.environ.get("HERMES_AGENT_PATH", str(Path.home() / ".hermes" / "hermes-agent")))

PORT = int(os.environ.get("WEBCHAT_TEST_PORT", "9121"))
HOST = "127.0.0.1"
BASE = f"http://{HOST}:{PORT}"
USER, PW = "smoke", "smoke-test-password"

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        FAILS.append(name)


async def _doc_type(adapter, chat_id: str) -> str:
    """Upload a non-image and report the MessageType the gateway would see."""
    captured: dict = {}
    orig = adapter.handle_message

    async def _cap(event):
        captured["event"] = event

    adapter.handle_message = _cap  # type: ignore[method-assign]
    try:
        await adapter.accept_upload(chat_id, "notes.txt", "text/plain", b"hello\n")
    finally:
        adapter.handle_message = orig  # type: ignore[method-assign]
    return getattr(getattr(captured.get("event"), "message_type", None), "value", "")


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="webchat-smoke-"))
    os.environ["HERMES_HOME"] = str(tmp)

    from aiohttp import ClientSession, CookieJar, WSMsgType

    from gateway.config import PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter as _BPA
    ad_mod_base_edit = _BPA.edit_message

    # Load the plugin exactly like the Hermes plugin loader does: as a package
    # rooted at this directory, so the adapter's relative imports resolve.
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "webchat_plugin", HERE / "__init__.py", submodule_search_locations=[str(HERE)])
    if spec is None or spec.loader is None:
        print("cannot create plugin spec")
        return 2
    pkg = importlib.util.module_from_spec(spec)
    pkg.__package__ = "webchat_plugin"
    pkg.__path__ = [str(HERE)]  # type: ignore[attr-defined]
    sys.modules["webchat_plugin"] = pkg
    spec.loader.exec_module(pkg)
    adapter_mod = sys.modules["webchat_plugin.adapter"]

    # Call the plugin entry point the way the gateway does. A PluginContext's
    # register_platform() is a thin wrapper over platform_registry.register(),
    # so this validates our kwargs against the real PlatformEntry and makes
    # Platform("webchat") resolvable.
    from gateway.platform_registry import PlatformEntry, platform_registry

    registered: dict = {}

    class _FakeCtx:
        def register_platform(self, **kwargs):
            kwargs.setdefault("plugin_name", "webchat")
            platform_registry.register(PlatformEntry(source="plugin", **kwargs))
            registered.update(kwargs)

    pkg.register(_FakeCtx())
    entry = platform_registry.get("webchat")
    check("plugin registered a platform", entry is not None and entry.name == "webchat")
    check("register() passed a valid PlatformEntry", bool(registered.get("check_fn")))
    check("register() declares the allow-all env", registered.get("allow_all_env") == "WEBCHAT_ALLOW_ALL_USERS")
    check("register() exposes a standalone sender", bool(registered.get("standalone_sender_fn")))
    check("Platform('webchat') resolves after registration",
          str(__import__("gateway.config", fromlist=["Platform"]).Platform("webchat").value) == "webchat")

    cfg = PlatformConfig(enabled=True)
    cfg.extra = {"host": HOST, "port": PORT}
    adapter = adapter_mod.WebChatAdapter(cfg)
    adapter.auth.ensure(USER, PW)

    print(f"• data dir: {tmp}")
    check("auth store created", adapter.auth.configured)
    check("password verifies", adapter.auth.check_password(USER, PW))
    check("wrong password rejected", not adapter.auth.check_password(USER, "nope"))
    check("unknown user rejected", not adapter.auth.check_password("root", PW))

    ok = await adapter.connect()
    check("adapter bound its port", ok and adapter._runner is not None, BASE)

    try:
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as s:
            # ── auth ────────────────────────────────────────────────────
            async with s.get(f"{BASE}/api/health") as r:
                check("health is unauthenticated", r.status == 200, str(r.status))
            async with s.get(f"{BASE}/") as r:
                html = await r.text()
                pver = next((ln.split(":", 1)[1].strip().strip("'\"")
                             for ln in (HERE / "plugin.yaml").read_text(encoding="utf-8").splitlines()
                             if ln.startswith("version:")), "")
                check("page shows the running plugin version", bool(pver) and f"v{pver}" in html,
                      pver)
                check("version is a link to the GitHub repository",
                      'href="https://github.com/w0lfzk1n/hermes-webchat"' in html)
                check("no template placeholders leak into the page",
                      "{{VERSION}}" not in html and "{{REPO_URL}}" not in html)
            async with s.get(f"{BASE}/api/chats") as r:
                check("chats require auth", r.status == 401, str(r.status))
            async with s.post(f"{BASE}/api/chats/anything/rename", json={"title": "x"}) as r:
                check("rename requires auth", r.status == 401, str(r.status))
            async with s.post(f"{BASE}/api/chats/anything/pin", json={"pinned": True}) as r:
                check("pin requires auth", r.status == 401, str(r.status))
            async with s.post(f"{BASE}/api/pins/reorder", json={"order": []}) as r:
                check("reorder requires auth", r.status == 401, str(r.status))
            async with s.get(f"{BASE}/api/hermes/update-check") as r:
                check("hermes update-check requires auth", r.status == 401, str(r.status))
            async with s.get(f"{BASE}/api/commands") as r:
                check("commands require auth", r.status == 401, str(r.status))
            async with s.get(f"{BASE}/api/update") as r:
                check("update status requires auth", r.status == 401, str(r.status))
            async with s.post(f"{BASE}/api/update") as r:
                check("update pull requires auth", r.status == 401, str(r.status))
            async with s.post(f"{BASE}/api/login", json={"username": USER, "password": "wrong"}) as r:
                check("bad login rejected", r.status == 401, str(r.status))
            async with s.post(f"{BASE}/api/login", json={"username": USER, "password": PW}) as r:
                body = await r.json()
                check("login accepted", r.status == 200 and body.get("ok"), str(body))
                check("session cookie issued", "webchat_session" in r.cookies)
            # ── command panel ───────────────────────────────────────────
            async with s.get(f"{BASE}/api/commands") as r:
                cbody = await r.json()
                cmds = cbody.get("commands") or []
                by = {c.get("name"): c for c in cmds}
                check("command panel lists the gateway registry", len(cmds) >= 30, str(len(cmds)))
                check("/restart is offered with no required argument",
                      "restart" in by and by["restart"].get("slash") == "/restart"
                      and not by["restart"].get("needs_args"), str(by.get("restart")))
                check("/update is offered with no required argument",
                      "update" in by and by["update"].get("slash") == "/update"
                      and not by["update"].get("needs_args"), str(by.get("update")))
                async with s.get(f"{BASE}/") as _pr:
                    ui_page = await _pr.text()
                check("typed /update is confirmed in the UI like /restart",
                      "function confirmUpdate" in ui_page and r"/^\/update(\s|$)/i" in ui_page)
                check("an argument-taking command is flagged needs_args",
                      any(c.get("needs_args") and str(c.get("args", "")).startswith("<") for c in cmds))
                check("every command carries a description and category label",
                      all(c.get("description") and c.get("category_label") and c.get("slash")
                          for c in cmds))
                check("cli-only commands are excluded",
                      all(not c.get("name") == "doctor" for c in cmds), str(sorted(by)[:5]))
            # ── Hermes /update preflight ────────────────────────────────
            import compat_probe
            import preflight as _pf
            _hroot = Path(sys.modules["gateway"].__file__).resolve().parent.parent
            _pres = compat_probe.probe_tree(_hroot)
            check("compat probe passes on the running Hermes tree",
                  _pres.get("ok") is True, str(_pres.get("missing"))[:200])
            _empty = tmp / "fake-hermes-empty"; _empty.mkdir(exist_ok=True)
            _bad = compat_probe.probe_tree(_empty)
            check("compat probe reports missing APIs on an empty tree",
                  not _bad.get("ok") and any("gateway.platforms.base" in m for m in _bad.get("missing", [])))
            _man = _pf.read_manifest(HERE / "compatibility.json")
            check("compatibility.json declares verified Hermes versions",
                  bool(_man and _man.get("verified") and _man.get("minimum")))
            _upd = lambda: {"ok": True, "available": True, "version": "9.9.9", "commit": "a" * 12}
            _uptodate = lambda: {"ok": True, "available": False}
            _chkfail = lambda: {"ok": False, "available": False, "error": "boom"}
            _fp = tmp / "fake-plugin"; _fp.mkdir(exist_ok=True)
            (_fp / "plugin.yaml").write_text("name: webchat\nversion: 1.2.3\n", encoding="utf-8")
            (_fp / "compatibility.json").write_text(
                '{"schema":1,"plugin":"webchat","hermes":{"minimum":"1.0.0","verified":["9.9.9"]}}',
                encoding="utf-8")
            _calls = {"probe": 0}
            def _probe_ok(*_a, **_k):
                _calls["probe"] += 1
                return {"ok": True, "missing": []}
            r1 = _pf.run_preflight(_fp, _hroot, update_check=_upd, upstream_lookup=lambda p: None, probe=_probe_ok)
            check("preflight: plugin-verified target → covered_local (no probe)",
                  r1["status"] == "covered_local" and _calls["probe"] == 0, r1["status"])
            (_fp / "compatibility.json").write_text(
                '{"schema":1,"plugin":"webchat","hermes":{"minimum":"1.0.0","verified":["1.0.4"]}}',
                encoding="utf-8")
            r2 = _pf.run_preflight(_fp, _hroot, update_check=_upd,
                                   upstream_lookup=lambda p: {"version": "2.0.0", "manifest": {"verified": ["9.9.9"]}},
                                   probe=_probe_ok)
            check("preflight: upstream-verified target → covered_upstream",
                  r2["status"] == "covered_upstream" and r2.get("upstream_plugin_version") == "2.0.0", r2["status"])
            r3 = _pf.run_preflight(_fp, _hroot, update_check=_upd, upstream_lookup=lambda p: None, probe=_probe_ok)
            check("preflight: no coverage, probe clean → probe_ok", r3["status"] == "probe_ok", r3["status"])
            r4 = _pf.run_preflight(_fp, _hroot, update_check=_upd, upstream_lookup=lambda p: None,
                                   probe=lambda root, sha: {"ok": False,
                                                            "missing": ["gateway.platforms.base: class X is gone"]})
            check("preflight: probe finds missing APIs → blocked",
                  r4["status"] == "blocked" and "gateway.platforms.base" in (r4.get("probe") or {}).get("missing", [""])[0],
                  r4["status"])
            r5 = _pf.run_preflight(_fp, _hroot, update_check=_uptodate, upstream_lookup=lambda p: None, probe=_probe_ok)
            check("preflight: no Hermes update → up_to_date", r5["status"] == "up_to_date", r5["status"])
            r6 = _pf.run_preflight(_fp, _hroot, update_check=_chkfail, upstream_lookup=lambda p: None, probe=_probe_ok)
            check("preflight: failed update check → check_failed", r6["status"] == "check_failed", r6["status"])
            r7 = _pf.run_preflight(_fp, _hroot, update_check=_upd, upstream_lookup=lambda p: None,
                                   probe=lambda root, sha: {"ok": False, "error": "git archive failed", "missing": []})
            check("preflight: probe infrastructure error → probe_error", r7["status"] == "probe_error", r7["status"])
            _wmod = sys.modules["webchat_plugin.webapp"]
            _orig_pre = _wmod._preflight.run_preflight
            _wmod._preflight.run_preflight = lambda *a, **k: {
                "status": "covered_local", "target": "9.9.9", "plugin_version": "1.2.3"}
            try:
                async with s.get(f"{BASE}/api/hermes/update-check") as r:
                    _j = await r.json()
                    check("hermes update-check endpoint returns the preflight",
                          r.status == 200 and _j.get("status") == "covered_local", str(_j)[:150])
            finally:
                _wmod._preflight.run_preflight = _orig_pre

            async with s.get(f"{BASE}/api/me") as r:
                body = await r.json()
                check("me() authenticated", r.status == 200 and body.get("username") == USER,
                      f"HTTP {r.status} {body}")
            async with s.get(f"{BASE}/") as r:
                page = await r.text()
                check("SPA served", r.status == 200 and "Hermes" in page and len(page) > 5000,
                      f"{len(page)} bytes")
            # Cloudflare's managed challenge can hand the page back as the response to a
            # POST to the page URL; a reload then resubmits that POST.
            async with s.post(f"{BASE}/", data="__cf_chl_tk=x", allow_redirects=False) as r:
                check("POST to the page URL redirects instead of 405ing",
                      r.status == 303 and r.headers.get("Location") == "/",
                      f"{r.status} {r.headers.get('Location')}")
            async with s.put(f"{BASE}/", allow_redirects=False) as r:
                check("other methods still 405 (not silently accepted)", r.status == 405, str(r.status))

            # ── chats ───────────────────────────────────────────────────
            async with s.post(f"{BASE}/api/chats") as r:
                payload = await r.json()
                chat = payload.get("chat") or {}
                if not chat.get("id"):
                    check("chat created", False, f"HTTP {r.status} {payload}")
                check("chat created", bool(chat.get("id")), chat.get("id", ""))
            async with s.get(f"{BASE}/api/chats") as r:
                check("chat listed", any(c["id"] == chat["id"] for c in (await r.json())["chats"]))

            # ── rename ──────────────────────────────────────────────────
            # A second chat on purpose: the auto-title check further down
            # relies on the first chat still being called "New chat".
            async with s.post(f"{BASE}/api/chats") as r:
                ren = (await r.json()).get("chat") or {}
            before_updated = adapter.chats.get(ren["id"])["updated"]
            async with s.post(f"{BASE}/api/chats/{ren['id']}/rename",
                              json={"title": "  Renamed   by  smoke  "}) as r:
                body = await r.json()
                check("rename accepted", r.status == 200 and body.get("chat", {}).get("title") == "Renamed by smoke",
                      f"HTTP {r.status} {body}")
            async with s.get(f"{BASE}/api/chats") as r:
                titles = {c["id"]: c["title"] for c in (await r.json())["chats"]}
                check("rename visible in the chat index", titles.get(ren["id"]) == "Renamed by smoke",
                      str(titles.get(ren["id"])))
            check("rename does not reorder the list (updated untouched)",
                  adapter.chats.get(ren["id"])["updated"] == before_updated,
                  f"{before_updated} -> {adapter.chats.get(ren['id'])['updated']}")
            async with s.post(f"{BASE}/api/chats/{ren['id']}/rename", json={"title": "   "}) as r:
                check("blank title rejected", r.status == 400, str(r.status))
            async with s.post(f"{BASE}/api/chats/{ren['id']}/rename", json={"title": "x" * 81}) as r:
                check("over-long title rejected", r.status == 400, str(r.status))
            async with s.post(f"{BASE}/api/chats/{ren['id']}/rename", json={"title": "y" * 80}) as r:
                check("80-char title accepted", r.status == 200, str(r.status))
            async with s.post(f"{BASE}/api/chats/{ren['id']}/rename", json={}) as r:
                check("missing title rejected", r.status == 400, str(r.status))
            async with s.post(f"{BASE}/api/chats/deadbeefdeadbeef/rename", json={"title": "nope"}) as r:
                check("unknown chat rejected", r.status == 404, str(r.status))

            # ── pinning ─────────────────────────────────────────────────
            # Make the second chat unambiguously newer so order changes are real.
            adapter.chats.get(ren["id"])["updated"] = adapter.chats.get(chat["id"])["updated"] + 100
            before_pin_updated = adapter.chats.get(chat["id"])["updated"]
            async with s.post(f"{BASE}/api/chats/{chat['id']}/pin", json={"pinned": True}) as r:
                body = await r.json()
                check("pin accepted", r.status == 200 and body.get("chat", {}).get("pinned") is True,
                      f"HTTP {r.status} {body}")
            async with s.get(f"{BASE}/api/chats") as r:
                listed = (await r.json())["chats"]
                check("pinned older chat sorts to the top", bool(listed) and listed[0]["id"] == chat["id"],
                      str([c["id"] for c in listed[:3]]))
            check("pin does not touch updated",
                  adapter.chats.get(chat["id"])["updated"] == before_pin_updated)
            from store import ChatStore as _PinStore
            check("pin persisted to chats.json",
                  _PinStore(tmp / "webchat").get(chat["id"]).get("pinned") is True)
            async with s.post(f"{BASE}/api/chats/{chat['id']}/pin", json={"pinned": False}) as r:
                body = await r.json()
                check("unpin accepted", r.status == 200 and body.get("chat", {}).get("pinned") is False,
                      f"HTTP {r.status} {body}")
            async with s.get(f"{BASE}/api/chats") as r:
                listed = (await r.json())["chats"]
                check("unpinned chat falls back to activity order", bool(listed) and listed[0]["id"] == ren["id"],
                      str([c["id"] for c in listed[:3]]))
            async with s.post(f"{BASE}/api/chats/{chat['id']}/pin", json={}) as r:
                check("pin without pinned flag rejected", r.status == 400, str(r.status))
            async with s.post(f"{BASE}/api/chats/deadbeefdeadbeef/pin", json={"pinned": True}) as r:
                check("pin unknown chat rejected", r.status == 404, str(r.status))

            # ── pinned order (move pinned chats up/down) ───────────────
            async with s.post(f"{BASE}/api/chats/{chat['id']}/pin", json={"pinned": True}) as r:
                await r.read()
            async with s.post(f"{BASE}/api/chats/{ren['id']}/pin", json={"pinned": True}) as r:
                await r.read()
            async with s.get(f"{BASE}/api/chats") as r:
                listed = [c["id"] for c in (await r.json())["chats"]]
            check("freshly pinned chat lands on top of the pinned block",
                  listed[:2] == [ren["id"], chat["id"]], str(listed[:3]))
            before_reorder_updated = (adapter.chats.get(chat["id"])["updated"],
                                      adapter.chats.get(ren["id"])["updated"])
            async with s.post(f"{BASE}/api/pins/reorder",
                              json={"order": [chat["id"], ren["id"]]}) as r:
                body = await r.json()
                check("reorder accepted", r.status == 200 and body.get("ok") is True,
                      f"HTTP {r.status} {body}")
            async with s.get(f"{BASE}/api/chats") as r:
                listed = [c["id"] for c in (await r.json())["chats"]]
                check("reordered pinned chats follow the given order",
                      listed[:2] == [chat["id"], ren["id"]], str(listed[:3]))
            check("reorder does not touch updated",
                  (adapter.chats.get(chat["id"])["updated"],
                   adapter.chats.get(ren["id"])["updated"]) == before_reorder_updated)
            check("pinned order persisted to chats.json",
                  [c["id"] for c in _PinStore(tmp / "webchat").list()][:2] == [chat["id"], ren["id"]])
            async with s.post(f"{BASE}/api/pins/reorder", json={"order": [chat["id"]]}) as r:
                check("partial pinned order rejected", r.status == 400, str(r.status))
            async with s.post(f"{BASE}/api/pins/reorder",
                              json={"order": ["deadbeefdeadbeef", ren["id"]]}) as r:
                check("unknown chat id in pinned order rejected", r.status == 400, str(r.status))
            async with s.post(f"{BASE}/api/pins/reorder", json={"order": "nope"}) as r:
                check("non-list pinned order rejected", r.status == 400, str(r.status))
            # restore an unpinned baseline for the remaining tests
            for _cid in (chat["id"], ren["id"]):
                async with s.post(f"{BASE}/api/chats/{_cid}/pin", json={"pinned": False}) as r:
                    await r.read()

            # ── websocket ───────────────────────────────────────────────
            ws = await s.ws_connect(f"{BASE}/api/ws", heartbeat=None)
            first = await ws.receive(timeout=5)
            hello = json.loads(first.data) if first.type is WSMsgType.TEXT else {}
            check("ws hello frame", hello.get("type") == "hello" and hello.get("username") == USER)

            await ws.send_json({"type": "send", "chat_id": chat["id"], "text": "hello from the smoke test"})
            got_user = False
            for _ in range(3):
                msg = await ws.receive(timeout=5)
                if msg.type is not WSMsgType.TEXT:
                    continue
                if json.loads(msg.data).get("type") == "user":
                    got_user = True
                    break
            check("inbound message echoed back (on-loop emit path)", got_user)
            check("transcript persisted", any(
                row["role"] == "user" for row in adapter.transcripts.read(chat["id"])))
            check("chat auto-titled", adapter.chats.get(chat["id"])["title"].startswith("hello from"))

            # off-loop emit (the tool-event path: called from the agent worker thread)
            import threading
            done = threading.Event()

            def worker() -> None:
                adapter._emit({"type": "tool", "chat_id": chat["id"], "name": "terminal",
                               "preview": "ls -la", "args": {"command": "ls -la"}})
                done.set()

            threading.Thread(target=worker, daemon=True).start()
            done.wait(2)
            got_tool = False
            for _ in range(4):
                msg = await ws.receive(timeout=5)
                if msg.type is WSMsgType.TEXT and json.loads(msg.data).get("type") == "tool":
                    got_tool = True
                    break
            check("cross-thread emit works (tool frames)", got_tool)

            # ── approval prompt round trip ──────────────────────────────
            class _Prompt:
                chat_id = chat["id"]
                session_key = "webchat:smoke"
                command = "rm -rf /tmp/nothing"
                description = "dangerous command"
                text = "Approval required"
                actions = [("Allow Once", "once", "primary"), ("Deny", "deny", "danger")]
                request_id = "req-smoke-1"          # the gateway's own id for this approval

            await adapter._send_exec_approval_prompt(_Prompt())
            got_appr = False
            for _ in range(4):
                msg = await ws.receive(timeout=5)
                if msg.type is WSMsgType.TEXT:
                    frame = json.loads(msg.data)
                    if frame.get("type") == "approval":
                        got_appr = bool(frame.get("actions")) and frame.get("command")
                        check("approval frame carries the gateway's request id",
                              frame.get("request_id") == "req-smoke-1", str(frame.get("request_id")))
                        break
            check("approval prompt reaches the browser", got_appr)
            check("approval tracked for reconnect", "req-smoke-1" in adapter._pending_approvals,
                  str(list(adapter._pending_approvals)))

            # A second card must not displace the first (keyed by request id, not session).
            _Prompt2 = type("_Prompt2", (_Prompt,), {"request_id": "req-smoke-2",
                                                     "command": "rm -rf /tmp/other"})
            await adapter._send_exec_approval_prompt(_Prompt2())

            async def _next_frame(pred, tries=8):        # drain to the frame under test
                for _ in range(tries):
                    msg = await ws.receive(timeout=5)
                    if msg.type is WSMsgType.TEXT:
                        frame = json.loads(msg.data)
                        if pred(frame):
                            return frame
                return {}

            got_second = await _next_frame(lambda f: f.get("type") == "approval"
                                           and f.get("request_id") == "req-smoke-2")
            check("second card emitted with its own id", bool(got_second))
            check("two queued cards are both retained",
                  {"req-smoke-1", "req-smoke-2"} <= set(adapter._pending_approvals),
                  str(list(adapter._pending_approvals)))

            # ── request-id scoping (the FIFO bug this guards against) ───
            import sys as _sys
            _adapter_mod = _sys.modules["webchat_plugin.adapter"]
            _ap = _adapter_mod._approval_gate()          # approval.gate, or tools.approval on older cores
            _ApprovalEntry = _adapter_mod._core_module("approval.gateway_wait",
                                                       "tools.approval_gateway_wait")._ApprovalEntry
            check("approval gate module resolvable on this core", _ap is not None)
            _sess = "webchat:scope"
            e1, e2 = _ApprovalEntry({"request_id": "req-a"}), _ApprovalEntry({"request_id": "req-b"})
            with _ap._lock:
                _ap._gateway_queues[_sess] = [e1, e2]
            n = adapter.resolve_approval(_sess, "deny", "req-b")
            with _ap._lock:
                left = [e.data.get("request_id") for e in _ap._gateway_queues.get(_sess, [])]
                _ap._gateway_queues.pop(_sess, None)
            check("answering the second card resolves only that request",
                  n == 1 and left == ["req-a"] and e2.result == "deny" and not e1.event.is_set(),
                  f"resolved={n} left={left}")
            check("a stale card id resolves nothing",
                  adapter.resolve_approval(_sess, "deny", "req-gone") == 0)
            check("a press without a request id resolves nothing (v1.0.0: no FIFO fallback)",
                  adapter.resolve_approval(_sess, "once", "") == 0 and e1.result is None)
            # the successful resolve above emitted one "resolved" frame — consume it
            await _next_frame(lambda f: f.get("type") == "resolved" and f.get("kind") == "approval")
            adapter._pending_approvals.clear()

            # ── Deny-only until the card showed the whole command (v1.0.0) ───
            _dsess = "webchat:denyonly"
            e3 = _ApprovalEntry({"request_id": "req-deny-only"})
            with _ap._lock:
                _ap._gateway_queues[_dsess] = [e3]
            check("an approve press is refused while the request is Deny-only",
                  adapter.resolve_approval(_dsess, "once", "req-deny-only") == 0
                  and not e3.event.is_set())
            _ap.restrict_gateway_approval_card_to_deny(_dsess, "req-deny-only", restricted=False)
            check("the approve press lands once the card shows the whole command",
                  adapter.resolve_approval(_dsess, "once", "req-deny-only") == 1
                  and e3.result == "once",
                  f"result={e3.result!r}")
            with _ap._lock:
                _ap._gateway_queues.pop(_dsess, None)
            await _next_frame(lambda f: f.get("type") == "resolved" and f.get("request_id") == "req-deny-only")

            # ── the base class lifts Deny-only for a card it actually rendered (v1.0.0) ──
            _bsess = "webchat:base-card"
            ebase = _ApprovalEntry({"request_id": "req-base-card"})
            with _ap._lock:
                _ap._gateway_queues[_bsess] = [ebase]
            await adapter.send_exec_approval(chat_id=chat["id"], command="echo base-card",
                                             session_key=_bsess, description="smoke card",
                                             request_id="req-base-card")
            check("send_exec_approval lifts Deny-only for the card we rendered",
                  ebase.card_deny_only is False)
            await _next_frame(lambda f: f.get("type") == "approval"
                              and f.get("request_id") == "req-base-card")
            check("an approve press lands after the base-class render",
                  adapter.resolve_approval(_bsess, "once", "req-base-card") == 1,
                  f"result={ebase.result!r}")
            with _ap._lock:
                _ap._gateway_queues.pop(_bsess, None)
            await _next_frame(lambda f: f.get("type") == "resolved" and f.get("request_id") == "req-base-card")

            # ── a timed-out approval must never come back ───────────────
            _tsess = "webchat:timeout"
            te = _ApprovalEntry({"request_id": "req-timeout"})
            with _ap._lock:
                _ap._gateway_queues[_tsess] = [te]
            _Prompt3 = type("_Prompt3", (_Prompt,), {"request_id": "req-timeout",
                                                     "session_key": _tsess,
                                                     "command": "echo timeout-case"})
            await adapter._send_exec_approval_prompt(_Prompt3())
            await _next_frame(lambda f: f.get("type") == "approval"
                              and f.get("request_id") == "req-timeout")
            check("observer hooked onto the gateway's wait", len(te.observers) == 1,
                  str(len(te.observers)))
            row = adapter.transcripts.read(chat["id"])[-1]
            check("approval persisted as a plain notice, not a re-rendered card",
                  row.get("role") == "notice" and "approval request" in str(row.get("text")),
                  f"role={row.get('role')}")
            # the waiter's own timeout cleanup: leave the queue, wake the observers
            with _ap._lock:
                _ap._gateway_queues[_tsess].remove(te)
                observers, te.observers = te.observers, []
            for _o in observers:
                _o("timeout")
            check("timed-out card dropped from the replay set",
                  "req-timeout" not in adapter._pending_approvals,
                  str(list(adapter._pending_approvals)))
            rf = await _next_frame(lambda f: f.get("type") == "resolved"
                                   and f.get("request_id") == "req-timeout")
            check("timeout retires the card in the browser",
                  rf.get("expired") is True and rf.get("reason") == "timeout", str(rf))
            hello = adapter.hello_payload()
            check("hello no longer replays the expired approval",
                  all(p.get("request_id") != "req-timeout" for p in hello["pending_approvals"]),
                  str([p.get("request_id") for p in hello["pending_approvals"]]))
            # a card whose wake-up was missed entirely is pruned at hello
            adapter._pending_approvals["req-lost"] = {"type": "approval", "request_id": "req-lost",
                                                      "chat_id": chat["id"],
                                                      "session_key": "webchat:gone"}
            hello2 = adapter.hello_payload()
            check("a card the gateway no longer queues is pruned on hello",
                  all(p.get("request_id") != "req-lost" for p in hello2["pending_approvals"]),
                  str([p.get("request_id") for p in hello2["pending_approvals"]]))
            await _next_frame(lambda f: f.get("type") == "resolved"
                              and f.get("request_id") == "req-lost")

            # ── tool-progress path (send + edit in place) ───────────────
            res = await adapter.send(chat["id"], "⚙️ terminal: \"echo hi\"")
            check("progress bubble sent", res.success and res.message_id)
            check("progress row persisted before edit", any(
                row.get("message_id") == res.message_id for row in adapter.transcripts.read(chat["id"])))
            edit = await adapter.edit_message(chat["id"], res.message_id, "⚙️ terminal: \"echo hi\"\n⚙️ read_file")
            check("edit_message supported (gateway needs this for tool progress)", edit.success)
            got_edit = False
            for _ in range(3):
                msg = await ws.receive(timeout=5)
                if msg.type is WSMsgType.TEXT:
                    frame = json.loads(msg.data)
                    if frame.get("type") == "edit" and frame.get("message_id") == res.message_id:
                        got_edit = bool(frame.get("text"))
                        break
            check("edit frame reaches the browser (tool chip)", got_edit)
            check("progress chrome dropped from transcript", not any(
                row.get("message_id") == res.message_id for row in adapter.transcripts.read(chat["id"])))
            check("edit_message overrides the base stub",
                  type(adapter).edit_message is not ad_mod_base_edit)

            # ── Hermes v1.0.0 routing: commentary + streamed answer ─────
            # stream_events/render_message_event are gone; commentary is a send with
            # metadata._interim_send and the streamed answer is send(expect_edits) +
            # edits of the same message id.
            cres = await adapter.send(chat["id"], "Let me check that…",
                                      metadata={"_interim_send": True})
            cframes = []
            for _ in range(4):
                msg = await ws.receive(timeout=5)
                if msg.type is WSMsgType.TEXT:
                    fr = json.loads(msg.data)
                    cframes.append(fr)
                    if fr.get("type") == "commentary":
                        break
            cframe = next((f for f in cframes if f.get("type") == "commentary"), {})
            check("interim send is a commentary frame, not an assistant message",
                  bool(cframe) and not any(f.get("type") == "message" for f in cframes),
                  str([f.get("type") for f in cframes]))
            crows = [r for r in adapter.transcripts.read(chat["id"])
                     if r.get("role") == "commentary" and r.get("text") == "Let me check that…"]
            check("commentary persisted as the commentary role", len(crows) == 1)

            sres = await adapter.send(chat["id"], "Half an ans",
                                      metadata={"expect_edits": True})
            check("streaming preview sent with expect_edits is tracked",
                  sres.message_id in adapter._stream_ids)
            await adapter.edit_message(chat["id"], sres.message_id, "Half an answer")
            await adapter.edit_message(chat["id"], sres.message_id, "The full answer.",
                                       finalize=True)
            rows = [r for r in adapter.transcripts.read(chat["id"])
                    if r.get("message_id") == sres.message_id]
            check("streamed answer row survives and holds the final text",
                  len(rows) == 1 and rows[0].get("text") == "The full answer."
                  and rows[0].get("role") == "assistant", str(rows))
            check("finalize clears the streaming id", sres.message_id not in adapter._stream_ids)
            eframe = await _next_frame(lambda f: f.get("type") == "edit"
                                       and f.get("message_id") == sres.message_id)
            check("answer edit frame is marked kind=answer", eframe.get("kind") == "answer",
                  str(eframe.get("kind")))

            # the "⏳ Working" heartbeat: interim send, then edits of the same id
            hres = await adapter.send(chat["id"], "⏳ Working — 0 min",
                                      metadata={"_interim_send": True})
            hframe = await _next_frame(lambda f: f.get("type") == "commentary"
                                       and f.get("message_id") == hres.message_id)
            check("interim frame carries its message id", bool(hframe))
            await adapter.edit_message(chat["id"], hres.message_id, "⏳ Working — 1 min")
            hrows = [r for r in adapter.transcripts.read(chat["id"])
                     if r.get("message_id") == hres.message_id]
            check("edited heartbeat row is dropped from the transcript", hrows == [], str(hrows))
            hfer = await _next_frame(lambda f: f.get("type") == "edit"
                                     and f.get("message_id") == hres.message_id)
            check("heartbeat edit is kind=commentary (same line rewritten)",
                  hfer.get("kind") == "commentary" and hfer.get("text") == "⏳ Working — 1 min",
                  str(hfer.get("kind")))

            # ── attachments: inbound (browser -> agent) ─────────────────
            png = b"\x89PNG\r\n\x1a\n" + bytes(64)  # magic bytes are what classify it
            async with s.post(f"{BASE}/api/upload", data=png,
                              headers={"Content-Type": "image/png", "X-File-Name": "shot.png",
                                       "X-Caption": "a test screenshot", "X-Chat-Id": chat["id"]}) as r:
                up = await r.json()
                check("inbound upload accepted", r.status == 200 and bool(up.get("ok")), str(up))
            media_id = (up.get("media") or {}).get("id", "")

            got_upl = False
            for _ in range(4):
                msg = await ws.receive(timeout=5)
                if msg.type is WSMsgType.TEXT:
                    frame = json.loads(msg.data)
                    if frame.get("type") == "user_media":
                        got_upl = ((frame.get("media") or {}).get("id") == media_id
                                   and isinstance(frame.get("ts"), int))
                        break
            check("inbound attachment echoed to the browser (with ts)", got_upl)

            mrows = [x for x in adapter.transcripts.read(chat["id"]) if x.get("role") == "media"]
            check("attachment persisted in transcript", bool(mrows) and mrows[-1].get("media_id") == media_id)
            check("attachment row carries direction + timestamp",
                  bool(mrows) and mrows[-1].get("direction") == "in"
                  and isinstance(mrows[-1].get("ts"), int))

            async with s.get(f"{BASE}/api/media/{media_id}") as r:
                served = await r.read()
                check("attachment served back by id", r.status == 200 and served == png,
                      f"HTTP {r.status} {len(served)} bytes")
            async with s.get(f"{BASE}/api/media/..%2F..%2Fetc%2Fpasswd") as r:
                check("media id validated (traversal refused)", r.status == 404, str(r.status))
            async with s.get(f"{BASE}/api/media/notanid") as r:
                check("media id validated (malformed refused)", r.status == 404, str(r.status))

            async with ClientSession() as s4:
                async with s4.post(f"{BASE}/api/upload", data=b"x",
                                   headers={"X-File-Name": "t.bin"}) as r:
                    check("upload requires auth", r.status == 401, str(r.status))
                async with s4.get(f"{BASE}/api/media/{media_id}") as r:
                    check("media fetch requires auth", r.status == 401, str(r.status))
            async with s.post(f"{BASE}/api/upload", data=b"x" * (adapter.max_upload_bytes + 16),
                              headers={"Content-Type": "application/octet-stream",
                                       "X-File-Name": "too-big.bin", "X-Chat-Id": chat["id"]}) as r:
                check("oversize upload refused (413)", r.status == 413, str(r.status))

            # ── attachments: outbound (agent -> browser) ────────────────
            out_txt = tmp / "hermes-output.txt"
            out_txt.write_text("hello from hermes\n")
            doc = await adapter.send_document(chat["id"], str(out_txt), caption="here you go")
            check("outbound document accepted", doc.success, str(doc.error or ""))
            out_png = tmp / "hermes-image.png"
            out_png.write_bytes(png)
            img = await adapter.send_image_file(chat["id"], str(out_png))
            check("outbound image accepted", img.success, str(img.error or ""))
            # gateway path: a MEDIA: directive goes through BasePlatformAdapter.send_multiple_images,
            # which calls send_image_file(chat_id=..., image_path=...)
            batch = await adapter.send_multiple_images(chat["id"], [(out_png.as_uri(), "")])
            check("gateway-style image delivery (image_path= keyword) works",
                  batch.success, str(batch.error or ""))

            out_frames = []
            for _ in range(6):
                msg = await ws.receive(timeout=5)
                if msg.type is WSMsgType.TEXT:
                    frame = json.loads(msg.data)
                    if frame.get("type") == "media":
                        out_frames.append(frame)
                    if len(out_frames) >= 3:
                        break
            check("outbound media frames reach the browser", len(out_frames) == 3)
            check("outbound frame carries an id, not inline base64",
                  all((f.get("media") or {}).get("id") and "data" not in f for f in out_frames))
            check("outbound frame carries a timestamp",
                  all(isinstance(f.get("ts"), int) for f in out_frames))
            if out_frames:
                oid = (out_frames[0].get("media") or {}).get("id", "")
                async with s.get(f"{BASE}/api/media/{oid}") as r:
                    body = await r.read()
                    check("outbound media served back", r.status == 200 and b"hello from hermes" in body,
                          f"HTTP {r.status} {len(body)} bytes")
            orows = [x for x in adapter.transcripts.read(chat["id"]) if x.get("direction") == "out"]
            check("outbound media persisted in transcript", len(orows) == 3)
            check("outbound caption stored on the media row",
                  any(x.get("text") == "here you go" for x in orows))

            # ── the exact event handed to the gateway ───────────────────
            captured: dict = {}
            orig_handle = adapter.handle_message

            async def _capture(event):
                captured["event"] = event

            adapter.handle_message = _capture  # type: ignore[method-assign]
            try:
                await adapter.accept_upload(chat["id"], "roundtrip.png", "image/png",
                                            b"\x89PNG\r\n\x1a\n" + bytes(32), "look at this")
            finally:
                adapter.handle_message = orig_handle  # type: ignore[method-assign]
            ev = captured.get("event")
            check("gateway-facing event built", ev is not None)
            check("event carries exactly one cached attachment",
                  ev is not None and len(ev.media_urls) == 1 and len(ev.media_types) == 1)
            check("cached attachment really exists on disk",
                  bool(ev) and Path(ev.media_urls[0]).is_file())
            check("cached file is 0600",
                  bool(ev) and oct(Path(ev.media_urls[0]).stat().st_mode & 0o777) == "0o600")
            check("event message_type is PHOTO for an image",
                  ev is not None and getattr(ev.message_type, "value", "") == "photo")
            check("attachment not marked as text-inlined",
                  ev is not None and ev.media_text_inlined == [False])
            check("original filename rides beside the cache path",
                  ev is not None and ev.media_filenames == ["roundtrip.png"],
                  str(getattr(ev, "media_filenames", None)))
            check("agent is told where the file is",
                  bool(ev) and "roundtrip.png" in ev.text and "saved at:" in ev.text)
            check("caption survives into the event text",
                  bool(ev) and "look at this" in ev.text)
            check("non-image upload maps to DOCUMENT",
                  await _doc_type(adapter, chat["id"]) == "document")

            mdir = tmp / "webchat" / "media"
            check("media dir is 0700", oct(mdir.stat().st_mode & 0o777) == "0o700",
                  oct(mdir.stat().st_mode & 0o777))
            modes = {oct(f.stat().st_mode & 0o777) for f in mdir.iterdir() if f.is_file()}
            check("media files are 0600", modes == {"0o600"}, str(modes))

            await ws.close()

            # ── wrong password lockout ──────────────────────────────────
            async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as s2:
                locked = False
                for _ in range(9):
                    async with s2.post(f"{BASE}/api/login", json={"username": USER, "password": "x"}) as r:
                        if r.status == 429:
                            locked = True
                            break
                check("brute force gets throttled", locked)

            # ── password rotation invalidates sessions ──────────────────
            async with s.post(f"{BASE}/api/password",
                              json={"current": PW, "new": "smoke-test-password-2"}) as r:
                check("password change accepted", r.status == 200, str(r.status))
            check("secret rotated", adapter.auth.check_password(USER, "smoke-test-password-2"))
            async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as s3:
                async with s3.get(f"{BASE}/api/me",
                                  headers={"Cookie": "webchat_session=garbage.payload"}) as r:
                    check("forged cookie rejected", r.status == 401, str(r.status))

        # ── out-of-process sender (hermes send / cron in a separate process) ──
        res = await adapter_mod.standalone_send(None, chat["id"], "standalone probe")
        check("standalone sender delivers", bool(res.get("success")) and bool(res.get("message_id")), str(res))
        from store import ChatStore as _CS, TranscriptStore as _TS
        rows = _TS(tmp / "webchat").read(chat["id"])
        check("standalone row lands in the transcript",
              any(r.get("text") == "standalone probe" for r in rows))
        check("standalone send bumps the chat's updated",
              (_CS(tmp / "webchat").get(chat["id"]) or {}).get("updated", 0) >= chat["created"])
        check("standalone sender refuses an empty chat",
              "error" in (await adapter_mod.standalone_send(None, "", "x")))
        mres = await adapter_mod.standalone_send(None, chat["id"], "", media_files=[str(out_png)])
        mrows = _TS(tmp / "webchat").read(chat["id"])
        check("standalone media-only send skips the empty text row",
              bool(mres.get("success"))
              and not any(r.get("role") == "assistant" and not r.get("text") for r in mrows)
              and sum(1 for r in mrows if r.get("role") == "media" and r.get("direction") == "out") == 4,
              str(mres))

        # ── self-update logic (temp git remote; never touches the real checkout) ──
        wmod = sys.modules.get("webchat_plugin.webapp")
        check("webapp module is importable for update tests", wmod is not None)
        if wmod is not None:
            orig_dir = wmod._PLUGIN_DIR
            troot = tmp / "updtest"
            bare = troot / "remote.git"
            a = troot / "a"
            b = troot / "b"

            def _run(*args, cwd=None):
                return subprocess.run(list(args), cwd=str(cwd) if cwd else None,
                                      capture_output=True, text=True, check=True).stdout

            def _commit(work, name, content):
                (work / name).parent.mkdir(parents=True, exist_ok=True)
                (work / name).write_text(content, encoding="utf-8")
                _run("git", "-C", str(work), "add", "-A")
                _run("git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t",
                     "commit", "-q", "-m", "touch " + name)

            troot.mkdir(parents=True, exist_ok=True)
            _run("git", "init", "-q", "--bare", str(bare))
            _run("git", "init", "-q", "-b", "main", str(a))
            _commit(a, "plugin.yaml", "name: webchat\nversion: 0.1.0\n")
            _commit(a, "ui/index.html", "<html>1</html>\n")
            _commit(a, "adapter.py", "# v1\n")
            _run("git", "-C", str(a), "remote", "add", "origin", str(bare))
            _run("git", "-C", str(a), "push", "-q", "-u", "origin", "main")
            _run("git", "clone", "-q", "-b", "main", str(bare), str(b))
            _run("git", "-C", str(b), "config", "user.name", "t")
            _run("git", "-C", str(b), "config", "user.email", "t@t")
            wmod._PLUGIN_DIR = a
            try:
                st = wmod._update_status()
                check("update status reports a clean, up-to-date checkout",
                      st.get("git") and st.get("behind") == 0 and not st.get("dirty")
                      and st.get("version") == "0.1.0", str(st))
                # remote advances: UI-only change first
                _commit(b, "ui/index.html", "<html>2</html>\n")
                _run("git", "-C", str(b), "push", "-q", "origin", "main")
                st = wmod._update_status()
                check("update status sees the new commit",
                      st.get("behind") == 1 and st.get("commits") and
                      "ui/index.html" in st["commits"][0]["subject"], str(st.get("commits")))
                # dirty tree refuses the pull
                (a / "local.txt").write_text("x", encoding="utf-8")
                dirty = wmod._update_pull()
                check("update pull refuses a dirty working tree",
                      not dirty.get("ok") and "local changes" in str(dirty.get("error")), str(dirty))
                (a / "local.txt").unlink()
                ui = wmod._update_pull()
                check("UI-only update pulls and needs no restart",
                      ui.get("ok") and ui.get("ui_only") and not ui.get("restart_required")
                      and ui.get("after") != ui.get("before"), str(ui))
                # remote advances again: backend + version change
                _commit(b, "adapter.py", "# v2\n")
                _commit(b, "plugin.yaml", "name: webchat\nversion: 0.2.0\n")
                _run("git", "-C", str(b), "push", "-q", "origin", "main")
                be = wmod._update_pull()
                check("backend update pulls and asks for a gateway restart",
                      be.get("ok") and not be.get("ui_only") and be.get("restart_required")
                      and be.get("version_before") == "0.1.0" and be.get("version_after") == "0.2.0"
                      and "adapter.py" in be.get("changed", []), str(be))
                check("after the pull the checkout is up to date again",
                      wmod._update_status().get("behind") == 0)
            finally:
                wmod._PLUGIN_DIR = orig_dir

        # ── persistence across a fresh store instance ───────────────────
        from auth import AuthStore
        from store import ChatStore
        reloaded = AuthStore(tmp / "webchat")
        check("credentials survive a reload", reloaded.check_password(USER, "smoke-test-password-2"))
        check("token verifies after reload", reloaded.verify_token(reloaded.make_token()) == USER)
        check("chat index survives a reload", any(c["id"] == chat["id"] for c in ChatStore(tmp / "webchat").list()))
        check("renamed title survives a reload", any(
            c["id"] == ren["id"] and c["title"] == "y" * 80
            for c in ChatStore(tmp / "webchat").list()))
        mode = oct(os.stat(reloaded.path).st_mode & 0o777)
        check("auth.json is 0600", mode == "0o600", mode)
    finally:
        await adapter.disconnect()

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)} → {FAILS}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
