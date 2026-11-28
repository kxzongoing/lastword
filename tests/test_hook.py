"""Tests for the SessionEnd hook: settings.json editing and the background run.

Every test uses a temp settings file; nothing here touches ~/.claude.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from lastword import cli, hook
from lastword.manifest import ArchiveError

EXE = "/opt/tools/bin/lastword"
HOME = os.path.abspath("/Users/me/.lastword")  # /Users/me/... or D:\Users\me\... on Windows


class TestSettingsEditing(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "settings.json")
        self.command = hook.hook_command(EXE, HOME)

    def write(self, data) -> None:
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data, indent=2))

    def read(self) -> dict:
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def quiet(self, fn, *args, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fn(*args, **kwargs)
        return code, out.getvalue()

    def test_install_into_missing_settings(self):
        self.assertEqual(self.quiet(hook.install, self.path, self.command)[0], 0)
        self.assertEqual(
            self.read(),
            {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": self.command, "timeout": hook.HOOK_TIMEOUT}]}]}},
        )
        if os.name == "posix":
            self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_install_keeps_everything_else_and_backs_up(self):
        theirs = {"type": "command", "command": "say goodbye"}
        original = {
            "theme": "dark",
            "cleanupPeriodDays": 365,
            "hooks": {
                "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "audit.sh"}]}],
                "SessionEnd": [{"matcher": "clear", "hooks": [theirs]}],
            },
        }
        self.write(original)
        self.quiet(hook.install, self.path, self.command)
        after = self.read()
        self.assertEqual(after["theme"], "dark")
        self.assertEqual(after["hooks"]["PreToolUse"], original["hooks"]["PreToolUse"])
        self.assertEqual(after["hooks"]["SessionEnd"][0], {"matcher": "clear", "hooks": [theirs]})
        self.assertEqual(hook.installed_commands(after), [self.command])
        with open(self.path + ".lastword-backup", encoding="utf-8") as f:
            self.assertEqual(json.load(f), original)

    def test_install_twice_changes_nothing(self):
        self.quiet(hook.install, self.path, self.command)
        with open(self.path, "rb") as f:
            first = f.read()
        code, out = self.quiet(hook.install, self.path, self.command)
        self.assertEqual(code, 0)
        self.assertIn("already installed", out)
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), first)

    def test_reinstall_with_a_new_home_replaces_the_old_entry(self):
        self.quiet(hook.install, self.path, self.command)
        moved = hook.hook_command(EXE, "/Volumes/backup/lastword")
        self.quiet(hook.install, self.path, moved)
        self.assertEqual(hook.installed_commands(self.read()), [moved])

    def test_uninstall_removes_only_ours(self):
        theirs = {"matcher": "", "hooks": [{"type": "command", "command": "say goodbye"}]}
        self.write({"hooks": {"SessionEnd": [theirs]}})
        self.quiet(hook.install, self.path, self.command)
        self.quiet(hook.uninstall, self.path)
        self.assertEqual(self.read(), {"hooks": {"SessionEnd": [theirs]}})

    def test_uninstall_leaves_no_empty_keys_behind(self):
        self.write({"theme": "dark"})
        self.quiet(hook.install, self.path, self.command)
        self.quiet(hook.uninstall, self.path)
        self.assertEqual(self.read(), {"theme": "dark"})

    def test_invalid_settings_are_left_alone(self):
        self.write('{"theme": "dark",}')
        with self.assertRaises(ArchiveError):
            hook.install(self.path, self.command)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"theme": "dark",}')

    def test_dry_run_writes_nothing(self):
        code, out = self.quiet(hook.install, self.path, self.command, dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("Dry run", out)
        self.assertFalse(os.path.exists(self.path))

    def test_recognises_its_own_entry_with_spaces_in_paths(self):
        command = hook.hook_command("/Users/me/My Tools/lastword", "/Users/me/My Archive")
        self.assertTrue(hook._is_ours({"type": "command", "command": command}))
        self.assertFalse(hook._is_ours({"type": "command", "command": "lastword archive"}))
        self.assertFalse(hook._is_ours({"type": "command", "command": "/bin/notlastword hook run"}))


class TestRun(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)

    def log(self) -> str:
        with open(os.path.join(self.home, hook.LOG_FILENAME), encoding="utf-8") as f:
            return f.read()

    def test_starts_a_detached_archive_run_and_returns(self):
        event = io.StringIO(json.dumps({"session_id": "abc", "reason": "prompt_input_exit"}))
        with mock.patch.object(hook.subprocess, "Popen") as popen:
            self.assertEqual(hook.run(self.home, stdin=event), 0)
        args, options = popen.call_args
        self.assertEqual(args[0][1:], ["-m", "lastword", "archive", "--quiet", "--home", self.home,
                                       "--wait", str(hook.BACKGROUND_LOCK_WAIT)])
        if os.name == "posix":
            self.assertTrue(options["start_new_session"])
        self.assertIn("session abc ended (prompt_input_exit)", self.log())

    def test_never_fails_the_hook(self):
        with mock.patch.object(hook.subprocess, "Popen", side_effect=OSError("no python")):
            self.assertEqual(hook.run(self.home, stdin=io.StringIO("not json")), 0)
        self.assertIn("could not start the archive run: no python", self.log())

    def test_temporary_uvx_and_pipx_environments_are_never_baked_in(self):
        uvx = "/Users/me/.cache/uv/archive-v0/hkqnCT3h/bin/lastword"
        pipx = "/Users/me/.local/pipx/.cache/0a1b2c/bin/lastword"
        self.assertTrue(hook.is_temporary(uvx))
        self.assertTrue(hook.is_temporary(pipx))
        self.assertFalse(hook.is_temporary("/Users/me/.local/bin/lastword"))
        with mock.patch.object(hook.sys, "argv", [uvx]), mock.patch.object(hook.os.path, "isfile", return_value=True):
            with mock.patch.object(hook.shutil, "which", return_value=None), self.assertRaises(ArchiveError) as caught:
                hook.lastword_executable()
            self.assertIn("uvx", str(caught.exception))
            with mock.patch.object(hook.shutil, "which", return_value="/Users/me/.local/bin/lastword"):
                self.assertEqual(hook.lastword_executable(), os.path.abspath("/Users/me/.local/bin/lastword"))

    def test_cli_install_bakes_in_the_archive_home(self):
        settings = os.path.join(self.home, "settings.json")
        with mock.patch.object(hook, "lastword_executable", return_value=EXE), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["hook", "install", "--settings", settings, "--home", HOME]), 0)
        with open(settings, encoding="utf-8") as f:
            self.assertEqual(hook.installed_commands(json.load(f)), [hook.hook_command(EXE, HOME)])


if __name__ == "__main__":
    unittest.main()
