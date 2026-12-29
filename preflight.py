"""Preflight for Hermes' own ``/update`` command.

The webapp's ``/update`` path does NOT update the webchat plugin — it runs
Hermes' ``/update``, which updates the Hermes Agent harness on this host and
restarts the gateway. Before the browser hands that command to the gateway the
webapp asks this module whether the plugin will survive the new Hermes version:

1. ``hermes update --check``: is a Hermes release available, and which one
   (version + commit)?
2. Local coverage: does this plugin's ``compatibility.json`` already list that
   Hermes version as verified? → covered locally, go ahead.
3. Upstream coverage: does ``origin/main`` of the plugin repo (GitHub) list it?
   → covered by a webapp update, go ahead and update the plugin afterwards.
4. Otherwise inspect the *target Hermes source* (git archive of the selected
   commit, no checkout, no imports) with :mod:`compat_probe`:
   - nothing missing → no known breakage, the user may choose;
   - missing APIs → refuse (the webapp would break).

``check_failed`` / ``probe_error`` are honest "could not determine" outcomes
and are surfaced to the user instead of being treated as safe.
"""
from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

PLUGIN_DIR = Path(__file__).resolve().parent

_RELEASE_RE = re.compile(
    r"(?:Selected release available|selected release):\s*"
    r"(?:(?P<channel>[A-Za-z][\w.-]*)\s+)?"
    r"v(?P<version>\d+\.\d+\.\d+)\s*"
    r"\((?P<commit>[0-9a-f]{6,40})\)",
)
_UP_TO_DATE_RE = re.compile(r"Up to date with the latest release|No newer release", re.I)
_HELD_RE = re.compile(r"Holding at this build", re.I)
_VERSION_LINE_RE = re.compile(r"^version:\s*['\"]?([^'\"\s#]+)", re.M)


# ── small helpers ──────────────────────────────────────────────────────────
def _norm_version(value: Any) -> str:
    return str(value or "").strip().lstrip("vV")


def plugin_version(plugin_dir: Path = PLUGIN_DIR) -> str:
    try:
        text = (Path(plugin_dir) / "plugin.yaml").read_text(encoding="utf-8")
        m = _VERSION_LINE_RE.search(text)
        return m.group(1) if m else ""
    except OSError:
        return ""


