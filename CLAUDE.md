# lifx-lighting-studio

Zero-dependency generative lighting studio, interactive 24-bit TrueColor TUI, 4-track wizard, local Unix-socket daemon IPC control plane, and deployment toolkit for LIFX MultiZone fixtures (LIFX Neon Indoor / LightLines) over native **LIFX LAN UDP 56700**.

## Hardware

| Label | IP | MAC / Serial | Zones | Position |
|---|---|---|---|---|
| LightLines #1 (T) | 10.0.0.117 | `d0:73:d5:78:07:08` (`d073d5780708`) | 24 | `top` |
| LightLines #2 (B) | 10.0.0.179 | `d0:73:d5:77:e6:1e` (`d073d577e61e`) | 24 | `bottom` |

Canonical single source of truth: [`config/devices.yaml`](config/devices.yaml), parsed directly by `lib/lan_engine.py` with stdlib only (no PyYAML; quote-aware inline comments; MAC normalization; falls back to built-in defaults only if missing/unreadable/zero valid entries).

## Runtime & Safety Rules (Non-Negotiable)

- **Interpreter & Zero-Dep Core:** Target stock macOS `/usr/bin/python3` (`Python 3.9.6`) stdlib ONLY across `lib/lan_engine.py`, `lib/fx_registry.py`, `lib/daemon_ipc.py`, `cli/*`, all 9 studio presets (`effects/solstice.py`, `bioluminescence.py`, `aurora_curtain.py`, `pendulum_loom.py`, `monsoon_glass.py`, `stained_prism.py`, `zen_tide.py`, `afterglow.py`, `night_sky.py`, `night-sky.py`, `studio.py`), and `tests/*`. Avoid Python 3.10+ syntax (`str | None` without future annotations, `match`/`case`, backslashes in f-strings).
- **Hardware & Host Safety:** Automated tests and dry runs must NEVER send UDP packets to live fixtures (`10.0.0.117`, `10.0.0.179`), NEVER terminate unrelated live user streamers, NEVER mutate `~/Library/LaunchAgents`, and NEVER clobber user entries in `config/custom_presets.json`, `config/playlists.json`, `config/devices.yaml`, or repo `.runtime/*`. Always run tests with `LIFX_LOOPBACK_ONLY=1` and isolated temp `LIFX_RUNTIME_DIR` / `LIFX_CONFIG_DIR`.
- **Legacy Boundary:** Keep [`effects/morning.py`](effects/morning.py) and [`lib/lights.py`](lib/lights.py) untouched as the only legacy `lifxlan` / BoomAudio (`sounddevice`/`numpy`) codepath.

## Architecture

### Modern Studio Core (Zero Dependencies — All 9 Studio Presets)

