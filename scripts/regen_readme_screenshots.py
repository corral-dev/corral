#!/usr/bin/env python3
"""Regenerate all Corral README screenshots and GIFs in one command.

Runs:
1. TUI screenshots + animated demo GIF (``cli/docs/screenshots/capture.py``).
2. Native Apple client screenshots for Mac + iPhone in both Light and Dark
   appearances (``apple/scripts/readme-captures/capture.py``), copying them into
   ``cli/docs/screenshots/`` as well.
3. Local README link verification across English, Chinese, and org profile docs.

Examples (run from ``cli/`` or anywhere):
    python3 scripts/regen_readme_screenshots.py
    python3 scripts/regen_readme_screenshots.py --targets mac,iphone --source worktree
    python3 scripts/regen_readme_screenshots.py --targets tui
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

CLI_ROOT = Path(__file__).resolve().parents[1]
REPO_PARENT = CLI_ROOT.parent
APPLE_ROOT = REPO_PARENT / "apple"
VALID_TARGETS = ("tui", "mac", "iphone")


def _tui_command() -> list[str]:
    if shutil.which("uv"):
        return [
            "uv",
            "run",
            "--python",
            "3.12",
            "--with",
            "cairosvg",
            "--with",
            "pillow",
            "python",
            "docs/screenshots/capture.py",
        ]
    venv_py = CLI_ROOT / ".venv" / "bin" / "python"
    py = str(venv_py) if venv_py.is_file() else sys.executable
    return [py, "docs/screenshots/capture.py"]


def _verify_readme_links() -> list[str]:
    docs = [
        ("corral-tui", CLI_ROOT / "README.md"),
        ("corral-tui", CLI_ROOT / "README.zh-CN.md"),
        ("corral-apple", APPLE_ROOT / "README.md"),
        ("corral-apple", APPLE_ROOT / "README.zh-CN.md"),
        ("corral-tui", CLI_ROOT / "docs" / "organization" / "profile" / "README.md"),
        ("corral-tui", CLI_ROOT / "docs" / "organization" / "profile" / "README.zh-CN.md"),
    ]
    missing: list[str] = []
    for repo, doc in docs:
        if not doc.is_file():
            continue
        text = doc.read_text(encoding="utf-8")
        refs = (
            re.findall(r'(?:src|srcset|href)="([^"]+)"', text)
            + re.findall(r"\]\(([^)]+)\)", text)
        )
        for ref in refs:
            if ref.startswith(("#", "mailto:")):
                continue
            m = re.match(
                r"https://raw\.githubusercontent\.com/corral-dev/(corral-tui|corral-apple)/main/(.+)",
                ref,
            )
            if m:
                target_repo, rel = m.groups()
                base = CLI_ROOT if target_repo == "corral-tui" else APPLE_ROOT
                target = base / rel
                if not target.is_file() or target.stat().st_size == 0:
                    missing.append(f"{doc}: missing {ref}")
            elif not ref.startswith("http"):
                base = CLI_ROOT if repo == "corral-tui" and "organization" in str(doc) else doc.parent
                local = (doc.parent / ref).resolve()
                if not local.exists():
                    # Try repo root for org-profile relative assets checked in profile dir.
                    alt = (base / ref).resolve()
                    if not alt.exists():
                        missing.append(f"{doc}: missing {ref}")
    return missing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--targets",
        default="all",
        help="comma-separated subset of tui, mac, iphone (default: all)",
    )
    parser.add_argument(
        "--source",
        choices=("head", "worktree"),
        default="head",
        help="build Apple clients from committed HEAD (default) or working tree",
    )
    parser.add_argument(
        "--appearance",
        choices=("light", "dark", "both"),
        default="both",
        help="Apple client capture appearance (default: both)",
    )
    parser.add_argument(
        "--shots",
        default="",
        help="comma-separated Apple shot names (e.g. split,terminal,workflows,quotas,sessions,chat)",
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=12.0,
        help="seconds to settle each Mac screenshot before capture (default: 12)",
    )
    parser.add_argument(
        "--no-wallpaper",
        action="store_true",
        help="skip system wallpaper backdrop framing on Mac screenshots",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="retain Apple capture scratch directories for debugging",
    )
    args = parser.parse_args()

    if args.targets.strip().lower() == "all":
        targets = list(VALID_TARGETS)
    else:
        targets = [t.strip().lower() for t in args.targets.split(",") if t.strip()]
        invalid = set(targets) - set(VALID_TARGETS)
        if not targets or invalid:
            parser.error(f"invalid --targets {targets!r}; choose from {', '.join(VALID_TARGETS)} or all")

    results: dict[str, object] = {"targets": targets, "steps": {}}

    if "tui" in targets:
        cmd = _tui_command()
        print(f"[regen] running TUI captures: {' '.join(cmd)}", file=sys.stderr, flush=True)
        subprocess.run(cmd, cwd=CLI_ROOT, check=True)
        results["steps"]["tui"] = "ok"

    apple_clients = [t for t in targets if t in ("mac", "iphone")]
    if apple_clients:
        if sys.platform != "darwin":
            sys.exit("Apple client screenshots require macOS")
        if not APPLE_ROOT.is_dir():
            sys.exit(f"Apple sibling repo not found at {APPLE_ROOT}")
        cmd = [
            sys.executable,
            "scripts/readme-captures/capture.py",
            "--clients",
            ",".join(apple_clients),
            "--appearance",
            args.appearance,
            "--source",
            args.source,
            "--settle",
            str(args.settle),
            "--copy-to",
            str(CLI_ROOT / "docs" / "screenshots"),
        ]
        if args.shots:
            cmd += ["--shots", args.shots]
        if args.no_wallpaper:
            cmd.append("--no-wallpaper")
        if args.keep:
            cmd.append("--keep")
        print(f"[regen] running Apple captures: {' '.join(cmd)}", file=sys.stderr, flush=True)
        subprocess.run(cmd, cwd=APPLE_ROOT, check=True)
        results["steps"]["apple"] = apple_clients

    missing = _verify_readme_links()
    results["missing_links"] = missing
    print(json.dumps(results, indent=2))
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
