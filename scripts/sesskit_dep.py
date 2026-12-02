#!/usr/bin/env python3
"""Compatibility entrypoint for the canonical SessKit pin in ``dep_pins.py``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import dep_pins  # noqa: E402

_PIN = dep_pins.SESSKIT
assert _PIN.pure_wheel is not None and _PIN.macos_wheel is not None and _PIN.sdist is not None

VERSION = _PIN.version
TAG = _PIN.tag
REPO = _PIN.repo
PURE_WHEEL_NAME = _PIN.pure_wheel.name
PURE_WHEEL_URL = _PIN.pure_wheel.url
PURE_WHEEL_SHA256 = _PIN.pure_wheel.sha256
MACOS_WHEEL_NAME = _PIN.macos_wheel.name
MACOS_WHEEL_URL = _PIN.macos_wheel.url
MACOS_WHEEL_SHA256 = _PIN.macos_wheel.sha256
SDIST_NAME = _PIN.sdist.name
SDIST_URL = _PIN.sdist.url
SDIST_SHA256 = _PIN.sdist.sha256
REQUIRES = _PIN.requires


def _select_wheel(platform_name: str | None = None) -> tuple[str, str, str]:
    wheel = _PIN.select_wheel(platform_name)
    return wheel.name, wheel.url, wheel.sha256


WHEEL_NAME, WHEEL_URL, WHEEL_SHA256 = _select_wheel()


def wheel_requirement(platform_name: str | None = None) -> str:
    return _PIN.wheel_requirement(platform_name)


def homebrew_resource_block() -> str:
    return _PIN.homebrew_resource_block()


def uv_source_table() -> str:
    return _PIN.uv_source_table()


def verify_published_digests() -> None:
    try:
        _PIN.verify_published_digests()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "field",
        nargs="?",
        choices=(
            "version",
            "requires",
            "wheel-url",
            "wheel-sha256",
            "sdist-url",
            "sdist-sha256",
            "wheel-requirement",
            "uv-source-table",
            "json",
            "verify",
        ),
        default="wheel-requirement",
        help="Which pin field to print (default: wheel-requirement for pip)",
    )
    args = parser.parse_args(argv)
    if args.field == "version":
        print(VERSION)
    elif args.field == "requires":
        print(REQUIRES)
    elif args.field == "wheel-url":
        print(WHEEL_URL)
    elif args.field == "wheel-sha256":
        print(WHEEL_SHA256)
    elif args.field == "sdist-url":
        print(SDIST_URL)
    elif args.field == "sdist-sha256":
        print(SDIST_SHA256)
    elif args.field == "wheel-requirement":
        print(wheel_requirement())
    elif args.field == "uv-source-table":
        print(uv_source_table(), end="")
    elif args.field == "json":
        json.dump(
            {
                "version": VERSION,
                "requires": REQUIRES,
                "wheel_url": WHEEL_URL,
                "wheel_sha256": WHEEL_SHA256,
                "sdist_url": SDIST_URL,
                "sdist_sha256": SDIST_SHA256,
                "wheel_requirement": wheel_requirement(),
            },
            sys.stdout,
            indent=2,
        )
        print()
    elif args.field == "verify":
        verify_published_digests()
        print(f"ok sesskit {VERSION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
