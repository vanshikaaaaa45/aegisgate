"""Prompt template variable extraction, validation, and rendering helpers."""

from __future__ import annotations

import re
from typing import Any, Optional

_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def extract_prompt_variables(content: str) -> list[str]:
    """Return ordered, deduplicated {{variable}} names found in a prompt template."""
    seen: set[str] = set()
    ordered: list[str] = []
    for match in _VAR_RE.finditer(content or ""):
        name = match.group(1)
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def render_prompt_template(
    content: str,
    variables: Optional[dict[str, Any]] = None,
    required_vars: Optional[list[str]] = None,
) -> str:
    """Validate required variables and substitute {{var}} placeholders."""
    vals = variables or {}
    req = required_vars if required_vars is not None else extract_prompt_variables(content)
    missing = [name for name in req if name not in vals or vals[name] is None or str(vals[name]) == ""]
    if missing:
        raise ValueError(f"Missing required prompt variable(s): {', '.join(missing)}")

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in vals and vals[key] is not None:
            return str(vals[key])
        return match.group(0)

    return _VAR_RE.sub(_replace, content or "")
