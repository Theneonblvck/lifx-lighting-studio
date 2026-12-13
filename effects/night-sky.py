#!/usr/bin/env python3
"""
Backward-compatible zero-dependency CLI wrapper for Night Sky.

Import-safe (no threads, sockets, or stdout on import) and delegates entirely to
`effects/night_sky.py` on `lib/lan_engine.py` with zero `lifxlan` dependency.

Usage:
    python3 effects/night-sky.py [--brightness 1.0] [--speed 1.0] [--fps 20] [--dry-run]
"""

import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from effects.night_sky import (
    DESCRIPTION,
    PURPLE_BASE_HSBK,
    STAR_PEAK_HSBK,
    NightSkyRenderer,
    Twinkle,
    main,
    run_live,
)

__all__ = [
    "DESCRIPTION",
    "PURPLE_BASE_HSBK",
    "STAR_PEAK_HSBK",
    "NightSkyRenderer",
    "Twinkle",
    "main",
    "run_live",
]

if __name__ == "__main__":
    main()