def read_manifest(path: Path) -> Optional[Dict[str, Any]]:
    """Read compatibility.json → {"verified": [...], "minimum": "..."} or None."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    hermes = data.get("hermes")
    if not isinstance(hermes, dict):
        return None
    verified = hermes.get("verified")
    if not isinstance(verified, list):
        return None
    return {"verified": [str(v).strip() for v in verified if str(v).strip()],
            "minimum": _norm_version(hermes.get("minimum"))}


def guess_hermes_root() -> Optional[Path]:
    """Locate the Hermes checkout that owns the running gateway package."""
    mod = sys.modules.get("gateway")
    file = getattr(mod, "__file__", None)
    if file:
        return Path(file).resolve().parent.parent
    try:
        import gateway  # type: ignore

        return Path(gateway.__file__).resolve().parent.parent
    except Exception:
        return None


# ── 1. does Hermes have an update, and to what? ────────────────────────────
def check_hermes_update(hermes_root: Optional[Path] = None, timeout: int = 60) -> Dict[str, Any]:
    """Run ``hermes update --check`` and parse the verdict.

    The check only fetches and reports; it never installs. Output format follows
    ``hermes_cli/update_cmd_check.py`` (stable channels print
    ``→ Selected release available: stable v1.1.2 (d8778557d325)``).
    """
    cmd = [sys.executable, "-m", "hermes_cli.main", "update", "--check"]
    try:
        proc = subprocess.run(
            cmd, cwd=str(hermes_root) if hermes_root else None,
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "available": False,
                "error": f"hermes update --check timed out after {timeout}s", "output": ""}
    except Exception as exc:  # noqa: BLE001 - reported to the user
        return {"ok": False, "available": False,
                "error": f"could not run hermes update --check: {exc}", "output": ""}
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    m = _RELEASE_RE.search(out)
    if m:
        return {"ok": True, "available": True, "version": m.group("version"),
                "channel": m.group("channel") or "", "commit": m.group("commit"),
                "label": m.group(0).split(":", 1)[-1].strip(), "output": out[-4000:]}
    if _UP_TO_DATE_RE.search(out) or _HELD_RE.search(out):
        return {"ok": True, "available": False, "version": "", "channel": "",
                "commit": "", "label": "", "output": out[-4000:]}
    err = f"hermes update --check exited {proc.returncode} without a recognizable verdict"
    return {"ok": False, "available": False, "error": err, "output": out[-4000:]}


# ── 2/3. coverage declared by the webapp plugin repo ───────────────────────
def upstream_coverage(plugin_dir: Path = PLUGIN_DIR, timeout: int = 30) -> Optional[Dict[str, Any]]:
    """Fetch the plugin repo and read origin/main's compatibility.json + version.

    Returns None when the checkout has no git remote / fetch failed — upstream
    coverage is a convenience, never the only line of defence.
    """
    plugin_dir = Path(plugin_dir)
    if not (plugin_dir / ".git").exists():
        return None
    try:
        fetch = subprocess.run(
            ["git", "-C", str(plugin_dir), "fetch", "--quiet", "origin"],
            capture_output=True, text=True, timeout=timeout,
        )
        if fetch.returncode != 0:
            return None

        def show(rel: str) -> str:
            res = subprocess.run(
                ["git", "-C", str(plugin_dir), "show", f"origin/main:{rel}"],
                capture_output=True, text=True, timeout=10,
            )
            return res.stdout if res.returncode == 0 else ""

        manifest_raw = show("compatibility.json")
        manifest = None
        if manifest_raw:
            try:
                data = json.loads(manifest_raw)
                hermes = data.get("hermes") if isinstance(data, dict) else None
                if isinstance(hermes, dict) and isinstance(hermes.get("verified"), list):
                    manifest = {"verified": [str(v) for v in hermes["verified"]],
                                "minimum": _norm_version(hermes.get("minimum"))}
            except ValueError:
                manifest = None
        version = ""
        m = _VERSION_LINE_RE.search(show("plugin.yaml"))
        if m:
            version = m.group(1)
        return {"version": version, "manifest": manifest}
    except Exception:
        return None


# ── 4. static probe of the target Hermes source ────────────────────────────
def probe_target(hermes_root: Optional[Path], commit: str, timeout: int = 90) -> Dict[str, Any]:
    """Run compat_probe against ``commit`` inside ``hermes_root`` without checkout.

    Uses ``git archive`` into a temp dir (only the files the probe reads). The
    commit object was selected by ``hermes update --check``; if the local repo
    does not have it yet it is fetched shallowly first.
    """
    if not hermes_root:
        return {"ok": False, "error": "Hermes checkout not found", "missing": []}
    if not commit:
        return {"ok": False, "error": "no target commit reported", "missing": []}
    root = Path(hermes_root)

    def git_text(*args: str, timeout_s: int = timeout) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                              text=True, timeout=timeout_s)

    def git_bytes(*args: str, timeout_s: int = timeout) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                              timeout=timeout_s)

    def has_commit() -> bool:
        try:
            return git_text("cat-file", "-e", f"{commit}^{{commit}}", timeout_s=15).returncode == 0
        except Exception:
            return False

    if not has_commit():
        try:
            git_text("fetch", "--quiet", "--depth", "1", "origin", commit, timeout_s=60)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"could not fetch target commit: {exc}", "missing": []}
        if not has_commit():
            return {"ok": False, "error": f"target commit {commit} is not available locally",
                    "missing": []}

    try:
        from . import compat_probe as _probe  # type: ignore
    except Exception:
        import compat_probe as _probe  # type: ignore

    wanted = _probe.required_files()
    try:
        listing = git_text("ls-tree", "-r", "--name-only", commit, timeout_s=20)
        present_names = set(listing.stdout.splitlines()) if listing.returncode == 0 else set()
    except Exception:
        present_names = set()
    paths = [p for p in wanted if not present_names or p in present_names]
    if not paths:
        # The listing failed — let the probe report every missing file instead of
        # archiving an empty list (git archive with no paths exports the whole tree).
        paths = wanted

    try:
        arch = git_bytes("archive", commit, *paths)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"git archive failed: {exc}", "missing": []}
    if arch.returncode != 0:
        tail = (arch.stderr or b"").decode("utf-8", "replace").strip()[-300:]
        return {"ok": False, "error": f"git archive failed: {tail or arch.returncode}", "missing": []}

    try:
        with tempfile.TemporaryDirectory(prefix="webchat-preflight-") as td:
            tmp = Path(td)
            with tarfile.open(fileobj=io.BytesIO(arch.stdout), mode="r:") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    target = (tmp / member.name).resolve()
                    if not str(target).startswith(str(tmp.resolve()) + "/"):
                        continue  # refuse path traversal
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(member)
                    if src is not None:
                        target.write_bytes(src.read())
            result = _probe.probe_tree(tmp)
            result["commit"] = commit
            return result
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"probe failed: {exc}", "missing": []}


# ── orchestration ──────────────────────────────────────────────────────────
def run_preflight(
    plugin_dir: Optional[Path] = None,
    hermes_root: Optional[Path] = None,
    *,
    update_check: Optional[Callable[[], Dict[str, Any]]] = None,
    upstream_lookup: Optional[Callable[[Path], Optional[Dict[str, Any]]]] = None,
    probe: Optional[Callable[[Optional[Path], str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Decide whether a Hermes ``/update`` may run right now.

    Status meanings (UI contract):
      covered_local    — installed plugin already verifies the target version
      covered_upstream — origin/main of the plugin repo already verifies it
      probe_ok         — no release declares it, but the target source keeps every
                         API the plugin depends on (user may choose)
      blocked          — target source is missing required APIs: refuse
      up_to_date       — Hermes reports no newer release
      check_failed     — could not determine whether/what Hermes would install
      probe_error      — only reachable via injected probe failures (probe_target
                         folds errors into status probe_error below)
    """
    plugin_dir = Path(plugin_dir or PLUGIN_DIR)
    if hermes_root is None:
        hermes_root = guess_hermes_root()
    local = read_manifest(plugin_dir / "compatibility.json")
    base: Dict[str, Any] = {
        "plugin_version": plugin_version(plugin_dir),
        "local_verified": (local or {}).get("verified", []),
        "hermes_root": str(hermes_root) if hermes_root else "",
    }

    try:
        check = update_check() if update_check else check_hermes_update(hermes_root)
    except Exception as exc:  # noqa: BLE001
        check = {"ok": False, "available": False, "error": f"preflight crashed: {exc}"}
    base["hermes"] = check
    if not check.get("ok"):
        return {**base, "status": "check_failed",
                "message": check.get("error") or "could not check for Hermes updates"}
    if not check.get("available"):
        return {**base, "status": "up_to_date",
                "message": "Hermes reports no available update."}

    target = _norm_version(check.get("version"))
    base["target"] = target
    verified = {_norm_version(v) for v in (local or {}).get("verified", [])}
    if target and target in verified:
        return {**base, "status": "covered_local",
                "message": f"The installed webchat plugin v{base['plugin_version']} already "
                           f"verifies Hermes {target}."}

    try:
        up = upstream_lookup(plugin_dir) if upstream_lookup else upstream_coverage(plugin_dir)
    except Exception:  # noqa: BLE001
        up = None
    if isinstance(up, dict):
        base["upstream_plugin_version"] = str(up.get("version") or "")
        up_manifest = up.get("manifest") if isinstance(up.get("manifest"), dict) else None
        up_verified = {_norm_version(v) for v in (up_manifest or {}).get("verified", [])}
        base["upstream_covers"] = bool(target and target in up_verified)
        if base["upstream_covers"]:
            return {**base, "status": "covered_upstream",
                    "message": f"The webapp repo (v{base['upstream_plugin_version'] or '?'} on "
                               f"origin/main) already verifies Hermes {target}."}

    commit = str(check.get("commit") or "")
    try:
        result = probe(hermes_root, commit) if probe else probe_target(hermes_root, commit)
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": f"probe crashed: {exc}", "missing": []}
    base["probe"] = result
    if result.get("error"):
        return {**base, "status": "probe_error",
                "message": f"Could not inspect Hermes {target} source: {result['error']}"}
    if result.get("ok"):
        return {**base, "status": "probe_ok",
                "message": f"No webchat release declares Hermes {target} verified yet, but the "
                           f"static API probe found no breaking changes in the target source."}
    raw_missing = result.get("missing")
    missing = raw_missing if isinstance(raw_missing, list) and raw_missing else ["unknown incompatibility"]
    return {**base, "status": "blocked", "message":
            f"Hermes {target} removes or changes APIs the webapp depends on "
            f"({len(missing)} gap(s)). Refusing to update until the webapp supports it."}


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Preflight a Hermes /update against this webchat plugin")
    parser.add_argument("--plugin-dir", default=str(PLUGIN_DIR))
    parser.add_argument("--hermes-root", default="")
    args = parser.parse_args(argv)
    result = run_preflight(Path(args.plugin_dir), Path(args.hermes_root) if args.hermes_root else None)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