- **`lib/lan_engine.py`:** Native multi-interface UDP `56700` binary protocol (`GetService`/`StateService`, `GetLabel`/`StateLabel`, `GetExtendedColorZones`/`StateExtendedColorZones` `511/512`, `SetLightPower` `117`, `SetMultiZoneEffect` OFF `508`, atomic `SetExtendedColorZones` `510` 700-byte frames), stdlib `config/devices.yaml` parser, `TransportConfig` + `LoopbackPolicyError` (`ipaddress.is_loopback` guard), non-blocking `discover_multizone_fixtures()`, `run_live_effect()`, `ZoneDamper` (polar HSBK), and `RGBZoneDamper` (linear RGB + Kelvin).
- **`lib/fx_registry.py`:** Single-source `BUILTIN_PRESETS` registry for all 9 presets, `ModifierSpec` (finite validation, `0.008–0.96` brightness clamp so `afterglow:lowtide` preserves low-luminance troughs), `validate_identifier()`, strict non-clobbering JSON config loaders/savers (`ConfigLoadError`), C² quintic RGB+Kelvin `CrossDissolveEngine`, `_FrozenFrameSlot` (seamless mid-crossfade retargeting), and `OrchestratorEngine` (non-blocking `[WAIT]` → `[LIVE]` → `[RECONNECT]` background discovery/refresh, true pause freeze, speed-decoupled wall-`dt` output damping, atomic `start_playlist`/`_apply_cue`).
- **`lib/daemon_ipc.py`:** Zero-dependency `AF_UNIX` `0600` JSON-line server/client with `<= 98`-byte macOS socket path fallback (`/tmp/lifx-studio-<hash>.sock` + `.runtime/studio.sock.path` pointer), active-listener collision guard, inode-safe unlink, strict RFC-8259 non-finite JSON rejection (`NaN`/`Infinity` refused), and bounded per-client timeout/size guards (`<= 0.5 s`, `<= 64 KiB`).
- **`cli/deploy.py`:** Single-owner UDP `56700` governance — `fcntl.flock`-backed `LiveOwnerLock` markers in `.runtime/live_owners/`, token-aware `classify_streamer_command()` detecting live TUIs, `play`, `orchestrate`, `_daemon`, and standalone scripts, PID-verified `SIGTERM → SIGKILL` stop escalation (`stop_conflicting_streamers()`), detached background daemon deployment, and `KeepAlive` macOS LaunchAgent management.
- **`cli/tui.py` & `cli/wizard.py` & `cli/studio_cli.py`:**
  - `cli/tui.py`: Responsive `80×24`+ TrueColor TUI using ANSI/Unicode width primitives (`visible_width`, `visible_truncate`, `sanitize_display_text`), `\x1b[K` per-line erase, byte-safe `_read_key()` + incremental `KeyDecoder` (extended CSI, SGR/X10 mouse, bracketed paste with orphaned-paste timeout, UTF-8), `1–9` jumps, `PgUp`/`PgDn`/`Home`/`End`, live detached-daemon telemetry banner, silent-stderr corrupt-JSON handling, and guaranteed `termios`/`?25h`/`?1049l`/signal restoration.
  - `cli/wizard.py`: 4-track guided wizard (`mood` [11 moods incl. `afterglow`, `overnight`, `starlight`], `fx` [all 9 engines], `show` [5 starter arcs incl. `midnight`], `deploy` [live daemon IPC + safe live-TUI handoff]), 80-column adaptive banners/swatches/choices, upfront identifier & finite-float validation, and non-clobbering corrupt-JSON protection.
  - `cli/studio_cli.py`: Top-level router (`list`, `status`, `play`, `orchestrate`, `preset`, `playlist`, `ctl`/`control`, `deploy`, `wizard`), boolean modifier negation (`--no-flip-vertical`, `--no-mirror-horizontal`), `playlist add-cue` saved-modifier preservation, and live `ctl` daemon control.

### Legacy Audio-Reactive Codepath (`effects/morning.py` Only)

Only [`effects/morning.py`](effects/morning.py) (plus [`lib/lights.py`](lib/lights.py)) uses `lifxlan` (`MultiZoneLight`), `sounddevice`, and `numpy` for BoomAudio (device 5) capture:
- Each thread instantiates its own `MultiZoneLight` (staggered ≥100 ms; never shared across threads).
- Audio RMS (asymmetric attack `0.02` / decay `0.004`), spectral centroid color seed (20–8000 Hz), bass-transient origin re-seeding (60–200 Hz), circular zone propagation delay buffer, and 4 waveform modulation shapes (`ease`, `spring`, `bounce`, `wobble`).
- Optional legacy install: `pip3 install lifxlan sounddevice numpy --break-system-packages`.

## HSBK Reference

```text
Hue:        0–360° (studio float) / 0–65535 (wire 16-bit: 0=red, 10922=yellow, 21845=green, 43690=blue, 54613=magenta)
Saturation: 0.0–1.0 (studio)      / 0–65535 (wire: 0=white/neutral, 65535=full color)
Brightness: 0.008–0.96 (studio)   / 0–65535 (wire)
Kelvin:     1500–9000 (1500=candle, 2700=warm white, 4000=neutral, 6500=daylight)
```

