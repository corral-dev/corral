"""Claude selection must confirm the session-only result before reporting success."""

from __future__ import annotations

import unittest
from unittest.mock import Mock

from corral.remote.claude_model_switch import select_session_setting

_IDLE = "──────────────────────\n❯\n──────────────────────"
_FOOTER = "s to use this session only · Enter to save · Esc to cancel"
_RECEIPT = "❯ /model\n  ⎿  Set model to Sonnet 5.5 for this session only\n"


def _models(selected: int, *, footer: str = _FOOTER) -> str:
    return (
        "Select model\n"
        "  1. Default (recommended)  Use the default model (currently Sonnet 5.5)\n"
        f"{'❯' if selected == 2 else ' '} 2. Opus    Opus 5.5 · Description\n"
        f"{'❯' if selected == 3 else ' '} 3. Sonnet  Sonnet 5.5 · Description\n"
        + footer
    )


class ClaudeModelSwitchTests(unittest.TestCase):
    def run_picker(self, setting, requested, screens):
        frames = iter(screens)
        current = ""

        def capture():
            nonlocal current
            current = next(frames, current)
            return current

        paste, key = Mock(return_value=True), Mock(return_value=True)
        result = select_session_setting(
            setting, requested, capture=capture, paste=paste, send_key=key,
            timeout=0.04, interval=0.001,
        )
        return result, [call.args[0] for call in paste.call_args_list], [call.args[0] for call in key.call_args_list]

    def test_model_selects_exact_row_with_session_only_key(self):
        self.assertEqual(
            self.run_picker("model", "claude-sonnet-5-5", [_IDLE, _models(2), _models(3), _RECEIPT + _IDLE]),
            (True, ["/model"], ["Enter", "Down", "s"]),
        )

    def test_missing_model_only_closes_owned_picker(self):
        self.assertEqual(
            self.run_picker("model", "claude-haiku-5-5", [_IDLE, _models(2)]),
            (False, ["/model"], ["Enter", "Escape"]),
        )

    def test_default_only_picker_is_never_accepted(self):
        self.assertEqual(
            self.run_picker("model", "claude-sonnet-5-5", [_IDLE, _models(3, footer="Enter to save")]),
            (False, ["/model"], ["Enter"]),
        )

    def test_stale_receipt_does_not_accept_native_confirmation_dialog(self):
        self.assertEqual(
            self.run_picker("model", "claude-sonnet-5-5", [
                _RECEIPT + _IDLE, _models(3), _RECEIPT + "Continue and lose your prompt cache? Enter to confirm",
            ]),
            (False, ["/model"], ["Enter", "s"]),
        )

    def test_effort_checks_caret_and_matches_receipt(self):
        def effort(arrow):
            return f"Effort\n{arrow}\n  low     medium     high     xhigh      max\n" + _FOOTER

        self.assertEqual(
            self.run_picker("effort", "medium", [
                _IDLE, effort(" ─────────────────────▲────"), effort(" ───────────▲───────────────"),
                "  ⎿  Set effort level to medium (this session only): balanced\n" + _IDLE,
            ]),
            (True, ["/effort"], ["Enter", "Left", "s"]),
        )
