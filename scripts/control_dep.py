#!/usr/bin/env python3
"""Compatibility entrypoint for the canonical agent-session-control pin in ``dep_pins.py``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import dep_pins  # noqa: E402

_PIN = dep_pins.CONTROL

VERSION = _PIN.version
PACKAGE = _PIN.package
WHEEL_URL: str | None = _PIN.pure_wheel.url if _PIN.pure_wheel else None
WHEEL_SHA256: str | None = _PIN.pure_wheel.sha256 if _PIN.pure_wheel else None
REQUIRES = _PIN.requires
REQUIRES_PYTHON = _PIN.requires_python or ""


def published() -> bool:
    return _PIN.published


def status() -> dict[str, object]:
    return {
        "package": PACKAGE,
        "version": VERSION,
        "published": published(),
        "wheel_url": WHEEL_URL,
        "wheel_sha256": WHEEL_SHA256,
        "requires": REQUIRES,
    }


def wheel_requirement() -> str:
    return _PIN.wheel_requirement()


def homebrew_resource_block() -> str:
    return _PIN.homebrew_resource_block()


def uv_source_table() -> str:
    return _PIN.uv_source_table()


def test_wheel_path(library_root: str | None = None) -> str:
    return _PIN.test_wheel_path(library_root)


def verify_published_digests() -> None:
    _PIN.verify_published_digests()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="agent-session-control dependency pin")
    parser.add_argument(
        "field",
        nargs="?",
        choices=["status", "json", "wheel-requirement", "requirement", "uv-source-table", "verify", "test-wheel"],
        default="status",
        help="Which pin field to print (default: status)",
    )
    parser.add_argument("--library-root", default=None, help="Library checkout root (test-wheel only)")
    args = parser.parse_args(argv)
    if args.field == "status":
        print(_PIN.status_line())
        return 0 if _PIN.published else 3
    if args.field == "json":
        print(json.dumps(status()))
        return 0
    if args.field in ("wheel-requirement", "requirement"):
        print(wheel_requirement())
        return 0
    if args.field == "uv-source-table":
        print(uv_source_table(), end="")
        return 0
    if args.field == "verify":
        verify_published_digests()
        print("digests ok")
        return 0
    print(test_wheel_path(args.library_root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
