"""Archive Claude Code session transcripts into a browsable, searchable export.

Scans a `~/.claude/projects` tree, keeps a byte-exact copy of every session
transcript, reconstructs each conversation in chronological order, and writes
into the archive home (see `lastword where`):

  sessions/<project>/<session_id>/source.jsonl       byte-exact transcript (archive of record)
  sessions/<project>/<session_id>/conversation.md    beautiful markdown
  sessions/<project>/<session_id>/conversation.html  beautiful html
  index.html                                         session browser
  index/session_index.{json,md}                      session index
  index/search_index.json + index/search.html         search index (browsable)
  extracts/tool_invocations.{json,md}
  extracts/file_modifications.{json,md}
  extracts/bash_commands.{json,md}
  extracts/architectural_decisions.{json,md}
  timeline/timeline.{json,md}

Incremental by default: a session whose source `.jsonl` is unchanged since
the last run (tracked via sha256 in manifest.json) is left alone. A changed
session gets a fresh snapshot and re-rendered pages. Pages rendered by an
older lastword are re-rendered once after an upgrade. Pass --force to
re-render every session's pages regardless.

The archive is append-only. Claude Code prunes `~/.claude/projects` after
`cleanupPeriodDays`, so a session archived months ago may have no live
source. The aggregate documents (index/extracts/timeline) are rebuilt in
full on every run from the union of live sources *and* every session still
recorded in manifest.json, replayed from its archived copy. A session that
has been archived once therefore stays in the index forever.
"""

from __future__ import annotations

import argparse
import filecmp
import json
import os
import shutil
import sys
import webbrowser
from pathlib import Path

from lastword import __version__
from lastword.extract import (
    extract_architectural_decisions,
    extract_bash_commands,
    extract_file_modifications,
    extract_tool_invocations,
)
from lastword.home import archive_lock, check_home, is_archive, prepare_home, resolve_home
from lastword.indexer import (
    build_browser_html,
    build_search_html,
    render_session_index_markdown,
    search_records,
    session_index_entry,
)
from lastword.manifest import MANIFEST_FILENAME, ArchiveError, load_manifest, manifest_key, save_manifest
from lastword.parser import parse_archived_session
from lastword.projects import ALIASES_FILENAME, apply_aliases, load_aliases, move_project
from lastword.render_html import RENDER_VERSION, render_session_html
from lastword.render_markdown import render_session_markdown
from lastword.reports import (
    render_architectural_decisions_markdown,
    render_bash_commands_markdown,
    render_file_modifications_markdown,
    render_tool_invocations_markdown,
)
from lastword.scanner import scan_session_files
from lastword.store import (
    SOURCE_FILENAME,
    check_transcript,
    drop_redundant_legacy,
    earlier_copies_missing,
    snapshot_source,
    transcript_path,
)
from lastword.timeline import render_timeline_markdown, session_timeline_events
from lastword.util import atomic_write_text, fmt_duration, now_iso, sha256_file

DEFAULT_ROOT = "~/.claude/projects"
COMMANDS = ("archive", "open", "where", "verify", "migrate", "move-project", "hook", "demo")
# Commands that write the archive; they run with a private umask.
_WRITING_COMMANDS = ("archive", "migrate", "move-project")


def write_json(path: str, data) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def write_text(path: str, text: str) -> None:
    atomic_write_text(path, text)


def warn(message: str) -> None:
    print(message, file=sys.stderr)


def dedupe_session_files(session_files):
    """Keep one source file per session id.

    Session ids are globally unique, so the same id under two project dirs
    means the transcript was copied or moved (e.g. after renaming a project
    folder). Transcripts are append-only, so the largest copy is the most
    complete; newest breaks ties. Recency alone is wrong: a session running
    during a move leaves a small, newer stub at its old path when it exits.
    The rest are returned so the caller can report them.
    """
    best = {}
    duplicates = []
    for sf in session_files:
        try:
            rank = (os.path.getsize(sf.path), os.path.getmtime(sf.path))
        except OSError:
            rank = (0, 0.0)
        current = best.get(sf.session_id)
        if current is None:
            best[sf.session_id] = (rank, sf)
        elif rank > current[0]:
            duplicates.append(current[1])
            best[sf.session_id] = (rank, sf)
        else:
            duplicates.append(sf)
    kept = [sf for sf in session_files if best[sf.session_id][1] is sf]
    return kept, duplicates


