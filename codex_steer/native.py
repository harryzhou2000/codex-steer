"""Only native argv calls. Never pass prompts through a command shell."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

from . import __version__, store


def binary(explicit=None):
    if explicit:
        exe = shutil.which(explicit) or explicit
    else:
        name = "codex.exe" if os.name == "nt" else "codex"
        managed = store.get_codex_home() / "packages/app-server-daemon/current/bin" / name
        # An OpenSSH logon can see the managed "current" junction but fail
        # even to stat through it (WinError 448). Fall back during discovery
        # only, before a queue request could have been submitted.
        try:
            if managed.is_file():
                return str(managed.absolute())
        except OSError as exc:
            if not isinstance(exc, PermissionError) and getattr(exc, "winerror", None) != 448:
                raise
        exe = shutil.which(name)
        if not exe and os.name == "nt":
            # npm's .cmd wrapper reinterprets metacharacters and newlines.
            shim = shutil.which("codex.cmd")
            if shim:
                dist = Path(shim).parent / "node_modules/@openai/codex"
                exe = next((str(p) for p in dist.glob("**/vendor/*/bin/codex.exe")), None)
    if not exe or not Path(exe).is_file():
        raise FileNotFoundError("Codex CLI unavailable. Specify --codex-bin with its executable path.")
    if os.name == "nt" and Path(exe).suffix.lower() in {".bat", ".cmd", ".ps1"}:
        raise ValueError("Use the native codex.exe to preserve multiline input.")
    return str(Path(exe).absolute())


class QueueError(RuntimeError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail or f"Codex queue exited with code {code}")


def queue(*, thread, text, resume=True, remote=None, codex_bin=None, cwd=None, timeout=60.0):
    cmd = [binary(codex_bin), "queue", "--thread", thread]
    cmd.extend(["--message=" + text] if text.startswith("-") else ["--message", text])
    if resume:
        cmd.append("--resume")
    if remote:
        cmd.extend(["--remote", remote])
    elif cwd:
        cmd.extend(["-C", cwd])
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TimeoutError(
            "Codex queue timed out. Delivery is uncertain. Check the thread before resending."
        ) from None
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode:
        raise QueueError(proc.returncode, stderr or stdout)
    # A successful queue can still report a failed resume on stderr.
    return {
        "route": "queue",
        "thread": thread,
        "status": "queued",
        "resume_requested": resume,
        "output": stdout,
        "warning": stderr,
    }


def hooks_list(codex_bin=None, timeout=10.0):
    """Ask an isolated stdio app server for hook trust without starting a turn."""
    requests = [
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "codex-steer", "version": __version__},
                "capabilities": {"experimentalApi": True},
            },
        },
        {"method": "initialized", "params": {}},
        {"id": 2, "method": "hooks/list", "params": {}},
    ]
    with subprocess.Popen(
        [binary(codex_bin), "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            for request in requests:
                proc.stdin.write((json.dumps(request) + "\n").encode())
            proc.stdin.flush()
            for line in proc.stdout:
                try:
                    reply = json.loads(line)
                except ValueError:
                    continue
                if reply.get("id") == 2:
                    if "error" in reply:
                        raise RuntimeError("Codex rejected hooks/list. Check your Codex version.")
                    return reply["result"]["data"]
            raise RuntimeError("No hooks/list response before the app server exited or timed out.")
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
