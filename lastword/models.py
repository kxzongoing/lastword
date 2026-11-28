from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class Turn:
    """One reconstructed conversation turn (a `user`, `assistant`, or
    `system` record — the latter currently only used for compact-boundary
    markers)."""

    uuid: str
    parent_uuid: Optional[str]
    session_id: str
    role: str  # "user" | "assistant" | "system"
    timestamp: str
    is_meta: bool
    is_sidechain: bool
    blocks: list[dict] = field(default_factory=list)
    tool_use_result: Optional[dict] = None
    git_branch: Optional[str] = None
    cwd: Optional[str] = None
    is_compact_summary: bool = False
    raw: dict = field(default_factory=dict)


def turn_kind(turn: "Turn") -> str:
    """Classify a turn into a display lane: user | assistant | tool | system.

    The transport puts `tool_result` blocks inside *user*-role records — that
    is how the API returns tool output, not something the human typed. Turns
    carrying only tool results are machine output and must never be attributed
    to the user. Likewise `isMeta` turns are injected context (system
    reminders), not typed input.
    """
    if turn.role == "system" or turn.is_compact_summary:
        return "system"
    if turn.role == "user":
        if turn.is_meta:
            return "system"
        authored = [b for b in turn.blocks if b.get("kind") in ("text", "thinking")]
        if not authored and any(b.get("kind") == "tool_result" for b in turn.blocks):
            return "tool"
        return "user"
    return "assistant"


def has_visible_content(turn: "Turn") -> bool:
    """True if a turn renders anything a reader can see.

    Assistant turns sometimes carry only a redacted `thinking` block with no
    text, which the renderers skip; counting those would report more turns
    than the page displays.
    """
    for block in turn.blocks:
        kind = block.get("kind")
        if kind in ("tool_use", "tool_result"):
            return True
        if kind in ("text", "thinking") and (block.get("text") or "").strip():
            return True
    return False


@dataclass
class ToolCall:
    """A `tool_use` block joined with its matching `tool_result`, if any."""

    session_id: str
    tool_use_id: str
    name: str
    input: dict
    call_timestamp: str
    caller: str
    project_cwd: Optional[str] = None
    result_text: Optional[str] = None
    result_is_error: bool = False
    result_timestamp: Optional[str] = None
    tool_use_result: Optional[dict] = None


@dataclass
class Session:
    session_id: str
    project_dir: str
    file_path: str
    project_cwd: Optional[str] = None
    git_branch: Optional[str] = None
    custom_titles: list[str] = field(default_factory=list)
    agent_names: list[str] = field(default_factory=list)
    ai_titles: list[str] = field(default_factory=list)
    last_prompt: Optional[str] = None
    turns: list[Turn] = field(default_factory=list)
    raw_records: list[dict] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    parse_warnings: list[str] = field(default_factory=list)
    source_sha256: str = ""
    source_size: int = 0
    source_mtime: float = 0.0

    @property
    def counts(self) -> tuple[int, int]:
        """(human turns, Claude turns) as actually displayed.

        Excludes tool output and injected context — machine records the
        transport stores under the `user` role — and turns with nothing to
        show (e.g. redacted thinking blocks), so the count always matches
        what a reader sees on the page.
        """
        user = assistant = 0
        for turn in self.turns:
            kind = turn_kind(turn)
            if kind not in ("user", "assistant") or not has_visible_content(turn):
                continue
            if kind == "user":
                user += 1
            else:
                assistant += 1
        return user, assistant

    @property
    def title(self) -> str:
        """The name a reader knows the session by.

        A name the user gave it (`/rename`) wins over everything: Claude Code
        keeps re-emitting its own `ai-title` after a rename, so the latest
        record of any kind is not the right answer. Sessions Claude Code
        never named fall back to the first thing the user typed.
        """
        title = next((t[-1] for t in (self.custom_titles, self.agent_names, self.ai_titles) if t), "")
        title = title or first_prompt_title(self.turns) or self.session_id
        return f"Subagent: {title}" if self.is_subagent else title

    @property
    def is_subagent(self) -> bool:
        """A subagent's own transcript: every turn sits on a sidechain."""
        return bool(self.turns) and all(t.is_sidechain for t in self.turns)

    @property
    def start_ts(self) -> Optional[str]:
        return self.turns[0].timestamp if self.turns else None

    @property
    def end_ts(self) -> Optional[str]:
        return self.turns[-1].timestamp if self.turns else None


# Wrappers Claude Code puts around typed input. Their contents are context
# (an opened file, a reminder, command output), not what the user typed.
_CONTEXT_TAG_RE = re.compile(
    r"<(ide_[a-z_]+|system-reminder|command-message|local-command-[a-z]+)\b[^>]*>.*?</\1>",
    re.DOTALL,
)
_TAG_RE = re.compile(r"</?[A-Za-z][\w-]*\b[^>]*>")
_COMMAND_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)

# Built-in commands that steer the session rather than say what it is about;
# their arguments (`/model opus`) are settings, not intent. Skill and custom
# commands are left out on purpose: `/review fix auth bug` names its session.
BUILTIN_COMMANDS = frozenset(
    "add-dir agents bug clear compact config context cost doctor exit export fast "
    "help hooks ide init login logout mcp memory model permissions plugin privacy-settings "
    "release-notes rename resume rewind status statusline terminal-setup theme upgrade "
    "usage vim".split()
)
PROMPT_TITLE_LIMIT = 80


def _clean(text: str) -> str:
    return " ".join(_TAG_RE.sub(" ", _CONTEXT_TAG_RE.sub(" ", text)).split())


def _shorten(text: str) -> str:
    if len(text) <= PROMPT_TITLE_LIMIT:
        return text
    cut = text[:PROMPT_TITLE_LIMIT].rsplit(" ", 1)[0] or text[:PROMPT_TITLE_LIMIT]
    return cut.rstrip(" ,.;:-") + "…"


def first_prompt_title(turns: list[Turn]) -> str:
    """A title from the first prompt the user typed, cut at a word boundary.

    A skill or custom command with arguments reads as `review: fix auth bug`.
    A built-in command (`/model opus`, `/init`), or any command without
    arguments, only names the session when nothing typed follows it.
    """
    fallback = ""
    for turn in turns:
        if turn_kind(turn) != "user":
            continue
        raw = " ".join(b.get("text") or "" for b in turn.blocks if b.get("kind") == "text")
        name = _COMMAND_NAME_RE.search(raw)
        if name:
            command = _clean(name.group(1))
            args = _COMMAND_ARGS_RE.search(raw)
            args = _clean(args.group(1)) if args else ""
            if args and command.lstrip("/") not in BUILTIN_COMMANDS:
                return _shorten(f"{command.lstrip('/')}: {args}")
            fallback = fallback or command
            continue
        text = _clean(raw)
        if text:
            return _shorten(text)
    return fallback
