# Contributing to lastword

Thanks for helping. Bug reports, fixes and ideas are all welcome. For anything bigger than a small fix, open an issue first so we can agree on the approach before you spend time on it.

## Never share real transcripts

This applies to issues, pull requests, test fixtures and screenshots alike. Real transcripts hold private code, paths and secrets, and anything posted here is public for good. Use invented content: `lastword demo`, `python3 tools/make_demo.py` and the helpers in `tests/` all build realistic fake sessions.

## Setting up

lastword has no dependencies, so a clone and any Python 3.9 or newer is all you need:

```bash
git clone https://github.com/kxzongoing/lastword.git
cd lastword
python3 -m unittest            # run the tests
python3 -m lastword --help     # run the command from the checkout
```

To try the UI, `python3 tools/make_demo.py` rebuilds a demo archive in `docs/demo/` from the same code that renders a real one. Use it for screenshots too.

The repository's social preview card is `docs/social-preview.png`, rendered from `docs/social-preview.svg`. After editing the SVG, re-render it with Chrome and upload the PNG under Settings → General → Social preview:

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless --hide-scrollbars \
  --window-size=1280,640 --screenshot=docs/social-preview.png docs/social-preview.svg
```

## What a change needs

- **Tests.** New behaviour and bug fixes come with a test in `tests/`. Tests build their own invented transcripts in a temp folder and must never read `~/.claude` or `~/.lastword`.
- **No dependencies.** lastword uses the standard library only, so it installs anywhere and has nothing to audit. A change that adds a dependency won't be merged.
- **No network calls.** lastword never sends anything anywhere, and archive pages load nothing from the network. Keep it that way.
- **Python 3.9 and every OS.** CI runs the tests on Python 3.9 to 3.14, on Linux, macOS and Windows. Use `pathlib` or `os.path` for paths, not hard-coded `/`.
- **The archive stays safe.** Never rewrite or delete an archived `source.jsonl`. Write files through a temp file and rename into place, as the existing code does. If you change the archive layout, bump the archive version so older archives are upgraded and older lastword versions refuse newer archives.
- **Escape what you render.** Transcript text is untrusted input; see [SECURITY.md](SECURITY.md).

Commit messages should start with a short imperative summary ("Fix…", "Add…"), followed by a paragraph saying why the change is needed when that isn't obvious.

## Reporting a security problem

Don't open an issue. Follow [SECURITY.md](SECURITY.md) to report it privately.

## Releasing (maintainer)

1. Bump `__version__` in `lastword/__init__.py`.
2. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [<version>] - <date>`, add a fresh empty `## [Unreleased]` above it, and update the compare links at the bottom.
3. Commit, then tag and push: `git tag v<version> && git push origin main v<version>`.
4. Approve the `pypi` deployment on the Actions run.

The [publish workflow](.github/workflows/publish.yml) refuses to run if the tag doesn't match `__version__` or if the changelog has no section for the version. After the upload to PyPI, it creates the GitHub release using that changelog section as the notes, with the built files attached.