## Effects Inventory (9 Zero-Dep Studio Presets + 1 Legacy Audio Script)

| File | Preset / Role | Transport | Notes |
|---|---|---|---|
| [`effects/solstice.py`](effects/solstice.py) | `solstice` | `lib/lan_engine.py` (zero-dep) | Warm 5-layer thermal drift, +4.6 s phase-continuous bottom→top buoyancy, OU shimmer. Variants: `hearth` (default), `golden_hour`, `ember_lounge`, `desert_dusk`. |
| [`effects/bioluminescence.py`](effects/bioluminescence.py) | `bioluminescence` | `lib/lan_engine.py` (zero-dep) | Swimming particles + 1D phosphor decay field over abyssal navy, ~1.5 s mirrored vertical wake echoes. |
| [`effects/aurora_curtain.py`](effects/aurora_curtain.py) | `aurora_curtain` | `lib/lan_engine.py` (zero-dep) | Domain-warped drapery folds stratified by altitude (`557.7 nm` emerald Bottom → `630.0 nm` violet/magenta Top). |
| [`effects/pendulum_loom.py`](effects/pendulum_loom.py) | `pendulum_loom` | `lib/lan_engine.py` (zero-dep) | 5 detuned harmonic oscillators (`1 : 1.09 : 1.19 : 1.31 : 1.44`) with RGB screen-blend crossings & hourglass Top↔Bottom symmetry. |
| [`effects/monsoon_glass.py`](effects/monsoon_glass.py) | `monsoon_glass` | `lib/lan_engine.py` (zero-dep) | Storm-indigo raindrop bokeh crossing C² neutral-silver saturation bridge (`blend_bokeh_bridge`) + Top→Bottom cloud swells. |
| [`effects/stained_prism.py`](effects/stained_prism.py) | `stained_prism` | `lib/lan_engine.py` (zero-dep) | Physical RGB chromatic dispersion caustics with sunlit white cores and slanted Top→Bottom parallax. |
| [`effects/zen_tide.py`](effects/zen_tide.py) | `zen_tide` | `lib/lan_engine.py` (zero-dep) | Minimalist James Turrell Kelvin sculpture (`1750K` beeswax ↔ `5800K` skylight) with standing-wave ribs. |
| [`effects/afterglow.py`](effects/afterglow.py) | `afterglow` | `lib/lan_engine.py` (zero-dep) | Late-night unsynced Top/Bottom breathing, hue-span drift, shimmer, rolling swells. Variants: `afterglow` (default), `velvet`, `candlelight`, `noir`, `lowtide` (5 h overnight dimming/slowing C¹ arc). |
| [`effects/night_sky.py`](effects/night_sky.py) | `night_sky` | `lib/lan_engine.py` (zero-dep) | Importable module: deep twilight blue-violet sky + smooth localized starlight twinkles (RGB-damped, frame-rate independent). |
| [`effects/night-sky.py`](effects/night-sky.py) | `night_sky` CLI wrapper | `lib/lan_engine.py` (zero-dep) | Backward-compatible hyphenated entrypoint (import-safe, delegates to `effects/night_sky.py`). |
| [`effects/studio.py`](effects/studio.py) | Unified standalone CLI | `lib/fx_registry.py` + `lib/lan_engine.py` | Delegates directly to `BUILTIN_PRESETS` (`--list`, `--variant`, `--brightness`, `--speed`, `--fps`, `--dry-run`). |
| [`effects/morning.py`](effects/morning.py) | Legacy audio-reactive | `lifxlan` + BoomAudio | Untouched legacy BoomAudio golden-hour script (uses `lib/lights.py`). |

## Environment Variables (Exact Runtime Surface)

All 11 runtime `LIFX_*` environment variables read by `lib/*.py` and `cli/*.py`:

