"""Prompts are files in app/llm/prompts/, versioned and reviewed like code.

The version is the file name plus a hash of the text, e.g. "summarise_v1@3fa2c1d0". So even
if someone edits summarise_v1.txt without renaming it, the version still changes, and the
summary cache (M14) can't wrongly reuse a summary made by the old wording.
"""

import hashlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

PROMPTS_DIR = Path(__file__).parent / "prompts"
SUMMARISE = "summarise_v1"  # the prompt the summariser uses; bump to _v2 for big changes


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str  # stored on every summary (events.summary_prompt_version)
    text: str


@cache  # read each file once per process
def load_prompt(name: str) -> Prompt:
    text = (PROMPTS_DIR / f"{name}.txt").read_text(encoding="utf-8").strip()
    digest = hashlib.sha256(text.encode()).hexdigest()[:8]
    return Prompt(name=name, version=f"{name}@{digest}", text=text)
