"""Prompt texts shared by the chat paths (task 0131, CHAT_EXPERIENCE_DESIGN 3.3).

`chat_persona.md` is the one persona for every chat turn: the claude -p path
(worker/chat_prompt.py, `--system-prompt`) and the API fast path (task 0135) read it through
`persona()`. Placeholders use `{name}` and are filled with str.format_map (unknown names stay).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

PERSONA_FILE = Path(__file__).with_name("chat_persona.md")


class _Keep(dict):
    def __missing__(self, key: str) -> str:  # an unknown placeholder stays as written
        return "{" + key + "}"


@lru_cache(maxsize=1)
def persona_template() -> str:
    return PERSONA_FILE.read_text(encoding="utf-8").strip()


def persona(**fields: str) -> str:
    """The persona text with its placeholders filled ({agent_label}, {conversation_title})."""
    return persona_template().format_map(_Keep(fields))
