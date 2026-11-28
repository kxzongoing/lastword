"""End-to-end and unit tests for the archive: run with `python3 -m unittest`.

Every test builds invented transcripts in a temp dir; nothing here reads or
writes ~/.claude or a real archive.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from lastword import cli, home, manifest, models, parser, projects, store
from lastword.util import sha256_file

# Native absolute paths, as Claude Code records them: /work/proj, or D:\work\proj on Windows.
CWD = os.path.abspath("/work/proj")
PROJECT = projects.encode_project_dir(CWD)


def record(sid: str, i: int, text: str, role: str = "user") -> dict:
    return {
        "type": role,
        "uuid": f"{sid}-{i}",
        "parentUuid": f"{sid}-{i - 1}" if i else None,
        "sessionId": sid,
        "timestamp": f"2026-01-01T00:{i:02d}:00.000Z",
        "cwd": CWD,
        "message": {"role": role, "content": [{"type": "text", "text": text}]},
    }


def lines(records) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "claude", "projects")
        self.home = os.path.join(self.tmp, "archive")
        os.makedirs(os.path.join(self.root, PROJECT))
        # Keep resolution away from the real ~ and the real current directory.
        # Windows finds ~ through USERPROFILE, macOS and Linux through HOME.
        userhome = os.path.join(self.tmp, "userhome")
        patcher = mock.patch.dict(os.environ, {"HOME": userhome, "USERPROFILE": userhome})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(home.HOME_ENV, None)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)

    def source(self, sid: str) -> str:
        return os.path.join(self.root, PROJECT, f"{sid}.jsonl")

    def session_dir(self, sid: str) -> str:
        return os.path.join(self.home, "sessions", PROJECT, sid)

    def write(self, sid: str, records, mode: str = "w") -> None:
        with open(self.source(sid), mode, encoding="utf-8") as f:
            f.write(lines(records))

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def archive(self, *extra: str) -> dict:
        code, out, err = self.run_cli("--home", self.home, "--root", self.root, "--json", *extra)
        stats = json.loads(out)
        stats["exit"] = code
        stats["stderr"] = err
        return stats

    def index_ids(self) -> list[str]:
        with open(os.path.join(self.home, "index", "session_index.json"), encoding="utf-8") as f:
            return sorted(e["session_id"] for e in json.load(f))

    def index_titles(self) -> dict[str, str]:
        with open(os.path.join(self.home, "index", "session_index.json"), encoding="utf-8") as f:
            return {e["session_id"]: e["title"] for e in json.load(f)}

    def load(self) -> dict:
        return manifest.load_manifest(self.home)


class TestArchiveRuns(ArchiveTestCase):
    def test_first_run_keeps_a_byte_exact_copy(self):
        self.write("s1", [record("s1", 0, "hello"), record("s1", 1, "hi", "assistant")])
        stats = self.archive()
        self.assertEqual((stats["exit"], stats["archived"], stats["rendered"], stats["total"]), (0, 1, 1, 1))
        copy = os.path.join(self.session_dir("s1"), store.SOURCE_FILENAME)
        with open(copy, "rb") as a, open(self.source("s1"), "rb") as b:
            self.assertEqual(a.read(), b.read())
        entry = self.load()["sessions"][f"{PROJECT}/s1"]
        self.assertEqual(entry["sha256"], sha256_file(copy))
        self.assertEqual(entry["render_version"], cli.RENDER_VERSION)
        self.assertFalse(os.path.exists(os.path.join(self.session_dir("s1"), "raw.json")))

    def test_unchanged_session_is_left_alone(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        stats = self.archive()
        self.assertEqual((stats["archived"], stats["unchanged"], stats["rendered"]), (0, 1, 0))

    def test_appended_session_is_resnapshotted_without_keeping_old_copies(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        self.write("s1", [record("s1", 1, "more", "assistant")], mode="a")
        stats = self.archive()
        self.assertEqual((stats["archived"], stats["rendered"]), (1, 1))
        self.assertEqual(sorted(os.listdir(self.session_dir("s1"))), ["conversation.html", "conversation.md", "source.jsonl"])

    def test_rewritten_transcript_keeps_the_earlier_copy(self):
        self.write("s1", [record("s1", 0, "original")])
        self.archive()
        before = sha256_file(os.path.join(self.session_dir("s1"), store.SOURCE_FILENAME))
        self.write("s1", [record("s1", 0, "rewritten")])
        stats = self.archive()
        self.assertIn("rewritten rather than appended", stats["stderr"])
        entry = self.load()["sessions"][f"{PROJECT}/s1"]
        kept = os.path.join(self.session_dir("s1"), entry["earlier_copies"][0])
        self.assertEqual(sha256_file(kept), before)
        self.assertEqual(self.run_cli("verify", "--home", self.home)[0], 0)

    def test_pruned_session_is_restored_from_the_archive(self):
        self.write("s1", [record("s1", 0, "keep me")])
        self.write("s2", [record("s2", 0, "still live")])
        self.archive()
        os.remove(self.source("s1"))
        shutil.rmtree(os.path.join(self.home, "index"))
        os.remove(os.path.join(self.session_dir("s1"), "conversation.html"))
        stats = self.archive()
        self.assertEqual((stats["exit"], stats["restored"], stats["total"]), (0, 1, 2))
        self.assertEqual(self.index_ids(), ["s1", "s2"])
        self.assertTrue(os.path.isfile(os.path.join(self.session_dir("s1"), "conversation.html")))

    def test_archive_with_no_live_sources_still_rebuilds_the_index(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        os.remove(self.source("s1"))
        shutil.rmtree(os.path.join(self.home, "index"))
        stats = self.archive()
        self.assertEqual((stats["found"], stats["restored"]), (0, 1))
        self.assertEqual(self.index_ids(), ["s1"])

    def test_render_version_bump_rerenders_every_session(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.write("s2", [record("s2", 0, "pruned later")])
        self.archive()
        os.remove(self.source("s2"))
        with mock.patch.object(cli, "RENDER_VERSION", cli.RENDER_VERSION + 1):
            stats = self.archive()
            self.assertEqual(stats["rendered"], 2)
            stats = self.archive()
            self.assertEqual(stats["rendered"], 0)

    def test_titles_reach_the_index_after_a_render_version_bump(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        self.write("s1", [{"type": "custom-title", "customTitle": "Renamed", "sessionId": "s1"}], mode="a")
        self.archive()
        self.assertEqual(self.index_titles(), {"s1": "Renamed"})
        with open(os.path.join(self.session_dir("s1"), "conversation.md"), encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), "# Renamed")

    def test_browser_lists_the_most_recently_active_session_first(self):
        old = [record("old", 0, "started first"), {**record("old", 1, "still going"), "timestamp": "2026-01-09T00:00:00.000Z"}]
        self.write("old", old)
        self.write("new", [{**record("new", 0, "started later"), "timestamp": "2026-01-05T00:00:00.000Z"}])
        self.archive()
        with open(os.path.join(self.home, "index.html"), encoding="utf-8") as f:
            page = f.read()
        self.assertLess(page.index('"session_id": "old"'), page.index('"session_id": "new"'))

    def test_lost_archive_copy_fails_the_run(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        os.remove(self.source("s1"))
        shutil.rmtree(self.session_dir("s1"))
        stats = self.archive()
        self.assertEqual((stats["exit"], stats["failed"]), (1, 1))

    def test_home_inside_claude_projects_is_refused(self):
        self.write("s1", [record("s1", 0, "hello")])
        code, _, err = self.run_cli("--home", os.path.join(self.root, "archive"), "--root", self.root)
        self.assertEqual(code, 1)
        self.assertIn("inside", err)

    def test_archive_home_is_private(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        if os.name == "posix":
            self.assertEqual(os.stat(self.home).st_mode & 0o777, 0o700)
            copy = os.path.join(self.session_dir("s1"), store.SOURCE_FILENAME)
            self.assertEqual(os.stat(copy).st_mode & 0o077, 0)


class TestLegacyArchives(ArchiveTestCase):
    """Archives written before 0.1.0: a flat manifest and raw.json copies."""

    def make_v0(self, sid: str, records, *, live: bool) -> None:
        os.makedirs(self.session_dir(sid))
        with open(os.path.join(self.session_dir(sid), "raw.json"), "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
        if live:
            self.write(sid, records)
            sha = sha256_file(self.source(sid))
        else:
            sha = "0" * 64
        path = os.path.join(self.home, manifest.MANIFEST_FILENAME)
        data = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        data[f"{PROJECT}/{sid}"] = {
            "sha256": sha, "size": 10, "mtime": 0.0, "source_path": self.source(sid),
            "exported_at": "2026-01-01T00:00:00Z",
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_upgrade_replaces_redundant_raw_json_and_keeps_the_rest(self):
        self.make_v0("live", [record("live", 0, "hello")], live=True)
        self.make_v0("gone", [record("gone", 0, "pruned long ago")], live=False)
        stats = self.archive()
        self.assertEqual((stats["exit"], stats["legacy_upgraded"], stats["restored"], stats["total"]), (0, 1, 1, 2))
        self.assertEqual(sorted(os.listdir(self.session_dir("live")))[-1], "source.jsonl")
        self.assertFalse(os.path.exists(os.path.join(self.session_dir("live"), "raw.json")))
        self.assertTrue(os.path.exists(os.path.join(self.session_dir("gone"), "raw.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.home, "manifest.v0.bak.json")))
        self.assertEqual(self.load()["archive_version"], manifest.ARCHIVE_VERSION)
        self.assertEqual(self.run_cli("verify", "--home", self.home)[0], 0)

    def test_raw_json_survives_when_the_transcript_no_longer_starts_with_it(self):
        self.make_v0("s1", [record("s1", 0, "the old version")], live=True)
        self.write("s1", [record("s1", 0, "a rewritten version")])
        self.archive()
        self.assertTrue(os.path.exists(os.path.join(self.session_dir("s1"), "raw.json")))

    def test_raw_json_goes_once_the_transcript_has_grown_past_it(self):
        self.make_v0("s1", [record("s1", 0, "hello")], live=True)
        self.write("s1", [record("s1", 1, "and more", "assistant")], mode="a")
        stats = self.archive()
        self.assertEqual(stats["legacy_upgraded"], 1)

    def test_cwd_holding_a_v0_archive_is_used_as_home(self):
        self.make_v0("s1", [record("s1", 0, "hello")], live=True)
        os.chdir(self.home)
        self.assertEqual(home.resolve_home(None), (os.getcwd(), "current directory"))


class TestManifest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, manifest.MANIFEST_FILENAME)

    def write(self, data) -> None:
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def test_missing_manifest_is_a_fresh_one(self):
        self.assertEqual(manifest.load_manifest(self.dir)["sessions"], {})

    def test_newer_archive_is_refused(self):
        self.write({"archive_version": manifest.ARCHIVE_VERSION + 1, "sessions": {}})
        with self.assertRaises(manifest.ArchiveTooNew):
            manifest.load_manifest(self.dir)

    def test_unreadable_manifest_is_an_error_not_an_empty_archive(self):
        self.write("{ not json")
        with self.assertRaises(manifest.ArchiveError):
            manifest.load_manifest(self.dir)

    def test_another_tools_manifest_is_rejected(self):
        self.write({"name": "my-extension", "version": "1.0", "manifest_version": 3})
        with self.assertRaises(manifest.ArchiveError):
            manifest.load_manifest(self.dir)
        self.assertFalse(home.is_archive(self.dir))

    def test_v0_backup_is_written_once(self):
        self.write({"p/s": {"sha256": "x"}})
        data = manifest.load_manifest(self.dir)
        self.assertEqual(data["sessions"]["p/s"]["render_version"], 0)
        manifest.save_manifest(self.dir, data)
        manifest.save_manifest(self.dir, data)
        with open(os.path.join(self.dir, "manifest.v0.bak.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"p/s": {"sha256": "x"}})


class TestStore(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def file(self, name: str, data: bytes) -> str:
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_is_prefix(self):
        old = self.file("a", b"line1\nline2")
        self.assertTrue(store.is_prefix(old, self.file("b", b"line1\nline2\nline3\n")))
        self.assertTrue(store.is_prefix(old, self.file("c", b"line1\nline2")))
        self.assertFalse(store.is_prefix(old, self.file("d", b"line1\nLINE2\n")))
        self.assertFalse(store.is_prefix(old, self.file("e", b"line1")))

    def test_partial_last_line_counts_as_appended(self):
        src = self.file("live.jsonl", b'{"a": 1}\n{"b": ')
        session = os.path.join(self.dir, "session")
        store.snapshot_source(src, session)
        self.file("live.jsonl", b'{"a": 1}\n{"b": 2}\n')
        snap = store.snapshot_source(src, session)
        self.assertIsNone(snap.preserved)
        self.assertEqual(os.listdir(session), ["source.jsonl"])


class TestLock(unittest.TestCase):
    def test_second_holder_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            with home.archive_lock(d):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(home.ArchiveBusy):
                        with home.archive_lock(d, wait=0.3):
                            pass
            with home.archive_lock(d, wait=0):
                pass  # released on exit


class TestCommands(ArchiveTestCase):
    def test_default_command_and_legacy_output_flag(self):
        self.write("s1", [record("s1", 0, "hello")])
        code, out, _ = self.run_cli("--output", self.home, "--root", self.root)
        self.assertEqual(code, 0)
        self.assertIn("Total sessions in index: 1", out)

    def test_unknown_command_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            cli.main(["verfy"])
        self.assertEqual(caught.exception.code, 2)

    def test_home_resolution_order(self):
        default = os.path.join(self.tmp, "userhome", ".lastword")
        self.assertEqual(home.resolve_home(None), (default, "default"))
        with mock.patch.dict(os.environ, {home.HOME_ENV: self.home}):
            self.assertEqual(home.resolve_home(None), (self.home, home.HOME_ENV))
            elsewhere = os.path.abspath("/elsewhere")
            self.assertEqual(home.resolve_home(elsewhere), (elsewhere, "--home"))

    def test_foreign_manifest_in_cwd_is_ignored(self):
        with open(os.path.join(self.tmp, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "chrome-extension", "manifest_version": 3}, f)
        self.assertEqual(home.resolve_home(None)[1], "default")

    def test_verify_catches_a_damaged_copy(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        os.remove(self.source("s1"))
        with open(os.path.join(self.session_dir("s1"), store.SOURCE_FILENAME), "ab") as f:
            f.write(b"tampered\n")
        code, _, err = self.run_cli("verify", "--home", self.home)
        self.assertEqual(code, 1)
        self.assertIn("checksum mismatch", err)

    def test_migrate_copies_and_verifies_leaving_the_original(self):
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        new_home = os.path.join(self.tmp, "new-home")
        code, out, err = self.run_cli("migrate", "--from", self.home, "--home", new_home)
        self.assertEqual(code, 0, err)
        self.assertTrue(home.is_archive(self.home))
        for rel in ("manifest.json", os.path.join("sessions", PROJECT, "s1", "source.jsonl")):
            self.assertEqual(sha256_file(os.path.join(self.home, rel)), sha256_file(os.path.join(new_home, rel)))
        self.assertEqual(self.run_cli("verify", "--home", new_home)[0], 0)
        code, _, err = self.run_cli("migrate", "--from", self.home, "--home", new_home)
        self.assertEqual(code, 1)
        self.assertIn("refusing to merge", err)

    def test_move_project_carries_the_archive(self):
        renamed = os.path.abspath("/work/renamed")
        self.write("s1", [record("s1", 0, "hello")])
        self.archive()
        code, _, err = self.run_cli(
            "move-project", "--home", self.home, "--root", self.root, "--archive-only", CWD, renamed,
        )
        self.assertEqual(code, 0, err)
        os.remove(self.source("s1"))  # only the archive knows it now
        stats = self.archive()
        self.assertEqual((stats["exit"], stats["restored"]), (0, 1))
        with open(os.path.join(self.home, "index", "session_index.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)[0]["project_cwd"], renamed)


class TestProjects(unittest.TestCase):
    def test_aliases_follow_paths_under_the_project_with_either_separator(self):
        aliases = {"/work/old": "/work/new", "C:\\work\\old": "C:\\work\\new"}
        self.assertEqual(projects.resolve_path("/work/old", aliases), "/work/new")
        self.assertEqual(projects.resolve_path("/work/old/src", aliases), "/work/new/src")
        self.assertEqual(projects.resolve_path("C:\\work\\old\\src", aliases), "C:\\work\\new\\src")
        self.assertEqual(projects.resolve_path("/work/older", aliases), "/work/older")

    def test_checking_a_running_process_leaves_it_running(self):
        # On Windows os.kill(pid, 0) terminates the process; the check must not.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertTrue(projects._pid_alive(child.pid))
        self.assertTrue(projects._pid_alive(child.pid))
        self.assertIsNone(child.poll(), "checking the process ended it")

    def test_an_exited_process_is_not_running(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertFalse(projects._pid_alive(child.pid))
        self.assertTrue(projects._pid_alive(os.getpid()))


def title_of(records) -> str:
    """The title of a session parsed from `records`, without touching disk."""
    return parser._build_session(models.Session("s1", PROJECT, ""), records).title


def command(name: str, args: str = "") -> str:
    return (
        f"<command-name>{name}</command-name>\n<command-message>{name.lstrip('/')}</command-message>\n"
        f"<command-args>{args}</command-args>"
    )


class TestSessionTitles(unittest.TestCase):
    def test_a_rename_beats_the_ai_title_claude_code_keeps_rewriting(self):
        records = [
            {"type": "ai-title", "aiTitle": "Generated"},
            {"type": "custom-title", "customTitle": "First rename"},
            {"type": "custom-title", "customTitle": "Mine"},
            {"type": "ai-title", "aiTitle": "Generated again"},
            record("s1", 0, "hello"),
        ]
        self.assertEqual(title_of(records), "Mine")

    def test_agent_name_then_ai_title(self):
        self.assertEqual(title_of([{"type": "agent-name", "agentName": "Agent"}, {"type": "ai-title", "aiTitle": "AI"}]), "Agent")
        self.assertEqual(title_of([{"type": "ai-title", "aiTitle": "AI"}, record("s1", 0, "hello")]), "AI")

    def test_untitled_session_is_named_by_its_first_typed_prompt(self):
        opened = "<ide_opened_file>The user opened /x.py</ide_opened_file>"
        meta = {**record("s1", 0, "Caveat: generated by local commands"), "isMeta": True}
        records = [meta, record("s1", 1, f"{opened}\n  Fix the   login\nbug  ")]
        self.assertEqual(title_of(records), "Fix the login bug")

    def test_long_prompt_is_cut_at_a_word(self):
        title = title_of([record("s1", 0, "word " * 40)])
        self.assertTrue(title.endswith("word…"))
        self.assertLessEqual(len(title), models.PROMPT_TITLE_LIMIT + 1)

    def test_builtin_commands_and_their_settings_are_skipped(self):
        records = [record("s1", 0, command("/model", "opus")), record("s1", 1, command("/clear")), record("s1", 2, "Plan the release")]
        self.assertEqual(title_of(records), "Plan the release")

    def test_a_skill_command_names_the_session_by_its_arguments(self):
        records = [record("s1", 0, command("/model", "opus")), record("s1", 1, command("/review", "fix auth bug"))]
        self.assertEqual(title_of(records), "review: fix auth bug")

    def test_a_lone_command_beats_the_session_id(self):
        self.assertEqual(title_of([record("s1", 0, command("/init")), record("s1", 1, "", "assistant")]), "/init")
        self.assertEqual(title_of([]), "s1")

    def test_a_subagent_transcript_is_tagged(self):
        task = {**record("s1", 0, "Research the API"), "isSidechain": True}
        self.assertEqual(title_of([task]), "Subagent: Research the API")
        self.assertEqual(title_of([record("s1", 0, "Main"), {**record("s1", 1, "Side"), "isSidechain": True}]), "Main")

    def test_tool_output_never_names_a_session(self):
        result = record("s1", 0, "")
        result["message"]["content"] = [{"type": "tool_result", "tool_use_id": "t", "content": "secret output"}]
        self.assertEqual(title_of([result]), "s1")


if __name__ == "__main__":
    unittest.main()
