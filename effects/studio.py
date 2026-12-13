#!/usr/bin/env python3
"""
LIFX Lighting Studio — Unified FX Preset Launcher.

List, dry-run validate, or stream any zero-dependency UDP 56700 preset to live
LIFX MultiZone fixtures from one command.

Usage:
    python3 effects/studio.py --list
    python3 effects/studio.py <preset> [--brightness 1.0] [--speed 1.0] [--dry-run]
"""

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "effects"))

from lib.lan_engine import run_dry_check, run_live_effect
import aurora_curtain
import bioluminescence
import monsoon_glass
import pendulum_loom
import solstice
import stained_prism
import zen_tide

PRESETS = {
    "solstice": {
        "title": "Solstice (Hearth)",
        "mood": "Warm multi-layered ember, terracotta, copper & honey buoyancy",
        "kind": "solstice",
    },
    "bioluminescence": {
        "title": "Abyssal Bioluminescence",
        "mood": bioluminescence.DESCRIPTION,
        "factory": bioluminescence.BioluminescenceRenderer,
        "fade": 5.2,
    },
    "aurora_curtain": {
        "title": "Boreal Curtain",
        "mood": aurora_curtain.DESCRIPTION,
        "factory": aurora_curtain.AuroraCurtainRenderer,
        "fade": 6.0,
    },
    "pendulum_loom": {
        "title": "Harmonic Pendulum Loom",
        "mood": pendulum_loom.DESCRIPTION,
        "factory": pendulum_loom.PendulumLoomRenderer,
        "fade": 5.4,
    },
    "monsoon_glass": {
        "title": "Petrichor & Rain on Glass",
        "mood": monsoon_glass.DESCRIPTION,
        "factory": monsoon_glass.MonsoonGlassRenderer,
        "fade": 5.0,
    },
    "stained_prism": {
        "title": "Cathedral Prism",
        "mood": stained_prism.DESCRIPTION,
        "factory": stained_prism.StainedPrismRenderer,
        "fade": 6.0,
    },
    "zen_tide": {
        "title": "Karesansui Tidal Sand",
        "mood": zen_tide.DESCRIPTION,
        "factory": zen_tide.ZenTideRenderer,
        "fade": 6.6,
    },
}


def main():
    parser = argparse.ArgumentParser(description="LIFX Lighting Studio — FX Preset Launcher")
    parser.add_argument("preset", nargs="?", choices=list(PRESETS.keys()), help="Preset name to launch")
    parser.add_argument("--list", action="store_true", help="List available presets and exit")
    parser.add_argument("--variant", default="hearth", help="Variant for solstice (hearth|golden_hour|ember_lounge|desert_dusk)")
    parser.add_argument("--brightness", type=float, default=1.0, help="Global brightness scale (0.15–2.0)")
    parser.add_argument("--speed", type=float, default=1.0, help="Tempo scale (0.2–3.0)")
    parser.add_argument("--fps", type=float, default=20.0, help="Frame rate in Hz (default: 20)")
    parser.add_argument("--device", type=str, default="all", help="Target selector (default: all)")
    parser.add_argument("--dry-run", action="store_true", help="Validate 30s locally without sending packets")
    args = parser.parse_args()

    if args.list or not args.preset:
        print("Available LIFX Lighting Studio FX Presets:\n")
        for key, meta in PRESETS.items():
            print(f"  {key:<18} {meta['title']} — {meta['mood']}")
        print("\nRun: python3 effects/studio.py <preset> [--brightness 1.0] [--speed 1.0]")
        return

    meta = PRESETS[args.preset]
    if meta.get("kind") == "solstice":
        if args.dry_run:
            solstice.run_dry_preview(args.variant, args.brightness, args.speed, args.fps)
        else:
            solstice.run_live(args.variant, args.brightness, args.speed, args.fps, args.device)
        return

    if args.dry_run:
        run_dry_check(meta["title"], meta["mood"], meta["factory"], brightness=args.brightness, speed=args.speed, fps=args.fps)
    else:
        run_live_effect(
            meta["title"],
            meta["factory"],
            brightness=args.brightness,
            speed=args.speed,
            fps=args.fps,
            fade_factor=meta["fade"],
            target=args.device,
        )


if __name__ == "__main__":
    main()
