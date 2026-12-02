"""Unit tests for canonical dependency pins (scripts/dep_pins.py) and shims."""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import io
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import control_dep  # noqa: E402
import dep_pins  # noqa: E402
import sesskit_dep  # noqa: E402


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Sha256SumsParsingTests(unittest.TestCase):
    def test_parses_standard_binary_and_prefixed_entries(self) -> None:
        h1 = "a" * 64
        h2 = "B" * 64
        text = (
            "# release checksums\n"
            f"{h1}  dist/agent_session_control-0.1.5-py3-none-any.whl\n"
            f"{h2} *./agent_session_control-0.1.5.tar.gz\n"
            "\n"
        )
        parsed = dep_pins.parse_sha256sums(text)
        self.assertEqual(
            parsed,
            {
                "agent_session_control-0.1.5-py3-none-any.whl": h1,
                "agent_session_control-0.1.5.tar.gz": h2.lower(),
            },
        )

    def test_rejects_malformed_lines_and_invalid_hex(self) -> None:
        with self.assertRaises(ValueError):
            dep_pins.parse_sha256sums("not-a-valid-line\n")
        with self.assertRaises(ValueError):
            dep_pins.parse_sha256sums("deadbeef  wheel.whl\n")


class PinPropagationTests(unittest.TestCase):
    def test_changing_single_pin_updates_all_generated_consumer_outputs(self) -> None:
        new_mac_sha = _sha256(b"mac-wheel-9.9.9")
        new_pure_sha = _sha256(b"pure-wheel-9.9.9")
        new_sdist_sha = _sha256(b"sdist-9.9.9")
        sums_text = (
            f"{new_mac_sha}  dist/sesskit-9.9.9-cp310-abi3-macosx_10_12_universal2.whl\n"
            f"{new_pure_sha}  dist/sesskit-9.9.9-py3-none-any.whl\n"
            f"{new_sdist_sha}  dist/sesskit-9.9.9.tar.gz\n"
        )
        bumped = dep_pins.DependencyPin(
            key="sesskit",
            package="sesskit",
            version="9.9.9",
            repo="x0c/sesskit",
            macos_wheel=dep_pins.ArtifactSpec(
                label="macos wheel",
                name="sesskit-9.9.9-cp310-abi3-macosx_10_12_universal2.whl",
                url="https://github.com/x0c/sesskit/releases/download/v9.9.9/sesskit-9.9.9-cp310-abi3-macosx_10_12_universal2.whl",
                sha256="",
            ),
            pure_wheel=dep_pins.ArtifactSpec(
                label="pure wheel",
                name="sesskit-9.9.9-py3-none-any.whl",
                url="https://github.com/x0c/sesskit/releases/download/v9.9.9/sesskit-9.9.9-py3-none-any.whl",
                sha256="",
            ),
            sdist=dep_pins.ArtifactSpec(
                label="sdist",
                name="sesskit-9.9.9.tar.gz",
                url="https://github.com/x0c/sesskit/releases/download/v9.9.9/sesskit-9.9.9.tar.gz",
                sha256="",
            ),
            sha256sums_url="https://github.com/x0c/sesskit/releases/download/v9.9.9/SHA256SUMS",
        ).with_sha256sums(sums_text)

        self.assertEqual(bumped.requires, "sesskit>=9.9.9")
        self.assertEqual(
            bumped.wheel_requirement("darwin"),
            f"sesskit @ https://github.com/x0c/sesskit/releases/download/v9.9.9/"
            f"sesskit-9.9.9-cp310-abi3-macosx_10_12_universal2.whl#sha256={new_mac_sha}",
        )
        self.assertEqual(
            bumped.wheel_requirement("linux"),
            f"sesskit @ https://github.com/x0c/sesskit/releases/download/v9.9.9/"
            f"sesskit-9.9.9-py3-none-any.whl#sha256={new_pure_sha}",
        )

        brew = dep_pins.combined_homebrew_resource_blocks((bumped, dep_pins.CONTROL))
        self.assertIn(new_mac_sha, brew)
        self.assertIn(new_pure_sha, brew)
        self.assertIn("v9.9.9/sesskit-9.9.9-cp310-abi3-macosx_10_12_universal2.whl", brew)
        self.assertIn('resource "agent-session-control"', brew)

        uv_table = dep_pins.combined_uv_source_table((bumped, dep_pins.CONTROL))
        self.assertIn("v9.9.9/sesskit-9.9.9-cp310-abi3-macosx_10_12_universal2.whl", uv_table)
        self.assertIn("v9.9.9/sesskit-9.9.9-py3-none-any.whl", uv_table)
        self.assertIn(dep_pins.CONTROL.pure_wheel.url, uv_table)  # type: ignore[union-attr]

        status = bumped.status_dict("linux")
        self.assertEqual(status["version"], "9.9.9")
        self.assertEqual(status["wheel_sha256"], new_pure_sha)
        self.assertEqual(status["sdist_sha256"], new_sdist_sha)
        self.assertIn("version=9.9.9", bumped.status_line("linux"))
        self.assertIn(new_pure_sha, bumped.status_line("linux"))

    def test_with_sha256sums_fails_when_artifact_missing(self) -> None:
        with self.assertRaises(KeyError):
            dep_pins.CONTROL.with_sha256sums("0" * 64 + "  other.whl\n")

    def test_unpublished_pin_refuses_derived_install_outputs(self) -> None:
        unpublished = dep_pins.DependencyPin(
            key="draft",
            package="draft-pkg",
            version="0.0.1",
            repo="x0c/draft-pkg",
        )
        self.assertFalse(unpublished.published)
        self.assertEqual(unpublished.status_dict()["published"], False)
        with self.assertRaises(RuntimeError):
            unpublished.wheel_requirement()
        with self.assertRaises(RuntimeError):
            unpublished.homebrew_resource_block()
        with self.assertRaises(RuntimeError):
            unpublished.uv_source_table()
        with self.assertRaises(RuntimeError):
            unpublished.verify_published_digests()


