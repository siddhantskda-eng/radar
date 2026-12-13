"""Versioned prompt files: `<name>.v<N>.md`. A prompt's id (e.g. "classify.v1") is stored
with every call and every output it produced, so results can be traced to the exact text.
To change a prompt, add a new version file rather than editing an old one."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from importlib.resources import files


@dataclass(frozen=True)
class Prompt:
    id: str
    text: str


@cache
def load_prompt(prompt_id: str) -> Prompt:
    text = files(__name__).joinpath(f"{prompt_id}.md").read_text(encoding="utf-8")
    return Prompt(id=prompt_id, text=text.strip())
