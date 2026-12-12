from __future__ import annotations

import json
from typing import Any

from .config import get_settings


def system_prompt(stage: str) -> str:
    """profile.md + the stage prompt, re-read on every call so edits apply without a restart."""
    d = get_settings().prompts_dir
    profile = (d / "profile.md").read_text()
    stage_text = (d / f"{stage}.md").read_text()
    return f"{profile.strip()}\n\n---\n\n{stage_text.strip()}\n"


def blocks(**sections: Any) -> str:
    """Render labelled input blocks: KEY:\\n<value>. Dicts/lists become pretty JSON; None is skipped."""
    out = []
    for key, value in sections.items():
        if value is None:
            continue
        if isinstance(value, (dict, list)):
            value = json.dumps(value, indent=2, ensure_ascii=False, default=str)
        out.append(f"{key.upper()}:\n{value}".rstrip())
    return "\n\n".join(out)
