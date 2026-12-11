"""Pytest bootstrap for the src-layout project when PYTHONPATH is not preset.

The documented test invocation is ``PYTHONPATH=src python3 -m pytest``; this
conftest only makes plain ``pytest`` from the repository root work as well.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
