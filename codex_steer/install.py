"""Install a stable per-user command, hook entries and the optional usage skill."""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import stat
import sys
import tempfile
import time
import zipfile
from importlib import resources
from io import BytesIO
from pathlib import Path

from . import __version__, native, store
from .hook import EVENTS

TRUST_GUIDE = (
    "Review the five codex-steer commands in Codex Desktop (Settings → Hooks) or Codex CLI (/hooks). "
    "Enable and trust them, reopen the target session, then run codex-steer doctor. "
    "Changed commands can require a new review."
)
SKILL_FILES = ("SKILL.md", "agents/openai.yaml")
RUNTIME = f"codex-steer-{__version__}.runtime"
MODULES = ("__init__", "__main__", "cli", "store", "delivery", "native", "hook", "install", "liveness")


def skill_files():
    root = resources.files("codex_steer").joinpath("skills", "codex-steer")
    return {name: root.joinpath(*name.split("/")).read_bytes() for name in SKILL_FILES}


def zipapp(header=b"#!/usr/bin/env python3\n") -> bytes:
    out = BytesIO(header)
    out.seek(0, 2)
    files = {"__main__.py": b"from codex_steer.cli import main\nraise SystemExit(main())\n"}
    root = resources.files("codex_steer")
    for name in MODULES:
        files[f"codex_steer/{name}.py"] = root.joinpath(f"{name}.py").read_bytes()
    for name, content in skill_files().items():
        files["codex_steer/skills/codex-steer/" + name] = content
    with zipfile.ZipFile(out, "w") as archive:
        for name, content in files.items():
            archive.writestr(zipfile.ZipInfo(name), content, compress_type=zipfile.ZIP_DEFLATED)
    return out.getvalue()


def atomic_write(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == data:
        return False
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return True


def _win_launcher(python):
    # Installed Python distributions commonly ship pip's standard console
    # launcher. Without it, the .pyz command still works on a minimal Python.
    try:
        suffix = (
            "64-arm" if platform.machine().lower() == "arm64" else "64" if sys.maxsize > 2**32 else "32"
        )
        stub = resources.files("pip._vendor.distlib").joinpath("t" + suffix + ".exe").read_bytes()
    except (ImportError, FileNotFoundError):
        return None
    return stub + f'#!"{python}" -I\n'.encode() + zipapp(b"")


def install_command(home, python=None):
    directory = home / "bin"
    if getattr(sys, "frozen", False):
        source = Path(sys.executable)
        target = directory / ("codex-steer.exe" if os.name == "nt" else "codex-steer")
        # The runtime stays unpacked between hooks. Use a versioned sibling
        # directory so an upgrade can finish before swapping the command.
        runtime = source.parent / RUNTIME
        if not runtime.is_dir():
            raise FileNotFoundError("Extract the full Windows ZIP before running install.")
        if runtime.resolve() != (directory / RUNTIME).resolve():
            for item in runtime.rglob("*"):
                if item.is_file() and not item.is_symlink() and "__pycache__" not in item.parts:
                    atomic_write(directory / RUNTIME / item.relative_to(runtime), item.read_bytes())
        data = source.read_bytes()
        command = [str(target)]
    elif os.name == "nt":
        interpreter = str(Path(python or sys.executable).absolute())
        data = _win_launcher(interpreter)
        if data:
            target = directory / "codex-steer.exe"
            command = [str(target)]
        else:
            target = directory / "codex-steer.pyz"
            data = zipapp()
            command = [interpreter, "-I", str(target)]
    else:
        target = directory / "codex-steer"
        data = zipapp()
        command = [str(target)] if not python else [python, "-I", str(target)]
    changed = atomic_write(target, data, 0o700)
    if os.name != "nt" and not os.access(target, os.X_OK):
        target.chmod(0o700)
    return command, changed


def powershell(argv):
    # Single-quoted literals disable interpolation of $(), dollar signs and backticks.
    return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)


def commands(argv, windows=None):
    windows = os.name == "nt" if windows is None else windows
    posix = ["codex-steer"] if windows else argv
    win = argv if windows else ["codex-steer.exe"]
    return shlex.join([*posix, "hook"]), powershell([*win, "hook"])


def marker(event):
    return f"codex-steer ({event})"


def ours(item, event):
    if (
        not isinstance(item, dict)
        or item.get("type") != "command"
        or item.get("statusMessage") != marker(event)
    ):
        return False
    return any(
        re.search(
            r"(?:^|[\\/\s'\"])(?:codex-steer(?:\.exe|\.pyz)?['\"]?\s+['\"]?hook|steer_hook\.py)['\"]?\s*$",
            str(item.get(name, "")),
            re.I,
        )
        for name in ("command", "commandWindows")
    )


def matcher(event):
    return ".*" if event in ("PreToolUse", "PostToolUse") else None


