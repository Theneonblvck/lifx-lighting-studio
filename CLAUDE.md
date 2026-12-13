# lifx-lighting-studio

Python-based generative lighting effects for LIFX LightLines via the LIFX LAN protocol.

## Hardware

| Label | IP | MAC | Zones | Position |
|---|---|---|---|---|
| LightLines #1 (T) | 10.0.0.117 | d0:73:d5:78:07:08 | 24 | Top |
| LightLines #2 (B) | 10.0.0.179 | d0:73:d5:77:e6:1e | 24 | Bottom |

See `config/devices.yaml` for the canonical device registry.

## Architecture

### Transport
All effects use **lifxlan** (`MultiZoneLight`) over the LIFX LAN protocol (UDP 56700).

Critical rule: **each thread must instantiate its own `MultiZoneLight`** — lifxlan is not thread-safe across instances. Stagger thread starts by ≥100ms. Never share a `MultiZoneLight` across threads.

### Effect structure
Every effect follows this pattern:

```
effects/<name>.py
  - Shared audio state (global, protected by threading.Lock)
  - audio_callback() — sounddevice InputStream callback, feeds _level + _color_seed
  - One class per zone (e.g. GlowZone) with a .color(level, color_seed) method
  - run_light(mac, ip, stop_event) — owns its MultiZoneLight, loops at ~100ms
  - Main: start InputStream, start threads (staggered), block on KeyboardInterrupt
```

### Audio pipeline
- **Device**: BoomAudio (device 5) — captures system output audio
- **Level**: RMS with asymmetric smoothing (slow attack, very slow decay)
- **Color seed**: spectral centroid mapped log-scale 20–8000 Hz → 0.0–1.0 palette position
- **Re-seed trigger**: bass transient detector (60–200 Hz), fires on sudden band energy rise

### Zone modulation
Each zone is independently assigned a waveform modulation type at init:

| Type | Shape |
|---|---|
| `ease` | Cubic ease-in-out S-curve |
| `spring` | Damped sinusoid — overshoots and oscillates to rest |
| `bounce` | Three diminishing parabolic rebounds |
| `wobble` | Decaying sinusoidal ripple |

Transitions trigger when delayed audio level shifts by `TRIGGER_DELTA` (default 0.04).
Duration is `TRANS_TICKS` (default 60 ticks ≈ 6s).

### Spatial propagation
Each zone has a circular delay buffer sized by `|zone_index - origin| / (ZONES-1) * 18` ticks.
Both level and color_seed propagate through this buffer so all motion radiates outward from origin.
Origin re-seeds on bass transient.

## HSBK reference

```
Hue:        0–65535   (0=red, 10922=yellow, 21845=green, 43690=blue, 54613=magenta)
Saturation: 0–65535   (0=white/neutral, 65535=full color)
Brightness: 0–65535
Kelvin:     1500–9000 (1500=candle, 2700=warm white, 4000=neutral, 6500=daylight)
```

## lib/lights.py — Utility primitives

```python
solid(light, color, duration_ms)      # all zones → one color
gradient(light, [c1, c2, ...])        # interpolate colors across zones
chase(light, color_a, color_b)        # alternating zone animation
breathe(light, color, cycles)         # sinusoidal brightness pulse
hsbk(h, s, b, k)                      # build HSBK tuple
```

## Effects inventory

| File | Description | Status |
|---|---|---|
| `effects/morning.py` | Audio-reactive golden-hour neutrals, slow drift, freq-driven color seed, spatial propagation | Active |
| `effects/night-sky.py` | Deep purple base, independent per-zone star twinkles | Active |
| `effects/afterglow.py` | Late-night sensual ambience — layered-sine breathing, single-mood hue drift (`hue_span` window), roaming swells, per-frame firmware fade (`FADE_MS`); strips run unsynced. Variants: `afterglow` (default), `velvet`, `candlelight`, `noir`, `lowtide` (teal→indigo→violet with `arc_hours` overnight sink: dims to ~45%, slows, deepens over 5h) | Active |
| `effects/solstice.py` | Warm multi-layered thermal drift — 5-layer C²-smooth optical compositor (counter-flowing thermal bed, opposing convection ribbons with crossing crests, Gaussian ember blooms, bottom→top vertical buoyancy lag, continuous OU filament shimmer + EMA damper) over native multi-interface UDP 56700 `SetExtendedColorZones` (20 Hz, 320ms overlapping hardware fade). Variants: `hearth` (default), `golden_hour`, `ember_lounge`, `desert_dusk` | Active |
| `effects/bioluminescence.py` | Abyssal Bioluminescence — autonomous swimming particles depositing electric-teal/seafoam wakes into a 1D exponential phosphor decay field over deep pelagic navy, with ~1.5s bottom→top mirrored wake echoes | Active |
| `effects/aurora_curtain.py` | Boreal Curtain — two-octave domain-warped optical drapery folds stratified by atmospheric altitude (bottom: 557.7nm emerald/mint; top: 630.0nm violet/magenta corona) with shared swaying ray columns | Active |
| `effects/pendulum_loom.py` | Harmonic Pendulum Loom — 5 detuned harmonic oscillators (`1 : 1.09 : 1.19 : 1.31 : 1.44`) phasing in and out of sync with RGB optical screen-blending crossings and phase-conjugate Top↔Bottom geometry | Active |
| `effects/monsoon_glass.py` | Petrichor & Rain on Glass — rain-washed storm-indigo glass with gravity-drifting warm streetlamp-amber bokeh droplets (clean desaturated bridge) and rare atmospheric silver-blue cloud swells reflecting top→bottom | Active |
| `effects/stained_prism.py` | Cathedral Prism — physical RGB chromatic aberration around two drifting solar caustic beams (recombining into warm white cores with spectral edge fringes) and slanted Top→Bottom diagonal parallax | Active |
| `effects/zen_tide.py` | Karesansui Tidal Sand — minimalist James Turrell / raked-sand architectural Kelvin sculpture (`1750K` beeswax ↔ `5800K` skylight) with low-saturation morphing standing-wave luminance ribs | Active |
| `effects/studio.py` | Unified CLI launcher & registry (`--list`, `--dry-run`, `--brightness`, `--speed`) for `solstice` and all 6 presets backed by zero-dependency `lib/lan_engine.py` | Active |

