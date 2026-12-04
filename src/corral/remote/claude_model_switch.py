"""Drive only Claude's verified, session-scoped native pickers."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass

_SESSION_ONLY = "s to use this session only"
_MODEL_ROW = re.compile(r"^\s*(❯)?\s*(\d+)\.\s+(\S.*?)\s{2,}(\S.*)$")
_MODEL_ID = re.compile(r"claude-(opus|sonnet|haiku|fable)-(\d+)-(\d+)$")
_EFFORT = re.compile(r"\b(?:low|medium|high|xhigh|max|auto)\b")


@dataclass(frozen=True)
class _Picker:
    choices: tuple[tuple[str, ...], ...]
    selected: int


def _model_picker(lines: list[str]) -> _Picker | None:
    choices = []
    selected = []
    for line in lines:
        row = _MODEL_ROW.fullmatch(line)
        if not row:
            continue
        marker, _, title, detail = row.groups()
        title = title.removesuffix(" ✔")
        names = [title.casefold()]
        # A family alias row names its exact generation in the description.
        # The separate Default row must never match the same model.
        if title.casefold() in {"opus", "sonnet", "haiku", "fable"}:
            version = re.match(rf"{title} \d+\.\d+(?=\s|$)", detail, re.IGNORECASE)
            if version:
                names.append(version[0].casefold())
        if marker:
            selected.append(len(choices))
        choices.append(tuple(names))
    return _Picker(tuple(choices), selected[0]) if len(selected) == 1 else None


def _effort_picker(lines: list[str]) -> _Picker | None:
    for index, line in enumerate(lines[:-1]):
        if "▲" not in line:
            continue
        caret = line.index("▲")
        labels = list(_EFFORT.finditer(lines[index + 1]))
        if len(labels) < 2:
            return None
        distances = [abs(caret - (label.start() + label.end() - 1) / 2) for label in labels]
        closest = min(distances)
        if distances.count(closest) != 1:
            return None
        return _Picker(tuple((label[0],) for label in labels), distances.index(closest))
    return None


def _picker(screen: str, setting: str) -> _Picker | None:
    lines = [line.rstrip() for line in screen.splitlines() if line.strip()]
    if not lines or _SESSION_ONLY not in lines[-1]:
        return None
    title = "Select model" if setting == "model" else "Effort"
    headings = [index for index, line in enumerate(lines) if line.strip() == title]
    if not headings:
        return None
    rows = lines[headings[-1] + 1:-1]
    return _model_picker(rows) if setting == "model" else _effort_picker(rows)


def _target_names(setting: str, requested: str) -> set[str]:
    names = {requested.casefold()}
    if setting == "model" and (match := _MODEL_ID.fullmatch(requested.casefold())):
        names.add(f"{match[1]} {match[2]}.{match[3]}")
    return names


def _receipt_count(screen: str, setting: str, names: set[str]) -> int:
    if setting == "model":
        pattern = r"\s*⎿\s+(?:Set model to (.+) for this session only|Kept model as (.+))\s*"
    else:
        pattern = r"\s*⎿\s+Set effort level to (\w+) \(this session only\)(?::.*)?\s*"
    return sum(
        bool((match := re.fullmatch(pattern, line)) and any(
            group is not None and group.casefold() in names for group in match.groups()
        ))
        for line in screen.splitlines()
    )


def select_session_setting(
    setting: str,
    requested: str,
    *,
    capture: Callable[[], str],
    paste: Callable[[str], bool],
    send_key: Callable[[str], bool],
    timeout: float = 3,
    interval: float = 0.08,
) -> bool:
    """Return success only for a fresh receipt for the requested session-only choice."""
    names = _target_names(setting, requested)
    baseline = capture()
    if not baseline or not paste(f"/{setting}") or not send_key("Enter"):
        return False
    deadline = time.monotonic() + timeout

    def wait_for_picker(previous: _Picker | None = None) -> _Picker | None:
        while time.monotonic() < deadline:
            found = _picker(capture(), setting)
            if found is not None and found != previous:
                return found
            time.sleep(interval)
        return None

    current = wait_for_picker()
    while current is not None:
        matches = [index for index, aliases in enumerate(current.choices) if names.intersection(aliases)]
        if len(matches) != 1:
            send_key("Escape")
            return False
        target = matches[0]
        if current.selected == target:
            if not send_key("s"):
                return False
            count = _receipt_count(baseline, setting, names)
            while time.monotonic() < deadline:
                if _receipt_count(capture(), setting, names) > count:
                    return True
                time.sleep(interval)
            # A separate confirmation belongs to the user; do not act on it.
            return False
        backwards = target < current.selected
        key = ("Up" if backwards else "Down") if setting == "model" else ("Left" if backwards else "Right")
        if not send_key(key):
            return False
        next_picker = wait_for_picker(current)
        expected = current.selected + (-1 if backwards else 1)
        if next_picker is None or next_picker.choices != current.choices or next_picker.selected != expected:
            return False
        current = next_picker
    return False
