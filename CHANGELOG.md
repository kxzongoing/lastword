# Changelog

All notable changes to lastword are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/) with the pre-1.0 stability promise in the README: the commands and the archive layout (`sessions/`, `manifest.json`) are stable, and a newer lastword always upgrades an older archive.

<!-- Write one line per paragraph or bullet: each version's section becomes its GitHub release notes, which show every newline as a line break. -->

## [Unreleased]

## [0.1.4] - 2026-11-29

### Fixed

- Sessions you renamed in Claude Code now show the name you gave them. Before, lastword only read the title Claude Code generates, and showed the session ID when there was none.

### Changed

- A session Claude Code never named is titled by the first prompt you typed in it. Built-in commands such as `/model` or `/clear` are skipped, and a skill or custom command reads as `review: fix auth bug`. The session ID is shown only when there is nothing typed at all.
- Subagent transcripts are titled `Subagent: ` followed by the task they were given, instead of their ID.
- Every archived page is re-rendered on the next run so it shows the new title.
- `lastword open` lists sessions by when you last worked in them, not when they started, so a long-running session you are still using shows under Today. The header shows both dates.

## [0.1.3] - 2026-11-28

Windows users should upgrade: `uv tool upgrade lastword-cc` or `pipx upgrade lastword-cc`.

### Fixed

- On Windows, `lastword move-project` closed every running Claude Code session while checking whether any were still running. It now only checks them.
- On Windows, after `move-project`, paths in subfolders of the renamed project now show the new name, as they already did on macOS and Linux.

### Changed

- The test suite now runs on Windows, macOS and Linux with Python 3.9 to 3.14 on every change.

## [0.1.2] - 2026-11-28

No changes to the program.

### Changed

- Releases are now built and uploaded by GitHub Actions using PyPI Trusted Publishing, so each file on PyPI carries a provenance attestation linking it to the commit it was built from.
- The README shows a PyPI badge naming the `lastword-cc` package.

## [0.1.1] - 2026-11-28

First release on PyPI. Install with `uv tool install lastword-cc` or `pipx install lastword-cc`; the command it installs is `lastword`.

### Added

- `lastword hook install` adds a SessionEnd hook to Claude Code's settings so each session is archived as it ends. Also `hook status`, `hook uninstall`, and `--wait` so background runs queue behind a running one.
- The archive lives in `~/.lastword` by default (`--home DIR` or `LASTWORD_HOME` to change it), readable only by you.
- Each transcript is kept as a byte-exact `source.jsonl` with its sha256 in `manifest.json`; `lastword verify` re-checks every one.
- Subcommands: `archive`, `open`, `where`, `verify`, `migrate`, `move-project`, `demo`.
- `move-project OLD NEW` joins a renamed project's sessions back together, in `~/.claude/projects` and in the archive.
- `lastword demo` builds an archive from invented sessions, to try the UI without touching your own transcripts.

### Changed

- The project was renamed from its original working name to lastword, and the PyPI distribution is `lastword-cc` because PyPI refuses the bare name. The command, the import package and the archive are all named `lastword`.
- Archives written before 0.1 are upgraded in place on the first run, with the old manifest kept as `manifest.v0.bak.json`; `lastword migrate` copies one from a git checkout to the archive home.

[Unreleased]: https://github.com/kxzongoing/lastword/compare/v0.1.4...HEAD
[0.1.4]: https://github.com/kxzongoing/lastword/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/kxzongoing/lastword/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/kxzongoing/lastword/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/kxzongoing/lastword/releases/tag/v0.1.1
