"""lastword — a permanent archive for Claude Code session transcripts.

Recursively scans a Claude Code `projects` directory (JSONL session
transcripts), keeps a byte-exact copy of every transcript it sees,
reconstructs each conversation in chronological order, and exports
Markdown, HTML, session/search indexes, tool/file/bash extracts, an
architectural-decisions digest, and a project timeline.
"""

__version__ = "0.1.1"