def backfill_keys(sessions, live_ids):
    """Session keys to restore from the archive: one per session id not seen live.

    A session archived under two project dirs (it moved) is restored once,
    from the most complete copy: largest source, then most recent export.
    """
    chosen = {}
    for key in sorted(sessions):
        session_id = key.rpartition("/")[2]
        if session_id in live_ids:
            continue
        entry = sessions[key]
        rank = (entry.get("size") or 0, entry.get("exported_at") or "")
        if session_id not in chosen or rank > chosen[session_id][0]:
            chosen[session_id] = (rank, key)
    return sorted(key for _, key in chosen.values())


def render_pages(session, entry: dict, md_path: str, html_path: str, force: bool) -> bool:
    """(Re)write a session's pages if they are missing, stale, or forced."""
    current = entry.get("render_version", 0) >= RENDER_VERSION
    if not force and current and os.path.isfile(md_path) and os.path.isfile(html_path):
        return False
    write_text(md_path, render_session_markdown(session))
    write_text(html_path, render_session_html(session))
    entry["render_version"] = RENDER_VERSION
    return True


def run_archive(root: str, output: str, *, project: str | None = None, force: bool = False) -> dict:
    """Archive and render every session under `root` into `output`. Returns run counts."""
    stats = {
        "found": 0, "archived": 0, "rendered": 0, "unchanged": 0, "restored": 0, "failed": 0,
        "legacy_upgraded": 0, "total": 0,
    }

    session_files = scan_session_files(root)
    if project:
        session_files = [sf for sf in session_files if project in sf.project_dir]
    session_files, duplicates = dedupe_session_files(session_files)
    for dup in duplicates:
        warn(f"[warn] {dup.path}: session also exists in a more complete file; skipping this copy")
    stats["found"] = len(session_files)

    manifest = load_manifest(output)
    sessions = manifest["sessions"]
    if not session_files and not sessions:
        return stats

    aliases = load_aliases(output)
    sessions_dir = os.path.join(output, "sessions")
    index_dir = os.path.join(output, "index")
    extracts_dir = os.path.join(output, "extracts")
    timeline_dir = os.path.join(output, "timeline")

    all_index_entries = []
    all_browser_entries = []
    all_search_records = []
    all_tool_calls = []
    all_file_mods = []
    all_bash_cmds = []
    all_decisions = []
    all_timeline_events = []
    live_ids: set[str] = set()

    def accumulate(session, archive_path: str, md_path: str, html_path: str) -> None:
        """Feed one session into every aggregate document."""
        rel_md = os.path.relpath(md_path, index_dir)
        rel_html = os.path.relpath(html_path, index_dir)
        rel_archive = os.path.relpath(archive_path, index_dir)
        all_index_entries.append(session_index_entry(session, rel_md, rel_html, rel_archive))

        n_user, n_assistant = session.counts
        all_browser_entries.append(
            {
                "session_id": session.session_id,
                "title": session.title,
                "project": session.project_cwd or session.project_dir,
                "started": session.start_ts,
                "last_active": session.end_ts,
                "duration": fmt_duration(session.start_ts, session.end_ts),
                "turns": n_user + n_assistant,
                "tool_calls": len(session.tool_calls),
                "html_path": os.path.relpath(html_path, output),
            }
        )

        all_search_records.extend(search_records(session, rel_html))

        all_tool_calls.extend(extract_tool_invocations(session))
        file_mods = extract_file_modifications(session)
        bash_cmds = extract_bash_commands(session)
        decisions = extract_architectural_decisions(session)
        all_file_mods.extend(file_mods)
        all_bash_cmds.extend(bash_cmds)
        all_decisions.extend(decisions)
        all_timeline_events.extend(session_timeline_events(session, file_mods, bash_cmds, decisions))

    for sf in session_files:
        key = manifest_key(sf.project_dir, sf.session_id)
        prior = sessions.get(key)
        session_out_dir = os.path.join(sessions_dir, sf.project_dir, sf.session_id)
        archive_path = os.path.join(session_out_dir, SOURCE_FILENAME)
        md_path = os.path.join(session_out_dir, "conversation.md")
        html_path = os.path.join(session_out_dir, "conversation.html")

        try:
            mtime = os.path.getmtime(sf.path)
            live_sha = sha256_file(sf.path)
        except OSError as exc:
            # Gone mid-run (pruned, or moved): the backfill pass below
            # restores it from the archive if it was archived before.
            warn(f"[warn] could not read {sf.path}: {exc}")
            continue

        if prior is None or prior.get("sha256") != live_sha or not os.path.isfile(archive_path):
            try:
                snap = snapshot_source(sf.path, session_out_dir)
            except OSError as exc:
                warn(f"[error] could not archive {sf.path}: {exc}")
                stats["failed"] += 1
                continue
            entry = dict(prior or {})
            entry.update(
                sha256=snap.sha256,
                size=snap.size,
                mtime=mtime,
                source_path=sf.path,
                exported_at=now_iso(),
                render_version=0,
            )
            if snap.preserved:
                entry["earlier_copies"] = [*(entry.get("earlier_copies") or []), snap.preserved]
                warn(
                    f"[warn] {key}: the transcript was rewritten rather than appended to; "
                    f"kept the earlier copy as {snap.preserved}"
                )
            if drop_redundant_legacy(session_out_dir):
                stats["legacy_upgraded"] += 1
            sessions[key] = entry
            # Keep the manifest in step with the archive of record, so an
            # interrupted run never leaves a copy the manifest doesn't describe.
            save_manifest(output, manifest)
            stats["archived"] += 1
        entry = sessions[key]
        live_ids.add(sf.session_id)

        try:
            session = apply_aliases(parse_archived_session(sf.project_dir, sf.session_id, archive_path, entry), aliases)
        except Exception as exc:  # noqa: BLE001 - keep scanning other sessions
            warn(f"[error] failed to parse {archive_path}: {exc}")
            stats["failed"] += 1
            continue

        if render_pages(session, entry, md_path, html_path, force):
            stats["rendered"] += 1
        accumulate(session, archive_path, md_path, html_path)

    stats["unchanged"] = len(live_ids) - stats["archived"]

    # --- backfill: sessions we archived whose source .jsonl is now gone ---
    # Claude Code prunes ~/.claude/projects after `cleanupPeriodDays`. Without
    # this pass, the aggregates below would silently forget every session that
    # aged out, even though its archived copy is still sitting in sessions/.
    for key in backfill_keys(sessions, live_ids):
        project_dir, _, session_id = key.rpartition("/")
        session_out_dir = os.path.join(sessions_dir, project_dir, session_id)
        md_path = os.path.join(session_out_dir, "conversation.md")
        html_path = os.path.join(session_out_dir, "conversation.html")

        archive_path = transcript_path(session_out_dir)
        if archive_path is None:
            warn(f"[warn] {key}: source pruned and no archived transcript in {session_out_dir}; cannot restore")
            stats["failed"] += 1
            continue

        try:
            session = apply_aliases(parse_archived_session(project_dir, session_id, archive_path, sessions[key]), aliases)
        except Exception as exc:  # noqa: BLE001 - keep restoring other sessions
            warn(f"[error] failed to restore {archive_path}: {exc}")
            stats["failed"] += 1
            continue

        if render_pages(session, sessions[key], md_path, html_path, force):
            stats["rendered"] += 1
        accumulate(session, archive_path, md_path, html_path)
        stats["restored"] += 1

    # --- aggregates: always rebuilt in full from current data ---
    write_text(os.path.join(output, "index.html"), build_browser_html(all_browser_entries))
    write_json(os.path.join(index_dir, "session_index.json"), all_index_entries)
    write_text(os.path.join(index_dir, "session_index.md"), render_session_index_markdown(all_index_entries))
    write_json(os.path.join(index_dir, "search_index.json"), all_search_records)
    write_text(os.path.join(index_dir, "search.html"), build_search_html(all_search_records))

    write_json(os.path.join(extracts_dir, "tool_invocations.json"), all_tool_calls)
    write_text(os.path.join(extracts_dir, "tool_invocations.md"), render_tool_invocations_markdown(all_tool_calls))
    write_json(os.path.join(extracts_dir, "file_modifications.json"), all_file_mods)
    write_text(
        os.path.join(extracts_dir, "file_modifications.md"), render_file_modifications_markdown(all_file_mods)
    )
    write_json(os.path.join(extracts_dir, "bash_commands.json"), all_bash_cmds)
    write_text(os.path.join(extracts_dir, "bash_commands.md"), render_bash_commands_markdown(all_bash_cmds))
    write_json(os.path.join(extracts_dir, "architectural_decisions.json"), all_decisions)
    write_text(
        os.path.join(extracts_dir, "architectural_decisions.md"),
        render_architectural_decisions_markdown(all_decisions),
    )

    write_json(os.path.join(timeline_dir, "timeline.json"), sorted(all_timeline_events, key=lambda e: e["timestamp"] or ""))
    write_text(os.path.join(timeline_dir, "timeline.md"), render_timeline_markdown(all_timeline_events))

    save_manifest(output, manifest)
    stats["total"] = len(all_index_entries)
    return stats


