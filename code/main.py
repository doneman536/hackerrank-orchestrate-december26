"""Top-level CLI entry point executing the full Phase 1–6 campaign orchestration pipeline."""

from __future__ import annotations

from pathlib import Path
import sys

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from evaluation.main import main

if __name__ == "__main__":
    raise SystemExit(main())