## Design principles for new effects

1. **One MultiZoneLight per thread** — no exceptions.
2. **Rapid=True for animation loops** — avoids ACK wait; use `rapid=False` only for one-shot set-and-forget.
3. **Propagation delay creates space** — use the circular delay buffer pattern to make effects feel physical.
4. **Modulation types are reusable** — import `MOD_TYPES` from `morning.py` or factor into `lib/`.
5. **Audio smoothing values** — attack `0.02`, decay `0.004` for the global level; per-zone attack `0.0018`, decay `0.00045`. Halve again for more glacial response.
6. **Palette design** — keep saturation low (< 15000) for neutral/morning effects; push hue into 0–12000 for warm tones, 40000–55000 for cool/blue.
7. **Kill stale processes before launching** — stale Python processes hold UDP sockets and block light responses.

## Running effects

### Interactive Studio CLI (`lifx-studio` / `./lifx-studio`)
Zero-dependency interactive TrueColor TUI, guided 4-track Wizard, and scriptable CLI (`cli/studio_cli.py`, `cli/tui.py`, `cli/wizard.py`, `cli/deploy.py`, `lib/fx_registry.py`), symlinked into `~/.local/bin/lifx-studio`:

```bash
# Launch interactive TrueColor TUI (press [W] or :wizard anytime to enter the guided Wizard)
lifx-studio

# Launch guided Wizard Hub or jump straight into a track (mood | fx | show | deploy)
lifx-studio wizard
lifx-studio wizard mood
lifx-studio wizard show

# List built-in presets, custom saved presets (config/custom_presets.json), and playlists (config/playlists.json)
lifx-studio list

# Inspect live LAN fixtures, active streamers, daemon, and LaunchAgents
lifx-studio status

# Stream a preset with live modifiers or run an orchestrated multi-cue playlist
lifx-studio play aurora_curtain --brightness 0.9 --hue-shift 20 --takeover
lifx-studio orchestrate late_night_journey --takeover

# Save custom modified presets and build playlists
lifx-studio preset save warm_zen --base zen_tide --kelvin-offset -600 --brightness 0.85
lifx-studio playlist create evening solstice:hearth@120:8 monsoon_glass@90:8

# Deploy as detached background daemon or persistent macOS LaunchAgent
lifx-studio deploy daemon playlist:late_night_journey
lifx-studio deploy launchagent solstice --variant hearth
lifx-studio deploy stop
```

### Direct standalone scripts
```bash
# Start
python3 effects/morning.py &
echo $!          # save PID

# Stop
kill <PID>
```

## Dependencies

```
lifxlan>=1.2.9
sounddevice>=0.5.5
numpy>=1.24
```

Install: `pip3 install lifxlan sounddevice numpy --break-system-packages`

## Effect ideas / backlog

- **Sunrise**: slow brightness ramp from deep red → warm white over configurable minutes
- **Thunderstorm**: random blue-white flashes with rolling wave propagation
- **Breathing ocean**: slow deep-blue swell, low-frequency synchronized
- **Fireplace**: warm flicker with per-zone randomized speed and intensity
- **Candlelight**: very slow warm drift, subtle flicker, minimal audio response
- **Beat-sync**: aggressive bass-triggered snap with per-beat color rotation
- **Gradient chase**: smooth palette gradient scrolling left/right, speed = audio level
- **Ambient mirror**: two strips mirror each other — one leads, one follows with delay
