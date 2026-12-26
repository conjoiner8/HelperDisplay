"""Run the helperdisplay simulator without installing the console script.

Usage::

    python scripts/dev_simulator.py --once
    python scripts/dev_simulator.py --config .helperdisplay-dev/config.json

Equivalent to ``python -m helperdisplay --simulator ...``.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from helperdisplay.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(["--simulator", *sys.argv[1:]]))
