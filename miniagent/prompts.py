"""Packaged policy text. Dynamic environment and wire formats stay in code."""
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=8)
def instruction(name):
    return (Path(__file__).with_name("prompts") / f"{name}.md").read_text(encoding="utf-8").rstrip()
