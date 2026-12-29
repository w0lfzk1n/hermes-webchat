"""Static compatibility probe for a Hermes Agent source tree.

Answers one question without importing Hermes or installing its dependencies:
*does this Hermes checkout still expose the API surface the webchat plugin
imports and hooks into?*

Pure ``ast`` over the files, so it works on an un-checked-out git archive of a
target commit (used by the ``/update`` preflight). It is deliberately
conservative: a requirement fails when the module, class, function, field,
method or keyword argument the plugin relies on cannot be found statically.

Run standalone::

    python compat_probe.py /path/to/hermes-checkout

Exit code 0 = surface intact, 1 = missing pieces (printed as JSON).
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

# Every requirement is checked against the first existing candidate file. The list
# mirrors what adapter.py imports at module load and calls at runtime, plus the
# platform-registration contract (ctx.register_platform -> PlatformEntry).
REQUIREMENTS: List[Dict[str, Any]] = [
    {
        "what": "gateway.config (Platform, PlatformConfig)",
        "files": ["gateway/config.py"],
        "classes": ["Platform", "PlatformConfig"],
    },
    {
        "what": "gateway.platforms.base",
        "files": ["gateway/platforms/base.py"],
        "classes": ["BasePlatformAdapter", "SendResult"],
        "functions": ["get_inbound_media_max_bytes", "cache_media_bytes_async"],
        "methods": {
            "BasePlatformAdapter": [
                "connect", "disconnect", "set_status_text", "send", "edit_message",
                "send_typing", "stop_typing", "send_image_file", "send_document",
                "get_chat_info", "supports_exec_approval_buttons",
                "_send_exec_approval_prompt", "send_clarify", "send_slash_confirm",
            ],
        },
    },
    {
        "what": "gateway.platforms.event (MessageEvent, MessageType)",
        "files": ["gateway/platforms/event.py"],
        "classes": ["MessageEvent", "MessageType"],
        "enum_members": {"MessageType": ["TEXT", "PHOTO", "VIDEO", "AUDIO", "DOCUMENT"]},
    },
    {
        "what": "approval gate (resolve_gateway_approval_card, observe_gateway_settle, list_gateway_approvals)",
        "files": ["approval/gate.py", "tools/approval.py"],
        "functions": ["resolve_gateway_approval_card", "observe_gateway_settle",
                      "list_gateway_approvals"],
    },
    {
        "what": "clarify gateway (resolve_gateway_clarify)",
        "files": ["approval/clarify_gateway.py", "tools/clarify_gateway.py"],
        "functions": ["resolve_gateway_clarify"],
    },
    {
        "what": "slash_confirm (resolve)",
        "files": ["approval/slash_confirm.py", "tools/slash_confirm.py"],
        "functions": ["resolve"],
    },
    {
        "what": "hermes_constants (get_hermes_home)",
        "files": ["hermes_constants.py"],
        "functions": ["get_hermes_home"],
    },
    {
        "what": "plugin context (PluginContext.register_platform accepts the plugin's kwargs)",
        "files": ["hermes_cli/plugins_context.py"],
        "methods": {"PluginContext": ["register_platform"]},
        "call_kwargs": {
            "PluginContext.register_platform": [
                "name", "label", "adapter_factory", "check_fn", "validate_config",
                "is_connected", "allowed_users_env", "allow_all_env",
                "max_message_length", "platform_hint", "emoji", "standalone_sender_fn",
            ],
        },
    },
    {
        "what": "gateway.platform_registry (PlatformEntry fields)",
        "files": ["gateway/platform_registry.py"],
        "classes": ["PlatformEntry"],
        "fields": {
            "PlatformEntry": [
                "name", "label", "adapter_factory", "check_fn", "validate_config",
                "is_connected", "allowed_users_env", "allow_all_env",
                "max_message_length", "emoji", "platform_hint", "standalone_sender_fn",
                "source", "plugin_name",
            ],
        },
    },
]


def required_files() -> List[str]:
    """Every candidate file path the probe may read (for ``git archive``)."""
    seen: List[str] = []
    for req in REQUIREMENTS:
        for f in req["files"]:
            if f not in seen:
                seen.append(f)
    return seen


def _parse(path: Path) -> Optional[ast.Module]:
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except (OSError, SyntaxError):
        return None


class _ModuleInfo:
    """Top-level names, classes (methods/fields/enum members) and function signatures."""

    def __init__(self, tree: ast.Module) -> None:
        self.functions: Set[str] = set()
        self.classes: Dict[str, "ast.ClassDef"] = {}
        self.function_nodes: Dict[str, ast.AST] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions.add(node.name)
                self.function_nodes[node.name] = node
            elif isinstance(node, ast.ClassDef):
                self.classes[node.name] = node
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        # module-level constants are not part of the contract; ignore
                        pass

    def has_function(self, name: str) -> bool:
        return name in self.functions

    def class_methods(self, cls: str) -> Set[str]:
        node = self.classes.get(cls)
        if node is None:
            return set()
        out: Set[str] = set()
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.add(item.name)
        return out

    def class_fields(self, cls: str) -> Set[str]:
        """Annotated class-body assignments (dataclass fields)."""
        node = self.classes.get(cls)
        if node is None:
            return set()
        out: Set[str] = set()
        for item in node.body:
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                out.add(item.target.id)
            elif isinstance(item, ast.Assign):
                for tgt in item.targets:
                    if isinstance(tgt, ast.Name):
                        out.add(tgt.id)
        return out

    def class_members(self, cls: str) -> Set[str]:
        """Plain name assignments inside a class body (enum members / class attrs)."""
        node = self.classes.get(cls)
        if node is None:
            return set()
        out: Set[str] = set()
        for item in node.body:
            if isinstance(item, ast.Assign):
                for tgt in item.targets:
                    if isinstance(tgt, ast.Name):
                        out.add(tgt.id)
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                out.add(item.target.id)
        return out


def _function_accepts(node: Optional[ast.FunctionDef | ast.AsyncFunctionDef],
                      kwargs: Iterable[str]) -> List[str]:
    """Names from ``kwargs`` that the function cannot accept (empty = all accepted)."""
    if node is None:
        return ["<function missing>"]
    args = node.args
    if args.kwarg is not None:
        return []  # **kwargs swallows everything
    accepted = {a.arg for a in list(args.args) + list(args.kwonlyargs)}
    return [k for k in kwargs if k not in accepted]


def _check_file(path: Path, req: Dict[str, Any]) -> List[str]:
    """Missing pieces of ``req`` in one candidate file (empty = satisfies it)."""
    what = req["what"]
    missing: List[str] = []
    tree = _parse(path)
    if tree is None:
        return [f"{what}: {path.name} could not be parsed"]
    info = _ModuleInfo(tree)

    for cls in req.get("classes", []):
        if cls not in info.classes:
            missing.append(f"{what}: class {cls} is gone ({path.name})")
    for fn in req.get("functions", []):
        if not info.has_function(fn):
            missing.append(f"{what}: function {fn}() is gone ({path.name})")
    for cls, methods in req.get("methods", {}).items():
        if cls not in info.classes:
            missing.append(f"{what}: class {cls} is gone ({path.name})")
            continue
        have = info.class_methods(cls)
        for method in methods:
            if method not in have:
                missing.append(f"{what}: {cls}.{method}() is gone ({path.name})")
    for cls, members in req.get("enum_members", {}).items():
        if cls not in info.classes:
            missing.append(f"{what}: class {cls} is gone ({path.name})")
            continue
        have = info.class_members(cls)
        for member in members:
            if member not in have:
                missing.append(f"{what}: {cls}.{member} is gone ({path.name})")
    for cls, fields in req.get("fields", {}).items():
        if cls not in info.classes:
            missing.append(f"{what}: class {cls} is gone ({path.name})")
            continue
        have = info.class_fields(cls)
        for field in fields:
            if field not in have:
                missing.append(f"{what}: {cls}.{field} field is gone ({path.name})")
    for qual, kwargs in req.get("call_kwargs", {}).items():
        cls, _, method = qual.partition(".")
        if cls not in info.classes:
            missing.append(f"{what}: class {cls} is gone ({path.name})")
            continue
        node = None
        for item in info.classes[cls].body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == method:
                node = item
                break
        if node is None:
            missing.append(f"{what}: {cls}.{method}() is gone ({path.name})")
            continue
        for bad in _function_accepts(node, kwargs):
            missing.append(f"{what}: {cls}.{method}() no longer accepts '{bad}' ({path.name})")
    return missing


def probe_tree(root: Path) -> Dict[str, Any]:
    """Check ``root`` (a Hermes source tree) for the required API surface."""
    root = Path(root)
    missing: List[str] = []
    files_checked = 0
    for req in REQUIREMENTS:
        # A module may be provided under more than one path (new layout, old shim).
        # Any candidate that satisfies the whole requirement is fine; otherwise report
        # the candidate with the fewest missing pieces.
        candidates = [root / rel for rel in req["files"] if (root / rel).is_file()]
        if not candidates:
            missing.append(f"{req['what']}: file not found (looked for {', '.join(req['files'])})")
            continue
        files_checked += 1
        best: Optional[List[str]] = None
        for path in candidates:
            gaps = _check_file(path, req)
            if not gaps:
                best = []
                break
            if best is None or len(gaps) < len(best):
                best = gaps
        missing.extend(best or [])
    return {"ok": not missing, "missing": missing, "requirements": len(REQUIREMENTS),
            "files_checked": files_checked}


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print("usage: compat_probe.py <hermes-source-root>", file=sys.stderr)
        return 2
    result = probe_tree(Path(argv[0]))
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
