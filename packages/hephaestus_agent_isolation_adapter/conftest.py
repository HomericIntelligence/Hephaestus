"""Make the src layout importable for the package tests."""

import os
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
# CLI behavior tests start a fresh interpreter. Give that interpreter the same
# package source root instead of requiring a prior package installation.
_existing = os.environ.get("PYTHONPATH")
os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, (str(_SRC), _existing)))
