import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from codex_steer import install, native, store
from codex_steer.hook import EVENTS


class Installation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "Home & O'Brien $data"
        self.home.mkdir()
        self.config = self.home / "hooks.json"
        env = patch.dict(os.environ, CODEX_HOME=str(self.home), CODEX_STEER_DIR=str(self.home / "steer"))
        env.start()
        self.addCleanup(env.stop)

    def test_ssh_inaccessible_managed_binary_uses_native_path_before_launch(self):
        blocked = OSError("untrusted mount point")
        blocked.winerror = 448
        with (
            patch.object(Path, "is_file", side_effect=[blocked, True]),
            patch.object(shutil, "which", return_value=sys.executable),
        ):
            self.assertEqual(str(Path(sys.executable).absolute()), native.binary())
        with (
            patch.object(Path, "is_file", side_effect=blocked),
            patch.object(shutil, "which", return_value=None),
        ):
            with self.assertRaises(OSError) as error:
                native.binary("explicit.exe")
            self.assertIs(blocked, error.exception)

    @unittest.skipUnless(os.name == "nt", "Windows npm layout")
    def test_windows_ssh_uses_npm_native_exe_without_executing_cmd(self):
        shim = self.home / "codex.cmd"
        binary = (
            self.home
            / "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe"
        )
        binary.parent.mkdir(parents=True)
        binary.touch()
        with (
            patch.object(Path, "is_file", side_effect=[PermissionError(), True]),
            patch.object(shutil, "which", side_effect=[None, str(shim)]),
        ):
            self.assertEqual(str(binary), native.binary())

    def test_install_legacy_mixed_entries_backup_idempotent_uninstall(self):
        keep = {"type": "command", "command": "echo codex-steer", "statusMessage": "other"}
        other = {"type": "command", "command": "python steer_hook.py", "statusMessage": "unrelated"}
        legacy = {
            "type": "command",
            "commandWindows": "python D:\\old\\codex-steer\\steer_hook.py",
            "statusMessage": "codex-steer (PreToolUse)",
        }
        group = {"matcher": "exec", "hooks": [keep, legacy, other]}
        doc = {"custom": "kept", "hooks": {"PreToolUse": [group], "OtherEvent": [{"hooks": [keep]}]}}
        raw = json.dumps(doc).encode("utf-8-sig")
        self.config.write_bytes(raw)
        result = install.configure(skill=True)
        self.assertEqual(raw, Path(result["backup"]).read_bytes())
        self.assertTrue(Path(result["skill"], "SKILL.md").is_file())
        configured = json.loads(self.config.read_bytes())
        self.assertEqual("kept", configured["custom"])
        self.assertEqual([keep, other], configured["hooks"]["PreToolUse"][0]["hooks"])
        for event in EVENTS:
            group = configured["hooks"][event][-1]
            self.assertEqual(".*" if "ToolUse" in event else None, group.get("matcher"))
            cmd = group["hooks"][0]
            self.assertTrue(cmd["commandWindows"].startswith("& '"))
            self.assertNotIn("steer_hook.py", str(cmd))
            self.assertTrue(install.ours(cmd, event))
            self.assertEqual(15, cmd["timeout"])
        self.assertFalse(install.configure(skill=True)["changed"])
        self.assertTrue(install.configure(remove=True)["changed"])
        self.assertFalse(install.configure(remove=True)["changed"])
        doc["hooks"]["PreToolUse"][0]["hooks"].remove(legacy)
        self.assertEqual(doc, json.loads(self.config.read_bytes()))

    def test_invalid_config_left_untouched(self):
        for data in (b"not-json", b'{"hooks": []}', b'{"hooks":{"Stop":"bad"}}'):
            self.config.write_bytes(data)
            with self.assertRaises(ValueError):
                install.configure()
            self.assertEqual(data, self.config.read_bytes())
            self.assertFalse((self.home / "bin").exists())

    def test_installation_does_not_imply_trust(self):
        install.configure()
        self.assertIsNone(install.inspect_hooks()["ready"])
        configured = json.loads(self.config.read_bytes())["hooks"]
        command_key = "commandWindows" if os.name == "nt" else "command"
        reported = [
            {
                "eventName": event[0].lower() + event[1:],
                "matcher": install.matcher(event),
                "command": configured[event][0]["hooks"][0][command_key],
                "statusMessage": install.marker(event),
                "enabled": True,
                "trustStatus": "trusted",
            }
            for event in EVENTS
        ]
        with patch.object(install.native, "hooks_list", return_value=[{"hooks": reported}]):
            self.assertTrue(install.inspect_hooks(True)["ready"])
            with patch.dict(reported[0], command="another program"):
                self.assertFalse(install.inspect_hooks(True)["ready"])
            reported[2]["trustStatus"] = "untrusted"
            result = install.inspect_hooks(True)
            self.assertFalse(result["ready"])
            self.assertIn("/hooks", result["next_step"])
            reported[2].update(enabled=False, trustStatus="trusted")
            self.assertFalse(install.inspect_hooks(True)["ready"])
            reported.pop()
            self.assertFalse(install.inspect_hooks(True)["ready"])

    def test_posix_and_powershell_quoting(self):
        import shlex

        path = "/Users/O'Brien/tmp & $var/codex-steer"
        self.assertEqual([path, "hook"], shlex.split(install.commands([path], windows=False)[0]))
        self.assertEqual(
            "& '/Users/O''Brien/tmp & $var/codex-steer' 'hook'",
            install.commands([path], windows=True)[1],
        )

    def test_installed_hook_in_another_directory(self):
        result = install.configure(skill=True)
        self.assertTrue(Path(result["argv"][-1]).is_relative_to(self.home / "bin"))
        doc = json.loads(self.config.read_bytes())
        hook = doc["hooks"]["UserPromptSubmit"][0]["hooks"][0]
        if os.name == "nt":
            command = [
                shutil.which("powershell.exe") or "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                hook["commandWindows"],
            ]
        else:
            command = ["/bin/sh", "-c", hook["command"]]
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "abc", "turn_id": "t"}
        proc = subprocess.run(
            command, input=json.dumps(payload).encode(), cwd=self.home, capture_output=True, timeout=15
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual({}, json.loads(proc.stdout))
        db = store.connect()
        self.addCleanup(db.close)
        self.assertEqual("t", store.session(db, "abc")["last_turn_id"])
        self.assertEqual("UserPromptSubmit", store.session(db, "abc")["last_event"])

    def test_zipapp_can_install_without_a_checkout(self):
        program = self.home / "app.pyz"
        program.write_bytes(install.zipapp())
        self.assertIn(
            "codex_steer/skills/codex-steer/SKILL.md",
            zipfile.ZipFile(io.BytesIO(program.read_bytes())).namelist(),
        )
        install_result = subprocess.run(
            [sys.executable, "-I", program, "install", "--skill", "--json"],
            cwd=self.home,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(0, install_result.returncode, install_result.stderr)
        command = json.loads(install_result.stdout)["argv"]
        program.unlink()
        result = subprocess.run(
            [*command, "status", "--json"], cwd=self.home, capture_output=True, timeout=15
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(str(self.home), json.loads(result.stdout)["home"])