class DigestVerificationTests(unittest.TestCase):
    def test_verify_succeeds_with_matching_sha256sums_and_bytes(self) -> None:
        wheel_bytes = b"control-wheel-bytes"
        wheel_sha = _sha256(wheel_bytes)
        wheel_name = "agent_session_control-0.2.0-py3-none-any.whl"
        wheel_url = f"https://example.invalid/{wheel_name}"
        sums_url = "https://example.invalid/SHA256SUMS"
        sums_bytes = f"{wheel_sha}  dist/{wheel_name}\n".encode()

        pin = dep_pins.DependencyPin(
            key="control",
            package="agent-session-control",
            version="0.2.0",
            repo="x0c/agent-session-control",
            pure_wheel=dep_pins.ArtifactSpec("wheel", wheel_name, wheel_url, wheel_sha),
            sha256sums_url=sums_url,
        )
        responses = {sums_url: sums_bytes, wheel_url: wheel_bytes}
        pin.verify_published_digests(fetch_bytes=responses.__getitem__)

    def test_verify_fails_on_downloaded_byte_mismatch(self) -> None:
        wheel_name = "sesskit-0.3.18-py3-none-any.whl"
        wheel_url = f"https://example.invalid/{wheel_name}"
        pin = dep_pins.DependencyPin(
            key="sesskit",
            package="sesskit",
            version="0.3.18",
            repo="x0c/sesskit",
            pure_wheel=dep_pins.ArtifactSpec("pure wheel", wheel_name, wheel_url, _sha256(b"expected")),
            sha256sums_url=None,
        )
        with self.assertRaisesRegex(RuntimeError, "sha256 mismatch"):
            pin.verify_published_digests(fetch_bytes=lambda _url: b"tampered")

    def test_verify_fails_when_upstream_sha256sums_disagrees_or_omits_artifact(self) -> None:
        wheel_bytes = b"wheel-bytes"
        wheel_sha = _sha256(wheel_bytes)
        wheel_name = "agent_session_control-0.2.0-py3-none-any.whl"
        wheel_url = f"https://example.invalid/{wheel_name}"
        sums_url = "https://example.invalid/SHA256SUMS"
        pin = dep_pins.DependencyPin(
            key="control",
            package="agent-session-control",
            version="0.2.0",
            repo="x0c/agent-session-control",
            pure_wheel=dep_pins.ArtifactSpec("wheel", wheel_name, wheel_url, wheel_sha),
            sha256sums_url=sums_url,
        )

        bad_sums = {sums_url: f"{'0' * 64}  dist/{wheel_name}\n".encode(), wheel_url: wheel_bytes}
        with self.assertRaisesRegex(RuntimeError, "SHA256SUMS mismatch"):
            pin.verify_published_digests(fetch_bytes=bad_sums.__getitem__)

        missing_sums = {sums_url: f"{wheel_sha}  dist/other.whl\n".encode(), wheel_url: wheel_bytes}
        with self.assertRaisesRegex(RuntimeError, "missing from SHA256SUMS"):
            pin.verify_published_digests(fetch_bytes=missing_sums.__getitem__)


