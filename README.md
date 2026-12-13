# LIFX Lighting Studio

Generative multi-layered lighting FX engine, interactive 24-bit TrueColor terminal console, guided wizard, and persistent deployment toolkit for **LIFX MultiZone** fixtures (LIFX Neon Indoor / LightLines) over native **LIFX LAN UDP 56700**.

> **Zero runtime dependencies** for all modern studio FX, the interactive TUI, the guided wizard, and daemon/LaunchAgent deployment — runs directly on stock macOS `/usr/bin/python3`.

---

## Highlights

- **Native Atomic UDP 56700 Streaming (`lib/lan_engine.py`)** — Auto-discovers multizone fixtures across all active IPv4 interfaces, clears conflicting firmware `MOVE` effects, streams all 24 zones per fixture in a single atomic `SetExtendedColorZones` (`pkt 510`) packet at 20 Hz with overlapping hardware cross-dissolves (`250–340 ms`), and verifies live hardware state via `GetExtendedColorZones` (`511/512`).
- **7 Conceptually Distinct Generative FX Engines** — From 5-layer warm thermal drift with bottom→top buoyancy (`solstice`) to autonomous bioluminescent particle trails (`bioluminescence`), domain-warped polar aurora folds (`aurora_curtain`), Steve-Reich polyrhythmic pendulums (`pendulum_loom`), rain-on-glass bokeh (`monsoon_glass`), physical RGB solar caustics (`stained_prism`), and minimalist James Turrell Kelvin sculptures (`zen_tide`).
- **Interactive TrueColor CLI (`lifx-studio`)** — Real-time 24-zone TrueColor dual-tube monitor in your terminal, zero-restart live modifier tuning (brightness, speed, hue rotation, saturation, Kelvin shift, vertical flip, horizontal mirror), seamless C² RGB+Kelvin cross-dissolves, custom preset persistence, and timed playlist orchestration.
- **4-Track Guided Wizard (`lifx-studio wizard`)** — Step-by-step interactive flows (`mood`, `fx`, `show`, `deploy`) with multi-timestamp TrueColor previews right in the terminal.
- **Conflict-Aware Deployment** — Detects active local streamers and macOS LaunchAgents before claiming UDP `56700`, with one-command detached background daemons and persistent `KeepAlive` macOS LaunchAgents.

---

## Quick Start

### 1. Launch the Interactive Studio TUI

```bash
# Installed globally at ~/.local/bin/lifx-studio (or run ./lifx-studio from repo root)
lifx-studio
```

If another LIFX streamer is already active on the LAN, `lifx-studio` automatically opens in **safe virtual preview mode** (zero UDP packets) so you can browse, sculpt, and build playlists without fighting the wall. Press **`d` → `1`** inside the TUI—or launch with `lifx-studio --takeover`—to hand off live hardware cleanly.

### 2. Try the Guided Wizard

```bash
lifx-studio wizard          # Open the 4-track Wizard Hub
lifx-studio wizard mood     # 4 atmosphere questions -> live TrueColor preview -> save/deploy
lifx-studio wizard show     # Compose a multi-cue cross-dissolving show
```

### 3. Inspect Live Fixtures & Deploy

```bash
# Check live 24-zone hardware readback, running streamers, and LaunchAgents
lifx-studio status

# List all built-in presets, saved custom presets, and playlists
lifx-studio list

# Stream a preset or orchestrated playlist live (with clean takeover)
lifx-studio play solstice --variant hearth --takeover
lifx-studio orchestrate late_night_journey --takeover

# Deploy persistently in the background or as a macOS LaunchAgent
lifx-studio deploy daemon playlist:late_night_journey
lifx-studio deploy launchagent solstice --variant hearth
lifx-studio deploy stop
```

For every subcommand, flag, TUI hotkey, command-bar verb, wizard flow, and JSON schema, see the **[Complete CLI Manual](docs/CLI-MANUAL.md)**.

---

## Hardware Topology

Canonical registry: [`config/devices.yaml`](config/devices.yaml). All UDP 56700 presets auto-discover fixtures by MAC serial across active IPv4 interfaces (surviving DHCP IP changes) and assign vertical choreography roles automatically:

| Fixture Label | Serial / MAC | Typical LAN IP | Zones | Role |
|---|---|---|---|---|
| **Neon Indoor2** (`LightLines #1 (T)`) | `d073d5780708` (`d0:73:d5:78:07:08`) | `10.0.0.117` | 24 | `top` (upper loft / sky stratum) |
| **LightLines #2 (B)** | `d073d577e61e` (`d0:73:d5:77:e6:1e`) | `10.0.0.179` | 24 | `bottom` (hearth floor / lower stratum) |

Both devices are `LIFX Neon US` (`lifx_neon_indoor`) tubes supporting full 16-bit HSBK (`1000K–10000K`, clamped to `1500K–9000K` by the studio engine) and Extended MultiZone (`pkt 510`).

