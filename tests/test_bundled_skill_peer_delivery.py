"""Contract tests for the bundled skills' peer delivery guidance.

Admission is not delivery: `delivery: accepted` and an automatic report-back
with `state: sent` only mean Corral queued the message locally. The guidance
that teaches callers to confirm each peer run, to expect bounded queues to
expire, and to keep `--ask` answers sender-facing lives in two bundled skills
plus the public-discovery mirror of `corral`. Those copies must not drift into
competing instructions.
"""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUNDLED_SKILL = ROOT / "src" / "corral" / "skills" / "corral" / "SKILL.md"
PUBLIC_MIRROR = ROOT / "skills" / "corral" / "SKILL.md"
A2A_SKILL = ROOT / "plugins" / "a2a" / "skills" / "corral-a2a" / "SKILL.md"

PEER_HEADING = "## 3. Coordinate with parallel agents"

#: Literal CLI values, state names and safety rules the peer workflow must teach.
DELIVERY_CONTRACT = (
    "--until delivered",
    "--timeout 125",
    "native_recorded",
    "rejected",
    "admission",
    "never resend",
)
QUEUE_CONTRACT = ("--on-busy queue", "120")
ASK_CONTRACT = ("--ask", "manual reply", "its own user")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def peer_section(text: str) -> str:
    start = text.index(PEER_HEADING)
    end = text.find("\n## ", start + len(PEER_HEADING))
    return text[start : end if end != -1 else len(text)].strip()


class PeerDeliveryGuidanceTests(unittest.TestCase):
    def test_every_copy_documents_delivery_confirmation(self) -> None:
        for path in (BUNDLED_SKILL, PUBLIC_MIRROR, A2A_SKILL):
            with self.subTest(source=str(path.relative_to(ROOT))):
                text = read(path)
                for literal in (*DELIVERY_CONTRACT, *QUEUE_CONTRACT, *ASK_CONTRACT):
                    self.assertIn(literal, text)

    def test_public_mirror_peer_guidance_matches_the_bundled_skill(self) -> None:
        self.assertEqual(
            peer_section(read(BUNDLED_SKILL)),
            peer_section(read(PUBLIC_MIRROR)),
            "Update src/corral/skills/corral/SKILL.md and skills/corral/SKILL.md together.",
        )


if __name__ == "__main__":
    unittest.main()
