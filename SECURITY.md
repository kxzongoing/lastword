# Security policy

lastword holds the most sensitive thing a Claude Code user has: every conversation, including whatever source code, file paths, customer data or credentials were pasted into a session. Security reports are taken seriously and handled ahead of other work.

## Supported versions

Only the latest release on [PyPI](https://pypi.org/project/lastword-cc/) gets security fixes. Upgrade with `uv tool upgrade lastword-cc` or `pipx upgrade lastword-cc`, and check your version with `lastword --version`.

## Reporting a vulnerability

**Please don't open a public issue.** Report it privately through GitHub instead: on the [Security tab](https://github.com/kxzongoing/lastword/security), choose **Report a vulnerability**. Only the maintainer can see the report.

Include the lastword version, your OS and Python version, and the steps or a minimal input that shows the problem. **Never send real transcript content.** Build a reproduction from an invented transcript instead: `lastword demo` and the files under `tests/` show the format.

You can expect an acknowledgement within 7 days. Once a fix is released, the advisory is published with credit to you, unless you'd rather not be named.

## What counts

lastword renders text it didn't write. A transcript contains web pages Claude fetched, files it read and command output, any of which an attacker could control. Examples of what to report:

- Script injection: transcript content that runs JavaScript, or loads anything from the network, when an archive page is opened.
- Path traversal: a session id, project name or archive entry that makes lastword read or write outside `~/.claude/projects` and the archive home.
- Archive exposure: files or folders created readable by other users on the same machine.
- Settings damage: `lastword hook install` or `uninstall` changing anything in Claude Code's `settings.json` besides its own hook entry.
- Silent data loss: an archived transcript overwritten or deleted, or `lastword verify` reporting success on a copy that doesn't match.
- Any network request made by lastword. It is designed to make none.

## What doesn't

- Secrets that you pasted into a session being present in your own archive. Keeping them is the point; keep the archive private (see the README's Privacy section).
- Someone who already has your user account reading your archive.
