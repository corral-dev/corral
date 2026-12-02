#!/usr/bin/env python3
"""Canonical pinned non-PyPI Python dependencies for Corral.

Single source of truth for external Python dependencies installed from GitHub
Releases (``sesskit`` and ``agent-session-control``). Wheel requirements,
Homebrew formula resource blocks, ``[tool.uv.sources]`` entries, digest
verification, and status output are all generated from ``PINS``.

Compatibility shims ``scripts/sesskit_dep.py`` and ``scripts/control_dep.py``
delegate to this module so existing CLI/import callers keep working unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _release_url(repo: str, version: str, filename: str) -> str:
    return f"https://github.com/{repo}/releases/download/v{version}/{filename}"


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``SHA256SUMS`` text into ``{basename: lowercase_sha256}``.

    Handles standard ``<hex>  <path>`` and binary-mode ``<hex> *<path>`` lines,
    normalizing paths like ``dist/foo-1.0.whl`` to their filename.
    """
    digests: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"malformed SHA256SUMS line: {raw_line!r}")
        digest, raw_name = parts[0], parts[1].strip()
        if raw_name.startswith("*"):
            raw_name = raw_name[1:].strip()
        if not _SHA256_RE.match(digest):
            raise ValueError(f"invalid sha256 in SHA256SUMS: {digest!r}")
        filename = PurePosixPath(raw_name).name
        if not filename:
            raise ValueError(f"empty filename in SHA256SUMS line: {raw_line!r}")
        digests[filename] = digest.lower()
    return digests


def _download_bytes(url: str, *, user_agent: str = "corral-dep-pins") -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    last_err: Exception | None = None
    for _ in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except Exception as exc:  # noqa: BLE001 - retry transient CDN/TLS blips
            last_err = exc
    raise RuntimeError(f"download failed: {url} ({last_err})")


def fetch_sha256sums(
    url: str,
    *,
    fetch_bytes: Callable[[str], bytes] | None = None,
    user_agent: str = "corral-dep-pins",
) -> dict[str, str]:
    """Download and parse an upstream ``SHA256SUMS`` asset."""
    reader = fetch_bytes or (lambda target: _download_bytes(target, user_agent=user_agent))
    raw = reader(url).decode("utf-8")
    return parse_sha256sums(raw)


@dataclass(frozen=True)
class ArtifactSpec:
    label: str
    name: str
    url: str
    sha256: str


