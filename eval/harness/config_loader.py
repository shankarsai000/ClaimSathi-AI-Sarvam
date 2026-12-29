"""Dependency-free simple YAML mapping loader for CI/eval configs."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _strip_comment(line: str) -> str:
    in_quotes = False
    quote_char = ""
    for i, ch in enumerate(line):
        if ch in ('"', "'") and (i == 0 or line[i - 1] != "\\"):
            if not in_quotes:
                in_quotes = True
                quote_char = ch
            elif quote_char == ch:
                in_quotes = False
        elif ch == "#" and not in_quotes:
            return line[:i]
    return line


def _parse_scalar(val: str) -> Any:
    s = val.strip()
    if s in ("true", "True"):
        return True
    if s in ("false", "False"):
        return False
    if s in ("null", "None", "~", ""):
        return None
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    try:
        if "." in s or "e" in s.lower():
            return float(s)
        return int(s)
    except ValueError:
        return s


def load_simple_yaml(path: Path) -> dict[str, Any]:
    """Parse indented YAML mappings/lists without requiring PyYAML."""
    lines: list[tuple[int, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        clean = _strip_comment(raw).rstrip()
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        lines.append((indent, clean.strip()))

    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for i, (indent, text) in enumerate(lines):
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if text.startswith("- "):
            item_str = text[2:].strip()
            if not isinstance(parent, list):
                continue
            if ":" in item_str:
                k, v = item_str.split(":", 1)
                obj: dict[str, Any] = {k.strip(): _parse_scalar(v)}
                parent.append(obj)
                stack.append((indent + 2, obj))
            else:
                parent.append(_parse_scalar(item_str))
            continue

        if ":" not in text:
            continue
        key, val_part = text.split(":", 1)
        key = key.strip()
        val_str = val_part.strip()

        if val_str == "":
            next_is_list = (
                i + 1 < len(lines)
                and lines[i + 1][0] > indent
                and lines[i + 1][1].startswith("- ")
            )
            container: Any = [] if next_is_list else {}
            if isinstance(parent, dict):
                parent[key] = container
            stack.append((indent, container))
        else:
            if isinstance(parent, dict):
                parent[key] = _parse_scalar(val_str)

    return root
