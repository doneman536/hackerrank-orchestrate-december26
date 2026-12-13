"""Unit tests for standalone personal bug-tracking logger (`debug_logger.py`)."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from debug_logger import (  # noqa: E402
    configure_debug_logger,
    debug_case_context,
    get_debug_logger,
    reset_debug_logger,
)
from tools import EvidenceLogger  # noqa: E402


class TestDebugLogger(unittest.TestCase):
    """Verify independence from EvidenceLogger, context binding, exception traces, and secret scrubbing."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        reset_debug_logger()
        EvidenceLogger.reset()

    def tearDown(self) -> None:
        reset_debug_logger()
        EvidenceLogger.reset()
        self.tmp_dir.cleanup()

    def test_independent_from_evidence_logger_and_writes_tracebacks(self) -> None:
        """Resetting EvidenceLogger never clears or blocks standalone debug logs, and tracebacks persist."""
        log_dir = Path(self.tmp_dir.name)
        configure_debug_logger(log_dir=log_dir, console_level=None, force=True)
        dbg = get_debug_logger("bug_tracker")

        ev_logger = EvidenceLogger()
        ev_logger.set_active_case("case_999")

        with debug_case_context("case_19"):
            dbg.info("Starting diagnostic trace")
            EvidenceLogger.reset()  # Must NOT affect standalone debug_logger!
            try:
                raise RuntimeError("Simulated pipeline failure")
            except RuntimeError:
                dbg.exception("Captured exception cleanly")

        # Restore default after flush check by resetting
        reset_debug_logger()
        log_file = log_dir / "debug.log"
        self.assertTrue(log_file.is_file())
        content = log_file.read_text(encoding="utf-8")
        self.assertIn("| INFO     | case_19 |", content)
        self.assertIn("Starting diagnostic trace", content)
        self.assertIn("Captured exception cleanly", content)
        self.assertIn("RuntimeError: Simulated pipeline failure", content)
        self.assertEqual(EvidenceLogger().get_events(), [])
        self.assertEqual(EvidenceLogger().get_logs(), {})

    def test_secret_redaction_and_context_restore(self) -> None:
        """Scrub GEMINI_API_KEY and AIza/api_key patterns automatically and restore case context cleanly."""
        log_dir = Path(self.tmp_dir.name)
        configure_debug_logger(log_dir=log_dir, console_level=None, level=logging.DEBUG, force=True)
        dbg = get_debug_logger("redaction")

        with patch.dict(os.environ, {"GEMINI_API_KEY": "super-secret-env-key-12345"}):
            with debug_case_context("case_01"):
                dbg.warning(
                    "Auth debug super-secret-env-key-12345 and AIzaSyDummyFakeToken999 api_key=abc123"
                )
            dbg.info("Outside context line")

        reset_debug_logger()
        text = (log_dir / "debug.log").read_text(encoding="utf-8")
        self.assertNotIn("super-secret-env-key-12345", text)
        self.assertNotIn("AIzaSyDummyFakeToken999", text)
        self.assertNotIn("abc123", text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("[REDACTED_SECRET]", text)
        self.assertIn("| INFO     | - |", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