@dataclass(frozen=True)
class DependencyPin:
    key: str
    package: str
    version: str
    repo: str
    pure_wheel: ArtifactSpec | None = None
    macos_wheel: ArtifactSpec | None = None
    sdist: ArtifactSpec | None = None
    sha256sums_url: str | None = None
    requires_python: str | None = None
    local_repo_dirname: str | None = None

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @property
    def requires(self) -> str:
        return f"{self.package}>={self.version}"

    @property
    def published(self) -> bool:
        return bool(self.pure_wheel and self.pure_wheel.url and self.pure_wheel.sha256)

    def _require_published(self) -> ArtifactSpec:
        if not self.published or self.pure_wheel is None:
            raise RuntimeError(
                f"{self.package} {self.version} has no published artifact yet; "
                "publish the versioned wheel first before deriving install metadata."
            )
        return self.pure_wheel

    def select_wheel(self, platform_name: str | None = None) -> ArtifactSpec:
        pure = self._require_published()
        plat = sys.platform if platform_name is None else platform_name
        if plat == "darwin" and self.macos_wheel is not None:
            return self.macos_wheel
        return pure

    def all_artifacts(self) -> tuple[ArtifactSpec, ...]:
        return tuple(a for a in (self.macos_wheel, self.pure_wheel, self.sdist) if a is not None)

    def wheel_requirement(self, platform_name: str | None = None) -> str:
        """PEP 508 direct reference with sha256 digest for pip."""
        wheel = self.select_wheel(platform_name)
        return f"{self.package} @ {wheel.url}#sha256={wheel.sha256}"

    def homebrew_resource_block(self) -> str:
        """Ruby ``resource`` block(s) for the Homebrew formula generator."""
        pure = self._require_published()
        if self.macos_wheel is not None:
            return (
                "  on_macos do\n"
                f'    resource "{self.package}" do\n'
                f'      url "{self.macos_wheel.url}"\n'
                f'      sha256 "{self.macos_wheel.sha256}"\n'
                "    end\n"
                "  end\n"
                "  on_linux do\n"
                f'    resource "{self.package}" do\n'
                f'      url "{pure.url}"\n'
                f'      sha256 "{pure.sha256}"\n'
                "    end\n"
                "  end"
            )
        return (
            f'  resource "{self.package}" do\n'
            f'    url "{pure.url}"\n'
            f'    sha256 "{pure.sha256}"\n'
            "  end"
        )

    def uv_source_entry(self) -> str:
        """Single entry inside ``[tool.uv.sources]``."""
        pure = self._require_published()
        if self.macos_wheel is not None:
            return (
                f"{self.package} = [\n"
                f'  {{ url = "{self.macos_wheel.url}", marker = "sys_platform == \'darwin\'" }},\n'
                f'  {{ url = "{pure.url}", marker = "sys_platform != \'darwin\'" }},\n'
                "]"
            )
        return f'{self.package} = {{ url = "{pure.url}" }}'

    def uv_source_table(self) -> str:
        """Complete ``[tool.uv.sources]`` section for this pin alone."""
        return f"[tool.uv.sources]\n{self.uv_source_entry()}\n"

    def status_dict(self, platform_name: str | None = None) -> dict[str, object]:
        wheel = self.select_wheel(platform_name) if self.published else None
        payload: dict[str, object] = {
            "package": self.package,
            "version": self.version,
            "published": self.published,
            "requires": self.requires,
            "wheel_url": wheel.url if wheel else None,
            "wheel_sha256": wheel.sha256 if wheel else None,
            "wheel_requirement": self.wheel_requirement(platform_name) if self.published else None,
        }
        if self.sdist is not None:
            payload["sdist_url"] = self.sdist.url
            payload["sdist_sha256"] = self.sdist.sha256
        if self.sha256sums_url is not None:
            payload["sha256sums_url"] = self.sha256sums_url
        return payload

    def status_line(self, platform_name: str | None = None) -> str:
        info = self.status_dict(platform_name)
        return (
            f"package={info['package']} version={info['version']} "
            f"published={info['published']} url={info['wheel_url']} sha256={info['wheel_sha256']}"
        )

    def with_sha256sums(self, sums: str | Mapping[str, str]) -> DependencyPin:
        """Return a copy with artifact digests populated from an upstream ``SHA256SUMS``."""
        mapping = parse_sha256sums(sums) if isinstance(sums, str) else dict(sums)

        def _update(artifact: ArtifactSpec | None) -> ArtifactSpec | None:
            if artifact is None:
                return None
            if artifact.name not in mapping:
                raise KeyError(f"{artifact.name} missing from SHA256SUMS")
            return replace(artifact, sha256=mapping[artifact.name])

        return replace(
            self,
            pure_wheel=_update(self.pure_wheel),
            macos_wheel=_update(self.macos_wheel),
            sdist=_update(self.sdist),
        )

    def test_wheel_path(self, library_root: str | None = None) -> str:
        """Newest locally built wheel for DEV TESTING ONLY (never manifests/pins)."""
        if library_root is None:
            if not self.local_repo_dirname:
                raise RuntimeError(f"no local checkout configured for {self.package}")
            here = Path(__file__).resolve()  # <corral>/cli/scripts/dep_pins.py
            library_root = str(here.parents[3] / self.local_repo_dirname)
        candidates = sorted(Path(library_root, "dist").glob(f"{self.package.replace('-', '_')}-*.whl"))
        if not candidates:
            raise RuntimeError(
                f"no local {self.package} wheel under {library_root}/dist; "
                "build one with `python -m build` in the library checkout first. "
                "This path is dev-testing only and must never enter manifests or pins."
            )
        return str(candidates[-1])

    def verify_published_digests(
        self,
        *,
        fetch_bytes: Callable[[str], bytes] | None = None,
    ) -> None:
        """Verify pinned digests against upstream ``SHA256SUMS`` (when available) and bytes."""
        self._require_published()
        ua = f"corral-{self.key}-dep"
        reader = fetch_bytes or (lambda target: _download_bytes(target, user_agent=ua))
        errors: list[str] = []

        if self.sha256sums_url is not None:
            sums = fetch_sha256sums(self.sha256sums_url, fetch_bytes=reader, user_agent=ua)
            for artifact in self.all_artifacts():
                upstream = sums.get(artifact.name)
                if upstream is None:
                    errors.append(f"{artifact.label} missing from SHA256SUMS: {artifact.name}")
                elif upstream != artifact.sha256:
                    errors.append(
                        f"{artifact.label} SHA256SUMS mismatch: "
                        f"upstream {upstream}, pinned {artifact.sha256}"
                    )

        for artifact in self.all_artifacts():
            actual = hashlib.sha256(reader(artifact.url)).hexdigest()
            if actual != artifact.sha256:
                errors.append(f"{artifact.label} sha256 mismatch: got {actual}, want {artifact.sha256}")

        if errors:
            raise RuntimeError("; ".join(errors))