---

## FX Preset Catalog

### Studio LAN Engine Presets (Zero Dependencies, Full CLI / TUI / Orchestrator Support)

| Preset | File | Category | Generative Algorithm & Vertical Choreography |
|---|---|---|---|
| **`solstice`** | [`effects/solstice.py`](effects/solstice.py) | Warm Thermal | 5-layer C² compositor: counter-flowing warm bed, opposing convection ribbons with crossing honey crests, Gaussian ember blooms (`sin^2.4`), bottom→top thermal buoyancy (+4.6 s loft lag), and OU filament shimmer. Variants: `hearth`, `golden_hour`, `ember_lounge`, `desert_dusk`. |
| **`bioluminescence`** | [`effects/bioluminescence.py`](effects/bioluminescence.py) | Organic Ocean | Autonomous sub-zone swimming particles depositing electric-teal/seafoam wakes into a 1D exponential phosphor decay field over abyssal navy, with ~1.5 s mirrored vertical wake echoes. |
| **`aurora_curtain`** | [`effects/aurora_curtain.py`](effects/aurora_curtain.py) | Atmospheric | Two-octave domain-warped optical drapery folds (`duw/du` compression brightening) stratified by altitude: lower `557.7 nm` emerald/mint on Bottom rising into upper `630.0 nm` violet/magenta corona on Top. |
| **`pendulum_loom`** | [`effects/pendulum_loom.py`](effects/pendulum_loom.py) | Kinetic Phase | 5 detuned harmonic oscillators (`1.00 : 1.09 : 1.19 : 1.31 : 1.44`) phasing in and out of sync with RGB optical screen-blending crossings and phase-conjugate hourglass Top↔Bottom geometry. |
| **`monsoon_glass`** | [`effects/monsoon_glass.py`](effects/monsoon_glass.py) | Neo-Noir Weather | Rain-washed storm-indigo glass with gravity-gliding warm streetlamp-amber droplets (desaturated silver bridge preventing olive/green tint) plus rare atmospheric silver-blue cloud swells reflecting Top→Bottom. |
| **`stained_prism`** | [`effects/stained_prism.py`](effects/stained_prism.py) | Optical Caustics | Physical RGB chromatic dispersion around two drifting solar caustic shafts—recombining into sunlit warm white cores with spectral edge fringes and slanted diagonal Top→Bottom parallax. |
| **`zen_tide`** | [`effects/zen_tide.py`](effects/zen_tide.py) | Architectural | Minimalist James Turrell / *karesansui* Kelvin sculpture (`1750K` beeswax ↔ `5800K` overcast skylight) with ultra-low saturation and morphing standing-wave luminance ribs. |

### Seeded Custom Presets & Orchestration Playlists

- **Custom Presets** ([`config/custom_presets.json`](config/custom_presets.json)):
  - `velvet_hearth` — Ultra-dim, slower `solstice [ember_lounge]` (`0.72x` brightness, `0.70x` speed, `-150K`).
  - `rose_aurora` — Warm-shifted rose & amber `aurora_curtain` (`+62°` hue, `-600K`, inverted Top↔Bottom).
- **Playlists** ([`config/playlists.json`](config/playlists.json)):
  - `late_night_journey` — `solstice:hearth` (120 s) → `monsoon_glass` (90 s) → `bioluminescence` (90 s) → `solstice:ember_lounge` (120 s), 8–10 s cross-dissolves.
  - `architectural_day` — `zen_tide` (120 s) → `stained_prism` (90 s) → `solstice:golden_hour` (120 s), 9–10 s cross-dissolves.
  - `showcase_loop` — Guided tour cycling across all 7 built-in presets (25 s hold + 5 s cross-dissolve each).

### Legacy Standalone Effects (`lifxlan` / Audio-Reactive)

These original scripts use `lifxlan` (and `sounddevice`/`numpy` for BoomAudio capture) rather than `lib/lan_engine.py`:

| File | Description | Dependencies |
|---|---|---|
| [`effects/morning.py`](effects/morning.py) | Audio-reactive golden-hour neutrals via BoomAudio RMS + spectral centroid + bass-transient spatial propagation | `lifxlan`, `sounddevice`, `numpy` |
| [`effects/afterglow.py`](effects/afterglow.py) | Late-night layered-sine breathing (`afterglow`, `velvet`, `candlelight`, `noir`, `lowtide` 5 h overnight arc) | `lifxlan` |
| [`effects/night-sky.py`](effects/night-sky.py) | Deep purple base with independent per-zone star twinkles | `lifxlan` |

Optional install for legacy scripts: `pip3 install lifxlan sounddevice numpy --break-system-packages`.

---

## Project Layout