# --- commands ---------------------------------------------------------------


def _say(args):
    return (lambda *a, **k: None) if getattr(args, "quiet", False) else print


def _home(args, *, use_cwd: bool = True) -> str:
    home, _ = resolve_home(args.home, use_cwd=use_cwd)
    return home


def _require_archive(home: str) -> None:
    if not is_archive(home):
        raise ArchiveError(f"no lastword archive at {home} yet; run `lastword` to create one")


def cmd_archive(args) -> int:
    say = _say(args)
    root = os.path.abspath(os.path.expanduser(args.root))
    home = _home(args)
    check_home(home, root)
    prepare_home(home, log=say)
    with archive_lock(home, wait=args.wait):
        stats = run_archive(root, home, project=args.project, force=args.force)
    stats["home"] = home

    if args.json:
        print(json.dumps(stats, indent=2))
    elif stats["found"] == 0 and stats["total"] == 0:
        say(f"No session .jsonl files found under {root}, and nothing archived in {home} yet")
    else:
        say(
            f"Sessions found: {stats['found']} | archived: {stats['archived']} | unchanged: {stats['unchanged']} | "
            f"restored from archive: {stats['restored']} | pages rendered: {stats['rendered']} | failed: {stats['failed']}"
        )
        if stats["legacy_upgraded"]:
            say(f"Replaced {stats['legacy_upgraded']} pre-0.1 raw.json copies with byte-exact source.jsonl")
        say(f"Total sessions in index: {stats['total']}")
        say(f"Archive: {home}   (open it with `lastword open`)")
    return 1 if stats["failed"] else 0