def update_document(doc, cmd, timeout=15):
    """Only remove our individual handlers. Mixed groups retain their siblings."""
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks", {}), dict):
        raise ValueError("Expected hooks.json to contain an object with a hooks map.")
    hooks = doc.setdefault("hooks", {}) if cmd else doc.get("hooks", {})
    for event in EVENTS:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"Invalid hooks.json group for {event}")
        kept = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError(f"Invalid hooks.json handlers for {event}")
            entries = group["hooks"]
            remaining = [item for item in entries if not ours(item, event)]
            if remaining or not entries:
                kept.append(dict(group, hooks=remaining))
        if cmd:
            group = {
                "hooks": [
                    {
                        "type": "command",
                        "command": cmd[0],
                        "commandWindows": cmd[1],
                        "timeout": timeout,
                        "statusMessage": marker(event),
                    }
                ]
            }
            if matcher(event):
                group["matcher"] = matcher(event)
            kept.append(group)
        if kept or event in hooks and not groups:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    return doc


def read_document(path):
    raw = path.read_bytes() if path.exists() else None
    doc = json.loads(raw.decode("utf-8-sig")) if raw is not None else {}
    return raw, doc


def configure(*, remove=False, timeout=15, python=None, skill=False, bin_only=False):
    home = store.get_codex_home()
    path = home / "hooks.json"
    raw, doc = (None, {}) if bin_only else read_document(path)
    if not bin_only:
        # Validate before touching existing installed files.
        update_document(json.loads(json.dumps(doc)), None)
    result = {"config": str(path), "changed": False}
    cmd = None
    if not remove:
        argv, changed = install_command(home, python)
        result.update(argv=argv, binary_changed=changed)
        cmd = commands(argv)
        if skill:
            destination = home / "skills/codex-steer"
            for name, data in skill_files().items():
                atomic_write(destination / name, data)
            result["skill"] = str(destination)
    if bin_only:
        return result
    before = json.dumps(doc, sort_keys=True)
    update_document(doc, cmd, timeout)
    if before != json.dumps(doc, sort_keys=True):
        if (path.read_bytes() if path.exists() else None) != raw:
            raise RuntimeError("hooks.json changed during installation. Please rerun.")
        mode = 0o600
        if raw is not None:
            backup = path.with_name(f"hooks.json.bak.{time.time_ns()}")
            atomic_write(backup, raw)
            result["backup"] = str(backup)
            mode = stat.S_IMODE(path.stat().st_mode)
        result["changed"] = atomic_write(path, (json.dumps(doc, indent=2) + "\n").encode(), mode)
    result["hooks"] = "removed" if remove else "configured"
    if not remove:
        result.update(trust="unchecked", next_step=TRUST_GUIDE)
    return result


def inspect_hooks(check_rpc=False, codex_bin=None):
    home = store.get_codex_home()
    path = home / "hooks.json"
    _, doc = read_document(path)
    update_document(json.loads(json.dumps(doc)), None)  # validate without editing
    hooks = doc.get("hooks", {})
    names = ["codex-steer.exe", "codex-steer.pyz"] if os.name == "nt" else ["codex-steer"]
    programs = [home / "bin" / name for name in names if (home / "bin" / name).is_file()]
    commands_by_event = {}
    details = {}
    for event in EVENTS:
        found = [(g, h) for g in hooks.get(event, []) for h in g["hooks"] if ours(h, event)]
        status = "missing"
        if len(found) > 1:
            status = "duplicate"
        elif found:
            group, item = found[0]
            status = "configured" if group.get("matcher") == matcher(event) else "wrong matcher"
            effective = item.get("commandWindows") if os.name == "nt" else item.get("command")
            commands_by_event[event] = effective
            if not effective or not any(
                str(program) in effective
                or str(program).replace("'", "''") in effective
                or shlex.quote(str(program)) in effective
                for program in programs
            ):
                status = "missing command"
            if "steer_hook.py" in str(item):
                status = "prototype"
        details[event] = {"config": status, "trust": "unchecked"}
    result = {
        "version": __version__,
        "home": str(home),
        "config": str(path),
        "commands": [str(p) for p in programs],
        "hooks": details,
        "ready": None,
        "next_step": TRUST_GUIDE,
    }
    if check_rpc:
        entries = native.hooks_list(codex_bin)
        for event, status in details.items():
            matches = [
                h
                for e in entries
                for h in e.get("hooks", [])
                if h.get("eventName", "").lower() == event.lower()
                and h.get("source", "user") == "user"
                and h.get("statusMessage") == marker(event)
                and h.get("command") == commands_by_event.get(event)
                and h.get("matcher") == matcher(event)
            ]
            status["trust"] = (
                matches[0].get("trustStatus", "unknown") if len(matches) == 1 else "unavailable"
            )
            status["enabled"] = len(matches) == 1 and matches[0].get("enabled") is True
        result["ready"] = all(
            r["config"] == "configured" and r["trust"] == "trusted" and r["enabled"]
            for r in details.values()
        ) and not any(e.get("errors") for e in entries)
        if result["ready"]:
            result.pop("next_step")
        elif any(r["config"] != "configured" for r in details.values()):
            result["next_step"] = "Run codex-steer install. " + TRUST_GUIDE
    return result
