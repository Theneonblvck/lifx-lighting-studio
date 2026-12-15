# LIFX Lighting Studio

Generative multi-layered lighting FX engine, responsive 24-bit TrueColor terminal console, 4-track guided wizard, local Unix-socket daemon control plane, and persistent deployment toolkit for **LIFX MultiZone** fixtures (LIFX Neon Indoor / LightLines) over native **LIFX LAN UDP 56700**.

> **Zero runtime or test dependencies** for all **9** studio FX engines (including `afterglow` and `night_sky`), the interactive TUI, the guided wizard, daemon IPC/deployment, and the loopback-UDP verification suite — runs directly on stock macOS `/usr/bin/python3` (`3.9.6`). Only `effects/morning.py` remains a legacy audio-reactive BoomAudio/`lifxlan` script.

---

## Highlights

- **Native Resilient UDP 56700 Engine (`lib/lan_engine.py`)** — Parses [`config/devices.yaml`](config/devices.yaml) as the single source of truth (stdlib only, no PyYAML), auto-discovers multizone fixtures across active IPv4 interfaces, clears conflicting firmware `MOVE` effects (`pkt 508`), streams all 24 zones atomically via `SetExtendedColorZones` (`pkt 510`) at 20 Hz with overlapping hardware fades, verifies live hardware state via `GetExtendedColorZones` (`511/512`), and runs background non-blocking `[WAIT]` → `[LIVE]` auto-attach, DHCP IP re-discovery, and `OSError` reconnect without stalling the 20 Hz frame loop.
- **9 Zero-Dependency Generative FX Engines (`lib/fx_registry.py`)** — Unified preset registry covering `solstice` (4 variants), `bioluminescence`, `aurora_curtain`, `pendulum_loom`, `monsoon_glass`, `stained_prism`, `zen_tide`, `afterglow` (5 variants including `lowtide`'s 5 h overnight dimming/slowing arc), and `night_sky` (deep twilight purple with localized twinkling starlight; plus backward-compatible zero-dep `effects/night-sky.py` wrapper).
- **Zero-Glitch Temporal Synthesis** — True zero-drift pause freeze (all stateful clocks & dampers hold steady while modifiers/flip remain responsive), seamless mid-crossfade retargeting from the live blended frame, phase-continuous vertical lag from `t = 0.0 s`, speed-decoupled temporal output damping across `0.2x–3.0x`, smooth neutral bokeh bridge in `monsoon_glass`, and sub-`0.03` low-luminance fidelity (`0.008–0.96`).
- **Responsive 80×24+ TrueColor TUI (`cli/tui.py`)** — ANSI/Unicode width-aware layout from `80×24` up to wide screens with per-line erase (`\x1b[K`), live resize (`SIGWINCH`), hardened raw escape/UTF-8/paste key decoding, `1–9` instant jumps, `PgUp`/`PgDn`/`Home`/`End` navigation, live detached-daemon telemetry banner, crash-proof modals/commands, and guaranteed terminal restoration.
- **4-Track Guided Wizard (`cli/wizard.py`)** — Step-by-step `mood` (11 atmospheres incl. `afterglow`, `overnight`, `starlight`), `fx` (all 9 engines), `show` (5 starter arcs incl. `midnight`), and `deploy` (live daemon IPC awareness) flows with 80-column adaptive TrueColor previews, upfront identifier/numeric validation, and safe live-TUI handoff.
- **Single-Owner Deployment & Hot Daemon Control (`cli/deploy.py`, `lib/daemon_ipc.py`)** — Tracks live TUI/CLI/daemon ownership via `flock`-backed `LiveOwnerLock` markers, escalates `SIGTERM → SIGKILL` safely with PID verification, enforces identifier validation & corrupt-JSON non-clobbering, and exposes hot local Unix-socket control (`lifx-studio ctl`) plus live telemetry in `lifx-studio status` without cold restarts.

---

## Quick Start

### 1. Launch the Interactive Studio TUI

```bash
# Installed globally at ~/.local/bin/lifx-studio (or run ./lifx-studio from repo root)
lifx-studio
```

If another LIFX streamer (daemon, script, LaunchAgent, or another live TUI) is already active on UDP `56700`, `lifx-studio` automatically opens in **safe virtual preview mode** (zero UDP packets) and shows an amber ownership banner. Press **`d` → `1`** inside the TUI — or launch with `lifx-studio --takeover` — to hand off live hardware cleanly.

### 2. Try the Guided Wizard

```bash
lifx-studio wizard          # Open the 4-track Wizard Hub
lifx-studio wizard mood     # 11 moods (incl. afterglow, overnight, starlight) -> preview -> save/deploy
lifx-studio wizard show     # Compose a multi-cue show (5 starter arcs incl. midnight)
```

### 3. Inspect Live Fixtures, Deploy & Hot-Control a Running Daemon

```bash
# Check live 24-zone hardware readback, running streamers, live daemon IPC, and LaunchAgents
lifx-studio status

# List all 9 built-in presets, saved custom presets, and playlists
lifx-studio list

# Stream a preset or orchestrated playlist live (with clean takeover)
lifx-studio play afterglow --variant lowtide --takeover
lifx-studio play night_sky --takeover
lifx-studio orchestrate late_night_journey --takeover

# Deploy persistently in the background or as a macOS LaunchAgent
lifx-studio deploy daemon playlist:late_night_journey
lifx-studio deploy launchagent solstice --variant hearth

# Hot-control the running daemon without cold restarts (Unix socket IPC)
lifx-studio ctl status
lifx-studio ctl preset afterglow --variant lowtide --transition 4.0
lifx-studio ctl tune --brightness 0.80 --no-flip-vertical
lifx-studio ctl pause
lifx-studio ctl resume

# Stop daemon, unload LaunchAgents, and settle lights smoothly
lifx-studio deploy stop
```

For every subcommand, flag, `ctl` verb, TUI hotkey, command-bar verb, wizard flow, environment variable, and JSON schema, see the **[Complete CLI Manual](docs/CLI-MANUAL.md)**.

---

## Hardware Topology

Canonical registry (parsed directly by `lib/lan_engine.py` with stdlib only, overrideable via `LIFX_DEVICES_CONFIG`): [`config/devices.yaml`](config/devices.yaml). All UDP 56700 presets auto-discover fixtures by MAC serial across active IPv4 interfaces (surviving DHCP IP changes) and assign vertical choreography roles automatically:

| Fixture Label | Serial / MAC | Typical LAN IP | Zones | Role |
|---|---|---|---|---|
| **LightLines #1 (T)** (`Neon Indoor2`) | `d073d5780708` (`d0:73:d5:78:07:08`) | `10.0.0.117` | 24 | `top` (upper loft / sky stratum) |
| **LightLines #2 (B)** | `d073d577e61e` (`d0:73:d5:77:e6:1e`) | `10.0.0.179` | 24 | `bottom` (hearth floor / lower stratum) |

Both devices are `LIFX Neon US` (`lifx_neon_indoor`) tubes supporting full 16-bit HSBK (`1000K–10000K`, clamped to `1500K–9000K` by the studio engine) and Extended MultiZone (`pkt 510`).

---

## FX Preset Catalog

### Studio LAN Engine Presets (9 Engines, Zero Dependencies, Full CLI / TUI / Daemon / Wizard Support)

| # | Preset | File | Category | Generative Algorithm & Vertical Choreography |
|---|---|---|---|---|
| `1` | **`solstice`** | [`effects/solstice.py`](effects/solstice.py) | Warm Thermal | 5-layer C² compositor: counter-flowing warm bed, opposing convection ribbons with crossing honey crests, Gaussian ember blooms (`sin^2.4`), phase-continuous bottom→top thermal buoyancy (+4.6 s loft lag), and OU filament shimmer. Variants: `hearth`, `golden_hour`, `ember_lounge`, `desert_dusk`. |
| `2` | **`bioluminescence`** | [`effects/bioluminescence.py`](effects/bioluminescence.py) | Organic Ocean | Autonomous sub-zone swimming particles depositing electric-teal/seafoam wakes into a 1D exponential phosphor decay field over abyssal navy, with ~1.5 s mirrored vertical wake echoes. |
| `3` | **`aurora_curtain`** | [`effects/aurora_curtain.py`](effects/aurora_curtain.py) | Atmospheric | Two-octave domain-warped optical drapery folds (`duw/du` compression brightening) stratified by altitude: lower `557.7 nm` emerald/mint on Bottom rising into upper `630.0 nm` violet/magenta corona on Top. |
| `4` | **`pendulum_loom`** | [`effects/pendulum_loom.py`](effects/pendulum_loom.py) | Kinetic Phase | 5 detuned harmonic oscillators (`1.00 : 1.09 : 1.19 : 1.31 : 1.44`) phasing in and out of sync with RGB optical screen-blending crossings and phase-conjugate hourglass Top↔Bottom geometry. |
| `5` | **`monsoon_glass`** | [`effects/monsoon_glass.py`](effects/monsoon_glass.py) | Neo-Noir Weather | Rain-washed storm-indigo glass with gravity-gliding warm streetlamp-amber droplets crossing a C² neutral-silver saturation bridge (zero olive/green artifacts) plus atmospheric silver-blue cloud swells reflecting Top→Bottom. |
| `6` | **`stained_prism`** | [`effects/stained_prism.py`](effects/stained_prism.py) | Optical Caustics | Physical RGB chromatic dispersion around two drifting solar caustic shafts—recombining into sunlit warm white cores with spectral edge fringes and slanted diagonal Top→Bottom parallax. |
| `7` | **`zen_tide`** | [`effects/zen_tide.py`](effects/zen_tide.py) | Architectural | Minimalist James Turrell / *karesansui* Kelvin sculpture (`1750K` beeswax ↔ `5800K` overcast skylight) with ultra-low saturation and morphing standing-wave luminance ribs. |
| `8` | **`afterglow`** | [`effects/afterglow.py`](effects/afterglow.py) | Late-Night | Sensual low-luminance ambience with unsynced Top/Bottom strip timelines, layered-sine breathing, single-mood hue-span drift, subtle shimmer, and rolling spatial swells. Variants: `afterglow` (default), `velvet`, `candlelight`, `noir`, `lowtide` (5 h overnight arc: dims to ~45%, slows breath cadence `1.0x → 1.5x` via C¹ phase integral, deepens teal→indigo→violet). |
| `9` | **`night_sky`** | [`effects/night_sky.py`](effects/night_sky.py) ([`effects/night-sky.py`](effects/night-sky.py) CLI wrapper) | Celestial | Deep twilight blue-violet sky base with smooth, frame-rate-independent localized starlight twinkles (raised-cosine envelopes damped in RGB+Kelvin space to prevent muddy-green or step pops). Both `effects/night_sky.py` and the backward-compatible `effects/night-sky.py` wrapper run zero-dependency on `lib/lan_engine.py`. |

### Seeded Custom Presets & Orchestration Playlists

- **Custom Presets** ([`config/custom_presets.json`](config/custom_presets.json)):
  - `velvet_hearth` — Ultra-dim, slower `solstice [ember_lounge]` (`0.72x` brightness, `0.70x` speed, `-150K`).
  - `rose_aurora` — Warm-shifted rose & amber `aurora_curtain` (`+62°` hue, `-600K`, inverted Top↔Bottom).
- **Playlists** ([`config/playlists.json`](config/playlists.json)):
  - `late_night_journey` — `solstice:hearth` (120 s) → `monsoon_glass` (90 s) → `bioluminescence` (90 s) → `solstice:ember_lounge` (120 s), 8–10 s cross-dissolves.
  - `architectural_day` — `zen_tide` (120 s) → `stained_prism` (90 s) → `solstice:golden_hour` (120 s), 9–10 s cross-dissolves.
  - `showcase_loop` — Seeded 7-cue showcase cycling `solstice`, `aurora_curtain`, `pendulum_loom`, `monsoon_glass`, `stained_prism`, `bioluminescence`, and `zen_tide` (25 s hold + 5 s cross-dissolve each). For `afterglow` and `night_sky` shows, use the Wizard's `midnight` starter arc (`lifx-studio wizard show`) or `lifx-studio playlist create`.

### Legacy Standalone Script (`lifxlan` / BoomAudio Only)

Only one legacy audio-reactive script still uses `lifxlan` + BoomAudio (`sounddevice`/`numpy`) instead of `lib/lan_engine.py`:

| File | Description | Dependencies |
|---|---|---|
| [`effects/morning.py`](effects/morning.py) | Audio-reactive golden-hour neutrals via BoomAudio RMS + spectral centroid + bass-transient spatial propagation (uses [`lib/lights.py`](lib/lights.py)) | `lifxlan`, `sounddevice`, `numpy` |

Optional install for `effects/morning.py` only: `pip3 install lifxlan sounddevice numpy --break-system-packages`.

---

## Project Layout

```text
lifx-lighting-studio/
├── lifx-studio                   # Executable CLI entrypoint (symlinked to ~/.local/bin/lifx-studio)
├── README.md                     # Project overview & quick start (this file)
├── CLAUDE.md                     # Developer & agent working conventions
├── docs/
│   └── CLI-MANUAL.md             # Complete CLI, TUI, Wizard, IPC, Deployment & Schema Manual
├── cli/
│   ├── term.py                   # Single-source ANSI palette, Unicode width primitives, widgets & KeyDecoder
│   ├── tui_view.py               # Pure responsive 80x24+ TrueColor dashboard renderer & StudioUIState
│   ├── tui.py                    # Raw alternate-screen TUI controller, unbuffered modals & :command bar
│   ├── wizard.py                 # 4-track guided interactive wizard (mood, fx, show, deploy)
│   ├── deploy.py                 # LiveOwnerLock (+ udp56700.lock mutex), streamer guard, daemon & LaunchAgent manager
│   └── studio_cli.py             # Unified CLI parser & subcommand router (incl. ctl/control)
├── lib/
│   ├── runtime_io.py             # Atomic writers, finite validators, 0700 per-UID /tmp & udp56700.lock mutex
│   ├── lan_color.py              # HSBK/RGB math, dampers, ModifierSpec, cross_dissolve_zones & static preset metadata
│   ├── device_config.py          # Stdlib quote-aware config/devices.yaml parser & virtual fixtures
│   ├── lan_protocol.py           # TransportConfig, loopback guard, binary codecs, discovery & bounds-checked 511/512 readback
│   ├── lan_engine.py             # Unified monotonic FramePacer + LiveTransportSession, run_dry_check, run_live_effect, standard_cli
│   ├── fx_store.py               # Stat/mtime-cached custom preset & playlist CRUD with normalized lookup fallback
│   ├── fx_registry.py            # Lazy 9-preset BUILTIN_PRESETS registry, _FrozenFrameSlot & OrchestratorEngine
│   ├── daemon_ipc.py             # Zero-dep AF_UNIX JSON-line daemon telemetry & hot control server/client
│   └── lights.py                 # Legacy lifxlan utility primitives (for effects/morning.py)
├── effects/
│   ├── studio.py                 # Unified standalone launcher delegating directly to lib/fx_registry.py
│   ├── solstice.py               # Warm multi-layered thermal drift (4 variants)
│   ├── bioluminescence.py        # Abyssal swimmers & phosphor decay field
│   ├── aurora_curtain.py         # Domain-warped stratified boreal aurora
│   ├── pendulum_loom.py          # Polyrhythmic phase-weaving oscillators
│   ├── monsoon_glass.py          # Storm-indigo raindrop bokeh & cloud veils
│   ├── stained_prism.py          # Physical RGB chromatic dispersion caustics
│   ├── zen_tide.py               # Minimalist architectural Kelvin sculpture
│   ├── afterglow.py              # Late-night breathing ambience & lowtide 5h overnight arc (5 variants)
│   ├── night_sky.py              # Deep twilight blue-violet sky & twinkling starlight (importable module)
│   ├── night-sky.py              # Backward-compatible zero-dep CLI wrapper delegating to effects/night_sky.py
│   └── morning.py                # Legacy audio-reactive BoomAudio/lifxlan morning effect
├── config/
│   ├── devices.yaml              # Canonical hardware inventory & audio device settings (parsed by lan_engine)
│   ├── custom_presets.json       # User-saved custom modified presets
│   └── playlists.json            # Multi-cue orchestration playlists
└── tests/
    ├── mock_lifx.py              # Loopback UDP MultiZone protocol simulator
    ├── _helpers.py               # Shared loopback config, CLI runner & optical delta helpers
    ├── _parallel.py              # Decorator-driven 2-phase work-stealing stdlib test runner
    ├── test_sprint01_config_transport.py
    ├── test_sprint01_synthesis.py
    ├── test_sprint02_ports.py
    ├── test_sprint03_ownership_ipc.py
    ├── test_sprint04_terminal_craft.py
    ├── test_sprint05_e2e_docs.py
    └── test_post_autobuild_hardening.py
```

---

## Verification Suite (Zero External Dependencies)

The entire verification suite runs directly on stock macOS `/usr/bin/python3` (`3.9.6`) with real loopback UDP mock fixtures (`LIFX_LOOPBACK_ONLY=1`), real `80×24` PTYs, isolated temporary config/runtime directories, and **zero egress to live LAN fixtures**:

```bash
LIFX_LOOPBACK_ONLY=1 /usr/bin/python3 -m unittest discover -s tests -v
```

For strict resource-leak checking (`0` unclosed sockets/files):

```bash
LIFX_LOOPBACK_ONLY=1 /usr/bin/python3 -W error::ResourceWarning -m unittest discover -s tests -v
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

1. **Single Source of Truth** — `config/devices.yaml` drives fixture labels, serials, fallback IPs, zone counts, and roles via a quote-aware stdlib parser in `lib/lan_engine.py`. All 9 presets live once in `lib/fx_registry.py` (which `effects/studio.py`, `cli/tui.py`, `cli/wizard.py`, and `cli/studio_cli.py` all delegate to).
2. **Atomic Extended MultiZone Packets & Non-Blocking Resilience** — Every frame uses `SetExtendedColorZones` (`pkt 510`, 700 bytes) with `apply=1` at `20 Hz` (`50 ms` ticks, overlapping firmware fade `250–340 ms`). Discovery, DHCP re-discovery, `511/512` readback, and `OSError` reconnect run asynchronously on background threads so the 20 Hz render loop never stalls.
3. **Speed-Decoupled Dual-Space Temporal Damping** — `ZoneDamper` (polar HSBK) and `RGBZoneDamper` (linear RGB + Kelvin) step using real wall-clock `dt` while simulation clocks advance by `sim_dt = dt * speed` (and `0.0` when paused), ensuring identical tactile smoothness across `0.2x–3.0x` speed and exact `<= 1e-4` pause freeze.
4. **C² Seamless Cross-Dissolves & Mid-Crossfade Retargeting** — Switching presets manually, via `ctl`, or on cue boundaries renders outgoing and incoming engines simultaneously and blends in linear RGB + Kelvin space via quintic `smootherstep`. Retargeting mid-crossfade snapshots the current blended frame into `_FrozenFrameSlot` so chained retargets never snap.
5. **Single-Owner UDP 56700 Discipline & Hot IPC** — `cli/deploy.py` enforces exclusive ownership via `LiveOwnerLock` (`fcntl.flock`), detects live TUIs/daemons/scripts, releases live ownership before wizard/daemon handoffs, escalates `SIGTERM → SIGKILL` with PID verification, and attaches `lib/daemon_ipc.py` (`AF_UNIX` `0600` socket) for zero-restart live control.

---

## Authoring a New Studio FX Preset

1. Create `effects/<name>.py` implementing a renderer class with `render_hsbk(self, elapsed: float, dt: float, sim_dt: float = None) -> list` returning `zone_count` tuples of `(hue_deg, sat_0_1, bri_0_1, kelvin)` (freezing cleanly when `dt <= 0` or `sim_dt <= 0`) and wire `standard_cli(...)` from `lib/lan_engine.py`.
2. Register the preset once in `BUILTIN_PRESETS` inside [`lib/fx_registry.py`](lib/fx_registry.py) — `effects/studio.py`, `cli/studio_cli.py`, `cli/tui.py`, and `cli/wizard.py` pick it up automatically.
3. Validate smoothness, bounds, and zero-dep isolation without touching live hardware:

```bash
/usr/bin/python3 -I effects/<name>.py --dry-run
lifx-studio play <name> --dry-run --dry-seconds 15
```

---

## Documentation

- **[Complete CLI Manual](docs/CLI-MANUAL.md)** — Full command reference (including `ctl`), responsive TUI hotkeys, `:` command bar, 4-track Wizard walkthrough, deployment runbook, environment variables, and JSON config schemas.
- **[CLAUDE.md](CLAUDE.md)** — Hardware, architecture, environment-variable, and safety reference for developers and AI coding agents.