def cmd_where(args) -> int:
    home, source = resolve_home(args.home)
    print(home, flush=True)
    state = "" if is_archive(home) else ", no archive there yet"
    warn(f"(from {source}{state})")
    return 0


def cmd_open(args) -> int:
    home = _home(args)
    index = os.path.join(home, "index.html")
    if not os.path.isfile(index):
        raise ArchiveError(f"no session browser at {index} yet; run `lastword` first")
    print(index)
    webbrowser.open(Path(index).as_uri())
    return 0


def cmd_verify(args) -> int:
    say = _say(args)
    home = _home(args)
    _require_archive(home)
    with archive_lock(home):
        sessions = load_manifest(home)["sessions"]
        counts = {"exact": 0, "legacy": 0, "missing": 0}
        problems = []
        stale_pages = 0
        for key in sorted(sessions):
            project_dir, _, session_id = key.rpartition("/")
            session_dir = os.path.join(home, "sessions", project_dir, session_id)
            entry = sessions[key]
            kind, problem = check_transcript(session_dir, entry)
            counts[kind] += 1
            if problem:
                problems.append((key, problem))
            for name in earlier_copies_missing(session_dir, entry):
                problems.append((key, f"earlier copy {name} is missing"))
            if not all(os.path.isfile(os.path.join(session_dir, n)) for n in ("conversation.md", "conversation.html")):
                stale_pages += 1

    for key, problem in problems:
        warn(f"[problem] {key}: {problem}")
    say(
        f"Checked {len(sessions)} sessions: {counts['exact']} byte-exact (checksum verified), "
        f"{counts['legacy']} pre-0.1 raw.json (readable), {counts['missing']} missing"
    )
    if stale_pages:
        say(f"{stale_pages} sessions are missing their pages; `lastword` regenerates them")
    if problems:
        say(f"{len(problems)} problems found")
        return 1
    say("No problems found")
    return 0


def _copy_tree_verified(src: str, dst: str) -> int:
    """Copy directory src to dst (which must not exist), then compare every
    file byte for byte. Returns the number of files copied."""
    shutil.copytree(src, dst)
    count = 0
    for dirpath, _, filenames in os.walk(src):
        for name in filenames:
            a = os.path.join(dirpath, name)
            b = os.path.join(dst, os.path.relpath(a, src))
            if not (os.path.isfile(b) and filecmp.cmp(a, b, shallow=False)):
                raise ArchiveError(f"copy verification failed for {b}; the old archive at {src} is untouched")
            count += 1
    return count