# --- single source of truth -------------------------------------------------
_SESSKIT_VERSION = "0.3.18"
_SESSKIT_REPO = "x0c/sesskit"
_SESSKIT_MACOS_NAME = (
    f"sesskit-{_SESSKIT_VERSION}-cp310-abi3-"
    "macosx_10_12_x86_64.macosx_11_0_arm64.macosx_10_12_universal2.whl"
)
_SESSKIT_PURE_NAME = f"sesskit-{_SESSKIT_VERSION}-py3-none-any.whl"
_SESSKIT_SDIST_NAME = f"sesskit-{_SESSKIT_VERSION}.tar.gz"

SESSKIT = DependencyPin(
    key="sesskit",
    package="sesskit",
    version=_SESSKIT_VERSION,
    repo=_SESSKIT_REPO,
    macos_wheel=ArtifactSpec(
        label="macos wheel",
        name=_SESSKIT_MACOS_NAME,
        url=_release_url(_SESSKIT_REPO, _SESSKIT_VERSION, _SESSKIT_MACOS_NAME),
        sha256="392723a29d0a5ad43f34091cc40a3fecbaa4f95a866233558d1a5bf096b0f572",
    ),
    pure_wheel=ArtifactSpec(
        label="pure wheel",
        name=_SESSKIT_PURE_NAME,
        url=_release_url(_SESSKIT_REPO, _SESSKIT_VERSION, _SESSKIT_PURE_NAME),
        sha256="4dbaba47e103f900d4056ca23da5305e30e5bc42db4cf93d630d3d52956f935d",
    ),
    sdist=ArtifactSpec(
        label="sdist",
        name=_SESSKIT_SDIST_NAME,
        url=_release_url(_SESSKIT_REPO, _SESSKIT_VERSION, _SESSKIT_SDIST_NAME),
        sha256="092fd2f600261efc9f34a8dad51201902a3a64b1187ab5dda8a6252d93fe157d",
    ),
    # x0c/sesskit v0.3.18 does not publish a SHA256SUMS asset.
    sha256sums_url=None,
)

_CONTROL_VERSION = "0.1.5"
_CONTROL_REPO = "x0c/agent-session-control"
_CONTROL_WHEEL_NAME = f"agent_session_control-{_CONTROL_VERSION}-py3-none-any.whl"