```text
lifx-lighting-studio/
├── lifx-studio                   # Executable CLI entrypoint (symlinked to ~/.local/bin/lifx-studio)
├── README.md                     # Project overview & quick start (this file)
├── CLAUDE.md                     # Developer & agent working conventions
├── docs/
│   └── CLI-MANUAL.md             # Complete CLI, TUI, Wizard, Deployment & Schema Manual
├── cli/
│   ├── studio_cli.py             # Top-level subcommand router & live hardware probe
│   ├── tui.py                    # 24-bit TrueColor live interactive TUI & :command bar
│   ├── wizard.py                 # 4-track guided interactive wizard (mood, fx, show, deploy)
│   └── deploy.py                 # Streamer scanner, conflict handoff, daemon & LaunchAgent manager
├── lib/
│   ├── lan_engine.py             # Zero-dep UDP 56700 binary protocol, discovery, HSBK/RGB dampers
│   ├── fx_registry.py            # Unified preset registry, ModifierSpec, C2 CrossDissolveEngine
│   └── lights.py                 # Legacy lifxlan utility primitives
├── effects/
│   ├── studio.py                 # Lightweight standalone preset runner
│   ├── solstice.py               # Warm multi-layered thermal drift (4 variants)
│   ├── bioluminescence.py        # Abyssal swimmers & phosphor decay field
│   ├── aurora_curtain.py         # Domain-warped stratified boreal aurora
│   ├── pendulum_loom.py          # Polyrhythmic phase-weaving oscillators
│   ├── monsoon_glass.py          # Storm-indigo raindrop bokeh & cloud veils
│   ├── stained_prism.py          # Physical RGB chromatic dispersion caustics
│   ├── zen_tide.py               # Minimalist architectural Kelvin sculpture
│   ├── morning.py                # Legacy audio-reactive morning effect
│   ├── afterglow.py              # Legacy late-night ambient effect
│   └── night-sky.py              # Legacy starry night effect
└── config/
    ├── devices.yaml              # Canonical hardware inventory & audio device settings
    ├── custom_presets.json       # User-saved custom modified presets
    └── playlists.json            # Multi-cue orchestration playlists
```

---

## Installation & Global PATH Setup

`lifx-studio` uses stock `/usr/bin/python3` and resolves symlinks automatically before locating `cli/studio_cli.py`:

```bash
chmod +x /Volumes/SSD-E2/02-projects/01-active/lifx-lighting-studio/lifx-studio
mkdir -p ~/.local/bin
ln -sfn /Volumes/SSD-E2/02-projects/01-active/lifx-lighting-studio/lifx-studio ~/.local/bin/lifx-studio
```

Ensure `~/.local/bin` is on your `PATH`, then verify from any directory:

```bash
which lifx-studio
lifx-studio list
```

---

## Architecture & Engineering Principles

1. **Atomic Extended MultiZone Packets** — Every frame uses `SetExtendedColorZones` (`pkt 510`, 700 bytes) with `apply=1`, updating all 24 zones atomically in one UDP packet instead of 24 per-zone packets.
2. **Overlapping Hardware Cross-Dissolve** — Frames stream at `20 Hz` (`50 ms` interval) with firmware transition durations of `250–340 ms` (`5–6.6×` tick interval), letting each tube's hardware DAC perform continuous sub-millisecond interpolation.
3. **Dual-Space Temporal Damping** — `ZoneDamper` smooths polar HSBK trajectories for warm/single-arc effects, while `RGBZoneDamper` smooths linear RGB + Kelvin for optically blended effects (`pendulum_loom`, `monsoon_glass`, `stained_prism`) to eliminate polar hue-whipping near white.
4. **C² Seamless Cross-Dissolves** — Switching presets manually or advancing playlist cues renders both outgoing and incoming engines simultaneously and blends them via quintic `smootherstep` in linear RGB + Kelvin space.
5. **Single-Owner UDP 56700 Discipline** — `cli/deploy.py` inspects running local streamers and macOS LaunchAgents before live takeover so two processes never fight over the same fixtures.

---

## Authoring a New Studio FX Preset

1. Create `effects/<name>.py` implementing a renderer class with `render_hsbk(self, elapsed: float, dt: float) -> list` returning `zone_count` tuples of `(hue_deg, sat_0_1, bri_0_1, kelvin)` and wire `standard_cli(...)` from `lib/lan_engine.py`.
2. Register the preset in `BUILTIN_PRESETS` inside [`lib/fx_registry.py`](lib/fx_registry.py) (and optionally `PRESETS` in [`effects/studio.py`](effects/studio.py)).
3. Validate smoothness and bounds without touching live hardware:

```bash
python3 effects/<name>.py --dry-run
lifx-studio play <name> --dry-run --dry-seconds 15
```

---

## Documentation

- **[Complete CLI Manual](docs/CLI-MANUAL.md)** — Full command reference, interactive TUI hotkeys, `:` command bar, 4-track Wizard walkthrough, deployment runbook, and JSON config schemas.
- **[CLAUDE.md](CLAUDE.md)** — Concise hardware & development reference for AI coding agents.