def cmd_migrate(args) -> int:
    say = _say(args)
    src = os.path.abspath(os.path.expanduser(args.source))
    # The destination never comes from the current directory: migrating
    # from inside an old checkout must not resolve to that checkout.
    dst = _home(args, use_cwd=False)
    if not is_archive(src):
        raise ArchiveError(f"no lastword archive at {src}")
    if os.path.realpath(src) == os.path.realpath(dst):
        raise ArchiveError(f"{src} is already the archive home; nothing to migrate")
    if os.path.exists(os.path.join(dst, MANIFEST_FILENAME)):
        raise ArchiveError(f"{dst} already holds an archive; refusing to merge two archives")
    for leftover in ("sessions", "sessions.partial"):
        if os.path.exists(os.path.join(dst, leftover)):
            raise ArchiveError(
                f"{os.path.join(dst, leftover)} exists but {dst} has no manifest (an interrupted migrate?). "
                f"Remove it and run again."
            )

    prepare_home(dst, log=say)
    with archive_lock(src), archive_lock(dst):
        load_manifest(src)  # refuse an unreadable or too-new archive before copying anything
        files = 0
        if os.path.isdir(os.path.join(src, "sessions")):
            partial = os.path.join(dst, "sessions.partial")
            files = _copy_tree_verified(os.path.join(src, "sessions"), partial)
            os.replace(partial, os.path.join(dst, "sessions"))
        aliases = os.path.join(src, ALIASES_FILENAME)
        if os.path.isfile(aliases):
            shutil.copy2(aliases, os.path.join(dst, ALIASES_FILENAME))
        # The manifest goes last: until it exists, dst is not an archive.
        tmp = os.path.join(dst, MANIFEST_FILENAME + ".tmp")
        shutil.copy2(os.path.join(src, MANIFEST_FILENAME), tmp)
        if not filecmp.cmp(os.path.join(src, MANIFEST_FILENAME), tmp, shallow=False):
            raise ArchiveError(f"copy verification failed for {tmp}; the old archive at {src} is untouched")
        os.replace(tmp, os.path.join(dst, MANIFEST_FILENAME))

    say(f"Copied the archive from {src}\n                    to {dst}  ({files} files, each verified byte for byte)")
    say("Next: run `lastword` to rebuild the index there, then `lastword verify`.")
    say(f"The old archive was left untouched. Once you're happy with the new one, you can delete from {src}:")
    say("  sessions/ index/ extracts/ timeline/ index.html manifest.json manifest.v*.bak.json project_aliases.json")
    return 0


def cmd_move_project(args) -> int:
    root = os.path.abspath(os.path.expanduser(args.root))
    home = _home(args)
    _require_archive(home)
    with archive_lock(home):
        return move_project(
            root, home, args.old_path, args.new_path,
            archive_only=args.archive_only, dry_run=args.dry_run, force=args.force,
        )


def cmd_hook(args) -> int:
    from lastword import hook

    settings = os.path.abspath(os.path.expanduser(args.settings)) if getattr(args, "settings", None) else hook.claude_settings_path()
    if args.hook_command == "run":
        return hook.run(_home(args, use_cwd=False))
    if args.hook_command == "install":
        home = _home(args)
        command = hook.hook_command(hook.lastword_executable(), home)
        return hook.install(settings, command, dry_run=args.dry_run)
    if args.hook_command == "uninstall":
        return hook.uninstall(settings, dry_run=args.dry_run)
    return hook.status(settings, _home(args))


def cmd_demo(args) -> int:
    from lastword.demo import build_demo

    return build_demo(args.output, open_when_done=args.open)