CONTROL = DependencyPin(
    key="control",
    package="agent-session-control",
    version=_CONTROL_VERSION,
    repo=_CONTROL_REPO,
    pure_wheel=ArtifactSpec(
        label="wheel",
        name=_CONTROL_WHEEL_NAME,
        url=_release_url(_CONTROL_REPO, _CONTROL_VERSION, _CONTROL_WHEEL_NAME),
        sha256="5d06e6ad0207646f953d2c32fbe84d79c12947085d09fb5360995bca6cabbba4",
    ),
    sha256sums_url=_release_url(_CONTROL_REPO, _CONTROL_VERSION, "SHA256SUMS"),
    requires_python=">=3.10,<3.15",
    local_repo_dirname="AgentSessionControl",
)

PINS: dict[str, DependencyPin] = {
    SESSKIT.key: SESSKIT,
    CONTROL.key: CONTROL,
}


def get_pin(name: str) -> DependencyPin:
    """Look up a pin by key (``sesskit``, ``control``) or package name."""
    if name in PINS:
        return PINS[name]
    for pin in PINS.values():
        if pin.package == name:
            return pin
    raise KeyError(f"unknown dependency pin: {name!r}")


def combined_uv_source_table(pins: tuple[DependencyPin, ...] | None = None) -> str:
    """Combined ``[tool.uv.sources]`` block for all published pins."""
    selected = tuple(PINS.values()) if pins is None else pins
    entries = [pin.uv_source_entry() for pin in selected if pin.published]
    return "[tool.uv.sources]\n" + "\n".join(entries) + "\n"


def combined_homebrew_resource_blocks(pins: tuple[DependencyPin, ...] | None = None) -> str:
    """Combined Homebrew ``resource`` blocks for all published pins."""
    selected = tuple(PINS.values()) if pins is None else pins
    blocks = [pin.homebrew_resource_block() for pin in selected if pin.published]
    return "\n\n".join(blocks)


def verify_all_published(
    pins: tuple[DependencyPin, ...] | None = None,
    *,
    fetch_bytes: Callable[[str], bytes] | None = None,
) -> None:
    """Verify digests for all published pins."""
    selected = tuple(PINS.values()) if pins is None else pins
    for pin in selected:
        if pin.published:
            pin.verify_published_digests(fetch_bytes=fetch_bytes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "field",
        nargs="?",
        choices=(
            "status",
            "json",
            "wheel-requirement",
            "uv-source-table",
            "homebrew-resources",
            "verify",
        ),
        default="status",
        help="Output to generate from the canonical pin table (default: status)",
    )
    parser.add_argument(
        "--dep",
        choices=(*PINS.keys(), "all"),
        default="all",
        help="Target dependency pin (default: all)",
    )
    parser.add_argument(
        "--platform",
        default=None,
        help="Override sys.platform when selecting platform-specific wheels",
    )
    args = parser.parse_args(argv)
    targets = tuple(PINS.values()) if args.dep == "all" else (get_pin(args.dep),)

    if args.field == "status":
        for pin in targets:
            print(pin.status_line(args.platform))
        return 0 if all(pin.published for pin in targets) else 3
    if args.field == "json":
        if args.dep == "all":
            payload: object = {pin.key: pin.status_dict(args.platform) for pin in targets}
        else:
            payload = targets[0].status_dict(args.platform)
        print(json.dumps(payload, indent=2))
        return 0
    if args.field == "wheel-requirement":
        for pin in targets:
            print(pin.wheel_requirement(args.platform))
        return 0
    if args.field == "uv-source-table":
        print(combined_uv_source_table(targets), end="")
        return 0
    if args.field == "homebrew-resources":
        print(combined_homebrew_resource_blocks(targets))
        return 0
    try:
        verify_all_published(targets)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    print("ok " + ", ".join(f"{pin.package} {pin.version}" for pin in targets if pin.published))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