| Variable | Default | Module(s) | Purpose |
|---|---|---|---|
| `LIFX_LOOPBACK_ONLY` | `0` (off) | `lib/lan_engine.py` | Strict loopback-only UDP safety mode (`1`/`true`/`yes`/`on`); disables broadcast & fallback hints; raises `LoopbackPolicyError` on any non-loopback target. |
| `LIFX_DISCOVERY_TARGETS` | unset | `lib/lan_engine.py` | Comma-separated `host:port` unicast discovery targets (disables broadcast & fallback hints when set). |
| `LIFX_LAN_PORT` | `56700` | `lib/lan_engine.py` | Default LIFX LAN UDP port when omitted in targets. |
| `LIFX_DEVICES_CONFIG` | `config/devices.yaml` | `lib/lan_engine.py` | Overrides path to canonical devices YAML config. |
| `LIFX_DISCOVERY_TIMEOUT` | `2.4` (s) | `lib/lan_engine.py`, `cli/studio_cli.py` | UDP discovery response timeout in seconds. |
| `LIFX_RETRY_INTERVAL` | `4.0` (s) | `lib/lan_engine.py` | Offline / reconnecting discovery retry interval in seconds. |
| `LIFX_REFRESH_INTERVAL` | `60.0` (s) | `lib/lan_engine.py` | Background non-blocking fixture refresh / DHCP tracking interval in seconds. |
| `LIFX_RECONNECT_ERRORS` | `40` | `lib/lan_engine.py` | Consecutive UDP send `OSError` count before immediately waking reconnect discovery. |
| `LIFX_RUNTIME_DIR` | `.runtime/` | `cli/deploy.py` | Overrides runtime directory for `studio.pid`, `studio.state.json`, `studio.log`, `studio.sock`, and `live_owners/`. |
| `LIFX_DAEMON_SOCK` | `.runtime/studio.sock` | `cli/deploy.py` | Overrides Unix domain IPC socket path (auto-hashes to `/tmp/lifx-studio-<hash>.sock` when default exceeds 98 bytes). |
| `LIFX_CONFIG_DIR` | `config/` | `lib/fx_registry.py`, `cli/deploy.py` | Overrides directory for `custom_presets.json` and `playlists.json`. |

## Common Commands

```bash
# Interactive TrueColor TUI (1-9 jump, [W] Wizard, [d] Deploy, [:] Command bar)
lifx-studio

# Guided 4-track Wizard (mood | fx | show | deploy)
lifx-studio wizard
lifx-studio wizard mood

# Inspect fixtures, streamers, live daemon IPC, and LaunchAgents
lifx-studio status
lifx-studio list

# Foreground streaming & playlist orchestration
lifx-studio play afterglow --variant lowtide --takeover
lifx-studio play rose_aurora --no-flip-vertical --dry-run --dry-seconds 5
lifx-studio orchestrate late_night_journey --takeover

# Scriptable custom preset & playlist CRUD (add-cue preserves saved preset modifiers)
lifx-studio preset save warm_zen --base zen_tide --kelvin-offset -600 --brightness 0.85
lifx-studio playlist create evening solstice:hearth@120:8 afterglow:lowtide@180:10
lifx-studio playlist add-cue evening --preset rose_aurora --no-flip-vertical

# Detached daemon & LaunchAgent deployment + hot Unix-socket IPC control (`ctl` / `control`)
lifx-studio deploy daemon playlist:late_night_journey
lifx-studio ctl status --json
lifx-studio ctl preset night_sky --transition 3.0
lifx-studio ctl tune --brightness 0.75 --no-mirror-horizontal
lifx-studio ctl pause
lifx-studio ctl resume
lifx-studio deploy stop
```

## Verification Suite

Run all Sprint 01–05 tests (loopback UDP mock fixtures, 9-preset × all-variants optical/modifier matrix, real `80×24` PTY TUI & Wizard tracks, isolated ownership/IPC, and doc-code consistency) on stock `/usr/bin/python3` (`3.9.6`):

```bash
LIFX_LOOPBACK_ONLY=1 /usr/bin/python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

See [`docs/CLI-MANUAL.md`](docs/CLI-MANUAL.md) for the complete command, hotkey, IPC, environment-variable, and schema reference.