class ConsumerAgreementTests(unittest.TestCase):
    def test_pyproject_homebrew_and_install_sh_agree_with_canonical_table(self) -> None:
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(dep_pins.combined_uv_source_table().strip(), pyproject)
        for pin in dep_pins.PINS.values():
            self.assertIn(f'"{pin.requires}"', pyproject)

        homebrew_formula = importlib.import_module("homebrew_formula")
        self.assertIn(dep_pins.combined_homebrew_resource_blocks(), homebrew_formula.RESOURCES)

        install_sh = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn(dep_pins.SESSKIT.wheel_requirement("darwin"), install_sh)
        self.assertIn(dep_pins.SESSKIT.wheel_requirement("linux"), install_sh)
        self.assertIn(dep_pins.CONTROL.wheel_requirement(), install_sh)

    def test_compatibility_shims_match_canonical_pins(self) -> None:
        self.assertEqual(sesskit_dep.VERSION, dep_pins.SESSKIT.version)
        self.assertEqual(sesskit_dep.wheel_requirement("darwin"), dep_pins.SESSKIT.wheel_requirement("darwin"))
        self.assertEqual(sesskit_dep.wheel_requirement("linux"), dep_pins.SESSKIT.wheel_requirement("linux"))
        self.assertEqual(sesskit_dep.homebrew_resource_block(), dep_pins.SESSKIT.homebrew_resource_block())
        self.assertEqual(sesskit_dep.uv_source_table(), dep_pins.SESSKIT.uv_source_table())

        self.assertEqual(control_dep.VERSION, dep_pins.CONTROL.version)
        self.assertEqual(control_dep.wheel_requirement(), dep_pins.CONTROL.wheel_requirement())
        self.assertEqual(control_dep.homebrew_resource_block(), dep_pins.CONTROL.homebrew_resource_block())
        self.assertEqual(control_dep.uv_source_table(), dep_pins.CONTROL.uv_source_table())

    def test_cli_entrypoints_emit_matching_outputs(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = dep_pins.main(["uv-source-table"])
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), dep_pins.combined_uv_source_table())

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = dep_pins.main(["json", "--dep", "control"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["wheel_sha256"], control_dep.WHEEL_SHA256)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = sesskit_dep.main(["wheel-requirement"])
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue().strip(), dep_pins.SESSKIT.wheel_requirement())

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = control_dep.main(["status"])
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue().strip(), dep_pins.CONTROL.status_line())


if __name__ == "__main__":
    unittest.main()