def build_parser() -> argparse.ArgumentParser:
    home_opts = argparse.ArgumentParser(add_help=False)
    home_opts.add_argument("--home", metavar="DIR", help="Archive dir (default: $LASTWORD_HOME, else ~/.lastword)")
    home_opts.add_argument("--output", dest="home", help=argparse.SUPPRESS)  # pre-0.1 name
    root_opt = argparse.ArgumentParser(add_help=False)
    root_opt.add_argument("--root", default=DEFAULT_ROOT, help=f"Claude Code projects dir (default: {DEFAULT_ROOT})")
    quiet_opt = argparse.ArgumentParser(add_help=False)
    quiet_opt.add_argument("-q", "--quiet", action="store_true", help="Print nothing but warnings and errors")

    ap = argparse.ArgumentParser(
        prog="lastword",
        description="A permanent, browsable archive of your Claude Code sessions. "
        "Run with no command to archive (same as `lastword archive`).",
        epilog="Archive home: --home, else $LASTWORD_HOME, else the current directory if it holds an "
        "archive, else ~/.lastword. Run `lastword <command> -h` for a command's options.",
    )
    ap.add_argument("--version", action="version", version=f"lastword {__version__}")
    sub = ap.add_subparsers(dest="command", metavar="<command>")

    p = sub.add_parser(
        "archive", parents=[home_opts, root_opt, quiet_opt], help="Archive new and changed sessions (the default)",
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--project", metavar="SUBSTR", help="Only process project dirs containing this substring")
    p.add_argument("--force", action="store_true", help="Re-render every session's pages")
    p.add_argument("--json", action="store_true", help="Print the run's counts as JSON")
    p.add_argument(
        "--wait", type=float, default=60.0, metavar="SECONDS",
        help="How long to wait for another run to finish with the archive (default: 60)",
    )
    p.set_defaults(func=cmd_archive)

    p = sub.add_parser("open", parents=[home_opts], help="Open the session browser")
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("where", parents=[home_opts], help="Print the archive's location")
    p.set_defaults(func=cmd_where)

    p = sub.add_parser(
        "verify", parents=[home_opts, quiet_opt], help="Check every archived transcript against its checksum",
    )
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser(
        "migrate", parents=[home_opts, quiet_opt], help="Copy an existing archive (e.g. a git checkout) to the archive home",
        description="Copy an archive to the archive home (--home, else $LASTWORD_HOME, else ~/.lastword), "
        "verify every file, and leave the original untouched.",
    )
    p.add_argument("--from", dest="source", required=True, metavar="DIR", help="The existing archive to copy")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser(
        "move-project", parents=[home_opts, root_opt], help="Join a renamed project's sessions under its new name",
        description="Move a renamed project's sessions to its new folder name, in Claude Code's "
        "projects dir and in the archive, and show its old path as the new one everywhere.",
    )
    p.add_argument("old_path", help="The project's old folder, e.g. ~/code/old-name")
    p.add_argument("new_path", help="The project's new folder, e.g. ~/code/new-name")
    p.add_argument("--archive-only", action="store_true", help="Leave Claude Code's projects dir untouched")
    p.add_argument("--dry-run", action="store_true", help="Show what would move without changing anything")
    p.add_argument("--force", action="store_true", help="Move even if a session there looks like it is still running")
    p.set_defaults(func=cmd_move_project)

    settings_opt = argparse.ArgumentParser(add_help=False)
    settings_opt.add_argument(
        "--settings", metavar="FILE", help="Claude Code settings file (default: ~/.claude/settings.json, or under $CLAUDE_CONFIG_DIR)",
    )
    p = sub.add_parser(
        "hook", help="Archive automatically when each Claude Code session ends",
        description="Manage a Claude Code SessionEnd hook that archives every session as it ends, "
        "in the background, so ending a session never waits on lastword.",
    )
    hook_sub = p.add_subparsers(dest="hook_command", metavar="<action>", required=True)
    q = hook_sub.add_parser("install", parents=[home_opts, settings_opt], help="Add the hook to Claude Code's settings")
    q.add_argument("--dry-run", action="store_true", help="Show the change without making it")
    q = hook_sub.add_parser("uninstall", parents=[home_opts, settings_opt], help="Remove the hook")
    q.add_argument("--dry-run", action="store_true", help="Show the change without making it")
    hook_sub.add_parser("status", parents=[home_opts, settings_opt], help="Show whether the hook is installed, and its log")
    hook_sub.add_parser("run", parents=[home_opts])  # what Claude Code calls; no help, so it stays unlisted
    p.set_defaults(func=cmd_hook)

    p = sub.add_parser("demo", help="Build a demo archive from invented sessions (never touches yours)")
    p.add_argument("--output", metavar="DIR", default=None, help="Where to write it (default: a lastword-demo temp dir)")
    p.add_argument("--open", action="store_true", help="Open it when finished")
    p.set_defaults(func=cmd_demo)
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # No command means `archive`, so cron lines and hooks stay one word long.
    if not argv or (argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version")):
        argv.insert(0, "archive")
    args = build_parser().parse_args(argv)
    if args.command in _WRITING_COMMANDS:
        os.umask(0o077)
    try:
        return args.func(args)
    except ArchiveError as exc:
        warn(f"[error] {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
