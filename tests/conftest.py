"""Shared pytest setup: make the skill's scripts importable."""
from __future__ import annotations

import os
import sys

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "skills", "legacy-windows-disk-search", "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)
