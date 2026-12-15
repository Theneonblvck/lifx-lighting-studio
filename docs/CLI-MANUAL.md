# `lifx-studio` CLI Manual

Complete operational manual for the **LIFX Lighting Studio** responsive TrueColor TUI, 4-track guided wizard, 9-preset/playlist orchestrator, local Unix-socket daemon control plane (`ctl`), and daemon/LaunchAgent deployment CLI.

---

## Table of Contents

1. [Synopsis & Global Options](#1-synopsis--global-options)
2. [Startup Safety, Ownership & Conflict Resolution](#2-startup-safety-ownership--conflict-resolution)
3. [Interactive TrueColor TUI](#3-interactive-truecolor-tui)
   - [Live Layout](#live-layout)
   - [Hotkey Reference](#hotkey-reference)
   - [Live Modifiers & Ranges](#live-modifiers--ranges)
   - [Inline Modal Wizards](#inline-modal-wizards)
   - [Command Palette (`:`)](#command-palette-)
4. [Guided 4-Track Wizard (`lifx-studio wizard`)](#4-guided-4-track-wizard-lifx-studio-wizard)
5. [Subcommand Reference](#5-subcommand-reference)
   - [`list`](#list)
   - [`status`](#status)
   - [`play`](#play)
   - [`orchestrate`](#orchestrate)
   - [`preset` (`save` | `show` | `delete`)](#preset-save--show--delete)
   - [`playlist` (`create` | `add-cue` | `show` | `delete`)](#playlist-create--add-cue--show--delete)
   - [`ctl` / `control` (Live Daemon IPC)](#ctl--control-live-daemon-ipc)
   - [`deploy` (`daemon` | `launchagent` | `stop`)](#deploy-daemon--launchagent--stop)
   - [`wizard`](#wizard)
6. [Configuration, Runtime Files & Validation](#6-configuration-runtime-files--validation)
7. [Environment Variables](#7-environment-variables)
8. [Verification Suite & Workflow Recipes](#8-verification-suite--workflow-recipes)
9. [Troubleshooting & Operations](#9-troubleshooting--operations)

---

## 1. Synopsis & Global Options

```text
lifx-studio [GLOBAL OPTIONS]
lifx-studio <subcommand> [SUBCOMMAND OPTIONS]
```

Running `lifx-studio` with no subcommand launches the **Interactive TrueColor TUI** (requires a TTY). All 9 built-in studio presets (`solstice`, `bioluminescence`, `aurora_curtain`, `pendulum_loom`, `monsoon_glass`, `stained_prism`, `zen_tide`, `afterglow`, `night_sky`) run with zero third-party dependencies on stock macOS `/usr/bin/python3` (`3.9.6`).

### Global Options (TUI Mode)

| Flag | Default | Description |
|---|---|---|
| `--live` | auto | Require live LAN UDP `56700` streaming on startup (exits non-zero cleanly with `--takeover` guidance if another streamer owns UDP `56700`; never dual-streams). |
| `--preview` | off | Launch in safe virtual preview mode (zero UDP packets; full 24-zone terminal rendering). |
| `--takeover` | off | Stop conflicting local streamers & unload competing LaunchAgents, then stream live. |
| `--preset <name>` | `solstice` | Initial built-in or custom preset to load into the TUI. |
| `--variant <name>` | `None` (preset default) | Initial sub-variant (`hearth`, `golden_hour`, `ember_lounge`, `desert_dusk` for `solstice`; `afterglow`, `velvet`, `candlelight`, `noir`, `lowtide` for `afterglow`). Defaults to the chosen preset's `default_variant`. |
| `--playlist <name>` | none | Start orchestrating a saved playlist immediately on TUI launch. |
| `--fps <float>` | `20.0` | Streaming / synthesis frame rate in Hz (clamped `5.0–40.0`). |
| `--device <sel>` | `all` | Fixture filter: `all` or comma-separated serial (`id:...`), label, or IP. |

---

## 2. Startup Safety, Ownership & Conflict Resolution

LIFX LAN animations rely on exclusive ownership of UDP `56700` zone writes per fixture — two concurrent streamers will visibly flicker against each other. `lifx-studio` enforces single-owner discipline across every mode:

- **Live Owner Tracking & Mutex (`LiveOwnerLock` + `udp56700.lock`):** Live TUI sessions, foreground `play`/`orchestrate` runs, detached `_daemon` processes, and standalone `effects/*.py` scripts hold an exclusive non-blocking `fcntl.flock` UDP `56700` mutex (`0700` `/tmp/lifx-studio-<uid>/udp56700.lock` on real LAN) alongside per-PID owner markers under `.runtime/live_owners/<pid>.json`. Token-aware command classification (`cli/deploy.py`) detects live TUIs, CLI streams, `-m` module invocations, daemons, standalone scripts (`afterglow.py`, `night_sky.py`, `night-sky.py`, `solstice.py`, `studio.py`), and legacy scripts while ignoring read-only commands (`list`, `status`, `ctl`, `--preview`) and non-Python editors. Without `--takeover`, `play`, `orchestrate`, `--live`, `_daemon`, and standalone scripts fail fast cleanly rather than dual-streaming.
- **No external streamer detected** → Interactive TUI and daemons start in non-blocking live mode: if LAN fixtures are temporarily offline at boot, the engine stays in **`[WAIT]`** (auto-retrying discovery in the background without silently downgrading to eternal preview) and attaches **`[LIVE]`** automatically the instant fixtures appear. Background periodic refresh tracks DHCP IP changes and newly powered fixtures without stalling the 20 Hz frame loop.
- **External streamer already running** → Interactive TUI opens in **Safe Virtual Preview Mode** (zero UDP egress) and displays an amber warning banner (plus live detached-daemon IPC telemetry when a studio daemon is running). Press **`d` → `1`** inside the TUI (or pass `--takeover`) to cleanly take over hardware.
- **Safe Wizard & Deploy Handoff:** Deploying a daemon or LaunchAgent from inside a live TUI (via `d` or `W`) releases the TUI's live socket and `LiveOwnerLock` *before* stopping conflicts or launching the daemon, preventing both dual-streamer overlap and TUI self-termination.
- **Reliable Stop Escalation (`SIGTERM → SIGKILL`):** `stop_conflicting_streamers()` verifies PIDs against live streamer signatures/locks (preventing PID-reuse kills of unrelated processes), sends `SIGTERM`, waits cleanly for graceful settle, escalates to `SIGKILL` only for stubborn streamers, and updates `.runtime/studio.state.json` + removes stale `.runtime/studio.pid`.
- **Firmware `MOVE` clearing & Graceful Settle:** On live connect, `lifx-studio` sends `SetLightPower (117)` and `SetMultiZoneEffect OFF (508)` so onboard bulb effects never fight host-driven transitions. On quit (`q`, `Ctrl+C`, `SIGTERM`), the engine transmits a final smooth resting `510` settle frame (`1200 ms` in studio/daemon; `1500 ms` in standalone `afterglow.py`/`night_sky.py`) before closing sockets.

---

## 3. Interactive TrueColor TUI

Launch with `lifx-studio` (or `lifx-studio --preview` / `lifx-studio --takeover`). Designed to stay crisp, legible, and flicker-free from **`80×24`** up to wide screens (`132×36+`), with dynamic ANSI/Unicode width budgeting, per-line erase (`\x1b[K`), live `SIGWINCH` terminal resize handling, and guaranteed terminal restoration (`?25h`, `?1049l`, original `termios`, restored signal handlers) on `q`, `Ctrl+C`, `SIGTERM`, or unexpected error.

### Live Layout

```text
LIFX LIGHTING STUDIO  ● LIVE 20Hz  │  solstice [hearth]
Fixtures: LightLines #2 (B) (bottom @ 10.0.0.179), LightLines #1 (T) (top @ 10.0.0.117)
────────────────────────────────────────────────────────────────────────────────
  TOP ████████████████████████████████████████████████  39% · 2269K
  BOT ████████████████████████████████████████████████  32% · 2131K
  ♫ late_night_journey  Cue 1/4  [━━━━━━━━━━──────────]   62s left  ([n] next)
────────────────────────────────────────────────────────────────────────────────
[1] Presets / Orchestrations (Tab)     │ Live Modifiers (zero-restart hot tuning)
▸● 1 solstice          Warm Thermal    │   Brightness  ━━━━━━━●────────  1.00x [b/B]
   2 bioluminescence   Organic Ocean   │   Speed       ━━━━●───────────  1.00x [s/S]
   3 aurora_curtain    Atmospheric     │   Hue Shift   ━━━━━━━━●───────    +0° [h/H]
   4 pendulum_loom     Kinetic Phase   │   Saturation  ━━━━━━━━━━●─────  1.00x [c/C]
   5 monsoon_glass     Neo-Noir Weather│   Kelvin Off  ━━━━━━●─────────    +0K [k/K]
   6 stained_prism     Optical Caustics│   Crossfade   ━━━━●───────────   4.0s [[/]]
   7 zen_tide          Architectural   │   Variant: hearth [v] Flip: off [f] Mir: off [m]
   8 afterglow         Late-Night      │
   9 night_sky         Celestial       │
────────────────────────────────────────────────────────────────────────────────
↑↓ Nav  ⏎ Crossfade  1-9 Jump  Tab View  b/B s/S h/H c/C k/K Tune  v Var ...
```

When a detached studio daemon is active, the TUI automatically polls its Unix IPC socket and renders a live daemon telemetry banner (active PID, preset/variant or playlist cue, and live connection state).

### Hotkey Reference

Extended terminal escape sequences (`Delete`, `Insert`, `F1–F12`, SGR/X10 mouse events, bracketed paste, and multi-byte UTF-8) are decoded safely without leaking stray characters as accidental hotkeys.

| Key | Action |
|---|---|
| `↑` / `↓` | Move cursor through active catalog tab (Presets or Orchestrations), scrolling viewport cleanly. |
| `PgUp` / `PgDn` | Page up / down through long preset or playlist lists. |
| `Home` / `End` | Jump directly to the first / last entry in the active catalog tab. |
| `Enter` (`⏎`) | Cross-dissolve into highlighted preset (using current Crossfade duration) or start highlighted playlist. |
| `1` – `9` | Instant cross-dissolve jump to built-in presets `1–9` (`solstice`, `bioluminescence`, `aurora_curtain`, `pendulum_loom`, `monsoon_glass`, `stained_prism`, `zen_tide`, `afterglow`, `night_sky`). |
| `Tab` / `Shift+Tab` | Toggle left panel between **Presets** (built-in + custom `★`) and **Orchestrations** (playlists `♫`). |
| `b` / `B` | Decrease / increase **Brightness** (`-0.05` / `+0.05`). |
| `s` / `S` | Decrease / increase **Speed** (`-0.10` / `+0.10`). |
| `h` / `H` | Rotate **Hue Shift** (`-10°` / `+10°`). |
| `c` / `C` | Decrease / increase **Saturation Scale** (`-0.08` / `+0.08`). |
| `k` / `K` | Shift **Kelvin Offset** (`-150K` / `+150K`). |
| `[` / `]` | Decrease / increase **Crossfade** duration (`-0.5 s` / `+0.5 s`, range `0.5–15.0 s`). |
| `v` | Cycle sub-variant of the active preset (`solstice`: `hearth` → `golden_hour` → `ember_lounge` → `desert_dusk`; `afterglow`: `afterglow` → `velvet` → `candlelight` → `noir` → `lowtide`). |
| `f` | Toggle **Vertical Flip** (swaps Top ↔ Bottom roles and rebuilds renderers immediately, even while paused). |
| `m` | Toggle **Horizontal Mirror** (reverses zone indices `0..23` ↔ `23..0`). |
| `0` | Reset all live modifiers back to clean defaults. |
| `Space` | True pause / resume (freezes all stateful animation clocks, dampers, crossfade, and cue countdown with `<= 1e-4` drift while modifiers remain live). |
| `n` / `N` | Skip to **Next** / **Previous** cue while orchestrating a playlist (atomic validation; broken cues surface an inline notice without crashing). |
| `r` | Re-run multi-interface LAN fixture discovery. |
| `w` | Open **Save Custom Preset** prompt (validates identifier upfront; saves to `config/custom_presets.json`). |
| `W` | Launch the full **4-Track Guided Wizard** (hands off live ownership cleanly if deploying; auto-crossfades result on return). |
| `e` | Open **Add Cue to Playlist** builder (captures current live preset + variant + modifiers; validates name & finite positive duration). |
| `x` | Delete highlighted custom preset (`★`) or playlist (`♫`) with confirmation. |
| `d` | Open **Deployment Center** (`1` Live Takeover, `2` Detach Daemon, `3` Install LaunchAgent, `4` Stop All External, `5` Safe Preview). |
| `:` | Open inline **Command Palette** (finite numeric validation; errors display cleanly in the notice bar). |
| `?` | Toggle quick action reminder. |
| `q` / `Ctrl+C` | Quit TUI cleanly (restores terminal screen/termios and sends resting settle frame if live). |

### Live Modifiers & Ranges

All modifiers apply non-destructively in real time on every frame without restarting the stream. Output damping runs on real wall-clock `dt` (decoupled from `speed`), keeping tactile smoothness consistent across `0.20x–3.00x`:

| Modifier | JSON Field | Range | Default | Effect |
|---|---|---|---|---|
| Brightness | `brightness` | `0.15 – 2.00` | `1.0` | Multiplies rendered zone luminance (clamped to `0.008–0.96` so low-luminance presets like `afterglow:lowtide` retain deep overnight troughs). |
| Speed | `speed` | `0.20 – 3.00` | `1.0` | Scales simulation clock delta `sim_dt` smoothly while keeping output damper timing wall-clock consistent. |
| Hue Shift | `hue_shift` | `-180° .. +180°` | `0.0` | Rotates hue circularly across all 24 zones. |
| Saturation | `sat_scale` | `0.00 – 1.50` | `1.0` | Scales saturation (`0.0` = monochrome white/Kelvin; `>1.0` = richer chroma). |
| Kelvin Offset | `kelvin_offset` | `-1500K .. +2000K` | `0.0` | Shifts white-point temperature (clamped to `1500K–9000K`). |
| Vertical Flip | `flip_vertical` | `true` / `false` | `false` | Swaps `top` and `bottom` fixture choreography roles. |
| Horizontal Mirror | `mirror_horizontal` | `true` / `false` | `false` | Mirrors spatial output horizontally (`zone 0 ↔ zone 23`). |

### Inline Modal Wizards

- **`w` (Save Custom Preset)**: Prompts for a valid unique preset identifier and description, saving the current base engine, active variant, and all 7 live modifiers into `config/custom_presets.json` (refusing to clobber corrupt JSON).
- **`e` (Add Cue to Playlist)**: Prompts for a playlist name (existing or validated new name), finite positive hold duration, and non-negative crossfade duration, then appends the current tuned look as a cue in `config/playlists.json`.
- **`d` (Deployment Center)**:
  - `1` — **Takeover Live LAN**: Stops conflicting streamers/LaunchAgents, acquires `LiveOwnerLock(live=True)`, and streams live inside the TUI.
  - `2` — **Detach Background Daemon**: Releases TUI live ownership first and spawns a detached background daemon running the current preset/playlist.
  - `3` — **Install Persistent LaunchAgent**: Releases TUI live ownership first, then writes and bootstraps `~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist`.
  - `4` — **Stop All External**: Releases live ownership, terminates running streamers (`SIGTERM → SIGKILL`), and unloads studio/legacy LaunchAgents.
  - `5` — **Safe Preview Mode**: Closes UDP socket, sets `LiveOwnerLock(live=False)`, and continues rendering locally in virtual preview.

### Command Palette (`:`)

Press `:` inside the TUI and enter any command (non-finite numbers like `nan`/`inf` and unknown presets/playlists are rejected cleanly in the notice bar without leaving alternate-screen mode):

| Command | Example | Action |
|---|---|---|
| `play <preset>` / `load <preset>` | `:play night_sky` | Crossfade into a built-in or custom preset. |
| `playlist <name>` / `orch <name>` / `orchestrate <name>` | `:playlist late_night_journey` | Start orchestrating a saved playlist atomically. |
| `variant <name>` | `:variant lowtide` | Crossfade into another variant of the active preset. |
| `bri <float>` / `brightness <float>` | `:bri 0.75` | Set exact finite brightness scale. |
| `speed <float>` / `spd <float>` | `:speed 0.8` | Set exact finite tempo scale. |
| `hue <deg>` / `hue_shift <deg>` | `:hue -25` | Set exact finite hue rotation in degrees. |
| `sat <float>` / `sat_scale <float>` | `:sat 0.85` | Set exact finite saturation multiplier. |
| `kelvin <delta>` / `temp <delta>` | `:kelvin -400` | Set exact finite Kelvin offset. |
| `fade <sec>` | `:fade 8` | Set finite cross-dissolve duration in seconds (`0.5–15.0`). |
| `save <name>` | `:save warm_rain` | Quick-save current look as a validated custom preset. |
| `wizard [track]` | `:wizard show` | Launch the guided wizard (optional track: `mood`, `fx`, `show`, `deploy`). |
| `discover` | `:discover` | Re-scan LAN for multizone fixtures. |
| `reset` | `:reset` | Reset all live modifiers to defaults. |

---

## 4. Guided 4-Track Wizard (`lifx-studio wizard`)

Launch from any terminal (`lifx-studio wizard [mood|fx|show|deploy] [--no-lan]`) or from inside the TUI (`W` or `:wizard`). All banners, dual-tube swatches, and numbered choices adapt cleanly to `80×24` terminals.

- Press **`Enter`** at any prompt to accept the highlighted default.
- Type **`b`** or **`back`** to step backward without losing earlier choices.
- Type **`q`** or press **`Ctrl+C`** to exit cleanly with zero partial writes.
- Invalid preset/playlist identifiers and non-finite numeric values (`nan`, `inf`) are rejected upfront with clear re-prompts; corrupt JSON config files are never clobbered.

### Track 1: `mood` — Mood-to-FX Designer
1. Choose one of **11** atmospheric moods:
   - `hearth` (Cozy Hearth & Warm Ember → `solstice:hearth`)
   - `lounge` (Deep Late-Night Smolder → `solstice:ember_lounge`)
   - `afterglow` (Late-Night Afterglow → `afterglow:afterglow`)
   - `overnight` (Overnight Lowtide Drift → `afterglow:lowtide`, 5 h sleep sink)
   - `starlight` (Starlight Night Sky → `night_sky`)
   - `aurora` (Ethereal Boreal Sky → `aurora_curtain`)
   - `rain` (Neo-Noir Rainy Window → `monsoon_glass`)
   - `ocean` (Abyssal Bioluminescence → `bioluminescence`)
   - `prism` (Cathedral Solar Prism → `stained_prism`)
   - `zen` (Minimalist Architectural Zen → `zen_tide`)
   - `kinetic` (Hypnotic Kinetic Weave → `pendulum_loom`)
2. Choose room luminance (`0.55x`, `0.80x`, `1.00x`, `1.30x`).
3. Choose motion pace (`0.60x`, `0.85x`, `1.00x`, `1.45x`).
4. Apply an optional tonal/spatial twist (Pure, Warmer/Candlelit, Airy/Crisp, Soft Pastel, Invert Vertical Strata).
5. Inspect a multi-timestamp **24-bit TrueColor dual-tube preview** (`t=3.0s`, `t=14.0s`), then save, deploy as daemon/LaunchAgent (releasing live TUI ownership automatically), return to the studio session, or jump directly into Track 2 (`fx`) to sculpt individual sliders.

### Track 2: `fx` — Custom FX Preset Builder
1. Browse all **9** built-in engines — each displayed beside a live TrueColor mini-swatch — and pick a variant when applicable (`solstice` × 4, `afterglow` × 5).
2. Enter finite values for all 7 modifiers (`brightness`, `speed`, `hue_shift`, `sat_scale`, `kelvin_offset`, `flip_vertical`, `mirror_horizontal`).
3. Review the rendered dual-tube TrueColor preview (with option to loop back and re-tune).
4. Enter a validated custom preset name and save to `config/custom_presets.json`, with optional immediate daemon or LaunchAgent deployment.

### Track 3: `show` — Show / Playlist Orchestrator Builder
1. Validate the playlist name upfront at Step 1, add a description, choose Loop vs. Play Once, and pick one of **5** starter templates:
   - `blank` — Start from Blank Cue List
   - `evening` — Evening Wind-Down Arc (`solstice:golden_hour` → `solstice:hearth` → `monsoon_glass` → `solstice:ember_lounge`)
   - `gallery` — Modern Gallery Cycle (`zen_tide` → `stained_prism` → `pendulum_loom`)
   - `cosmos` — Cosmic & Deep Ocean (`aurora_curtain` → `bioluminescence` → `pendulum_loom`)
   - `midnight` — Midnight Unwind (`afterglow:afterglow` → `night_sky` → `afterglow:lowtide`)
2. Interactively add cues (from any built-in or custom preset, with per-cue hold time, crossfade duration, and brightness) or remove the last cue while viewing the live TrueColor cue timeline and total cycle length.
3. Save to `config/playlists.json` and optionally deploy live.

### Track 4: `deploy` — Live Deployment & LaunchAgent Setup
1. Scans live LAN fixtures (skippable via `--no-lan`), active local streamers, **live detached daemon IPC telemetry** (PID, active preset/playlist, connection state, fixture count), and loaded macOS LaunchAgents (with safe `stop_all` option that releases TUI live mode without self-terminating the TUI).
2. Pick a single preset (built-in/custom) or orchestrated playlist.
3. Choose runtime mode: **Dry-Run Preview** (prints daemon command + full XML plist), **Detached Background Daemon**, or **Persistent macOS LaunchAgent**.
4. Review summary and confirm before mutating live processes or `~/Library/LaunchAgents`.

---

## 5. Subcommand Reference

### `list`
List all 9 built-in presets (with sub-variants), custom saved presets, and orchestration playlists.

```bash
lifx-studio list
```

### `status`
Inspect live LAN fixtures (including a 24-bit TrueColor bar read back directly from hardware via `GetExtendedColorZones`), active local streamers, **live detached-daemon Unix IPC telemetry** (PID, state, preset/variant, playlist cue, fixtures count, packets sent, uptime), saved daemon state, and macOS LaunchAgents.

```bash
lifx-studio status [--no-lan]
```
- `--no-lan`: Skip LAN UDP discovery and report local process/IPC/daemon/LaunchAgent state only.

### `play`
Stream a built-in or custom preset in the foreground (or validate via `--dry-run`). When playing a saved custom preset, its saved modifiers are loaded automatically and only flags you explicitly pass override them.

```bash
lifx-studio play <preset> [MODIFIER FLAGS] [--fps 20] [--device all] [--takeover] [--dry-run] [--dry-seconds 12]
```

**Modifier flags** (shared across `play`, `preset save`, `playlist add-cue`, `deploy daemon`, `deploy launchagent`, and `ctl tune` except `--variant`):
- `--variant <name>`: Sub-variant (`hearth`, `golden_hour`, `ember_lounge`, `desert_dusk` for `solstice`; `afterglow`, `velvet`, `candlelight`, `noir`, `lowtide` for `afterglow`).
- `--brightness <float>`: Finite `0.15–2.0`
- `--speed <float>`: Finite `0.20–3.0`
- `--hue-shift <deg>`: Finite `-180..+180`
- `--sat-scale <float>`: Finite `0.0–1.5`
- `--kelvin-offset <K>`: Finite `-1500..+2000`
- `--flip-vertical` / `--no-flip-vertical`: Explicitly enable or negate vertical Top ↔ Bottom choreography flip (mutually exclusive).
- `--mirror-horizontal` / `--no-mirror-horizontal`: Explicitly enable or negate horizontal zone mirroring (mutually exclusive).

### `orchestrate`
Run a multi-cue playlist from `config/playlists.json` in the foreground with seamless C² cross-dissolves between cues.

```bash
lifx-studio orchestrate <playlist> [--once] [--fps 20] [--device all] [--takeover] [--dry-run] [--dry-seconds 20]
```
- `--once`: Run through the cue list once instead of looping.

### `preset` (`save` | `show` | `delete`)
Scriptable CRUD for custom modified presets stored in `config/custom_presets.json`.

```bash
# Save a new custom preset derived from any of the 9 built-in engines
lifx-studio preset save <name> --base <builtin> [--description "..."] [MODIFIER FLAGS]

# Print resolved JSON metadata & modifiers for any built-in or custom preset
lifx-studio preset show <name>

# Remove a custom preset (built-ins are protected; legacy identifiers remain readable & deletable)
lifx-studio preset delete <name>
```

### `playlist` (`create` | `add-cue` | `show` | `delete`)
Scriptable CRUD for orchestration cue lists stored in `config/playlists.json`.

```bash
# Create a playlist from compact cue specs: preset[:variant][@hold_sec[:fade_sec]]
lifx-studio playlist create <name> <cue_spec> [<cue_spec> ...] [--description "..."] [--once]

# Append a cue with full per-cue modifiers (preserves saved custom-preset modifiers unless overridden!)
lifx-studio playlist add-cue <name> --preset <preset> [--duration 60] [--transition 6] [MODIFIER FLAGS]

# Print playlist JSON
lifx-studio playlist show <name>

# Delete a playlist
lifx-studio playlist delete <name>
```

**Modifier preservation on `playlist add-cue`:** Referencing a custom preset (e.g., `--preset velvet_hearth` or `--preset rose_aurora`) inherits ALL of its saved modifiers and variant automatically; pass `--brightness 0.9` or `--no-flip-vertical` to override only specific fields while preserving the rest.

**Cue Spec Grammar (`playlist create`)**:
- `night_sky` → hold `60 s`, crossfade `6 s`
- `afterglow:lowtide@300` → variant `lowtide`, hold `300 s`, crossfade `6 s`
- `monsoon_glass@90:10` → hold `90 s`, crossfade `10 s`

### `ctl` / `control` (Live Daemon IPC)
Inspect and hot-control a running detached studio daemon over its local `AF_UNIX` socket (`lib/daemon_ipc.py`) without restarting the process or snapping fixture colors. Every `ctl` (alias `control`) verb accepts `--json` for machine-readable output.

```bash
lifx-studio ctl status [--json]
lifx-studio ctl preset <preset> [--variant <name>] [--transition <sec>] [--json]
lifx-studio ctl playlist <playlist> [--once] [--json]
lifx-studio ctl next-cue [--json]
lifx-studio ctl prev-cue [--json]
lifx-studio ctl pause [--json]
lifx-studio ctl resume [--json]
lifx-studio ctl toggle-pause [--json]
lifx-studio ctl reset [--json]
lifx-studio ctl cycle-variant [--transition <sec>] [--json]
lifx-studio ctl tune [--brightness <f>] [--speed <f>] [--hue-shift <deg>] [--sat-scale <f>] \
                     [--kelvin-offset <K>] [--flip-vertical|--no-flip-vertical] \
                     [--mirror-horizontal|--no-mirror-horizontal] [--json]
```

- `ctl` and `control` are identical aliases (e.g., `lifx-studio control status --json`).
- `--transition <sec>` controls the C² cross-dissolve duration (default `3.5 s` on `ctl preset`, `2.5 s` on `ctl cycle-variant`; must be finite `>= 0`).
- Non-finite inputs (`nan`, `inf`), invalid presets/playlists, or calling `ctl` when no daemon is running exit non-zero cleanly with an `Error:` message on `stderr` (no traceback) and leave a running daemon's 20 Hz stream uninterrupted.

### `deploy` (`daemon` | `launchagent` | `stop`)
Deploy presets or playlists persistently, or stop all active streamers cleanly.

```bash
# Deploy detached background daemon (target: <preset>, <preset>:<variant>, or playlist:<name>)
lifx-studio deploy daemon <target> [MODIFIER FLAGS] [--fps 20] [--device all] [--once] [--dry-run]

# Install & bootstrap persistent macOS LaunchAgent (KeepAlive + RunAtLoad)
lifx-studio deploy launchagent <target> [MODIFIER FLAGS] [--fps 20] [--device all] [--once] [--dry-run]

# Stop studio daemon, unload studio & legacy LaunchAgents, stop conflicting scripts
lifx-studio deploy stop [--uninstall-agent]
```
- `--dry-run`: Prints the exact detached command line or LaunchAgent XML plist (including explicit `--no-flip-vertical` / `--no-mirror-horizontal` JSON overrides) without touching running processes or `~/Library/LaunchAgents`.
- `--uninstall-agent` (on `stop`): Also deletes `~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist`.

### `wizard`
Launch the guided 4-track interactive wizard.

```bash
lifx-studio wizard [mood|fx|show|deploy] [--no-lan]
```

---

## 6. Configuration, Runtime Files & Validation

| Path | Purpose |
|---|---|
| `config/devices.yaml` | Canonical fixture labels, MACs, fallback IPs, zone counts, and legacy BoomAudio settings (parsed directly by `lib/lan_engine.py`). |
| `config/custom_presets.json` | Persisted custom modified presets (`version: 1`, atomic writes, strict `allow_nan=False`). |
| `config/playlists.json` | Persisted multi-cue orchestration shows (`version: 1`, atomic writes, strict `allow_nan=False`). |
| `.runtime/studio.pid` | Self-owned PID written by the running daemon (including LaunchAgent `KeepAlive` respawns) right after IPC binds and removed cleanly on stop. |
| `.runtime/studio.state.json` | Lifecycle snapshot of the deployed daemon (`pid`, `running`, `alive`, `mode`, `target`, `modifiers`, `started_at`, `stopped_at`, `log_file`, `socket`). |
| `.runtime/studio.log` | Combined stdout/stderr log for detached background daemons. |
| `.runtime/studio.sock` | Local `0600` Unix domain IPC socket for `ctl` / `status` (falls back automatically to `0700` `/tmp/lifx-studio-<uid>/<hash>.sock` with pointer `.runtime/studio.sock.path` when path exceeds macOS's 98-byte safety cap). |
| `.runtime/live_owners/<pid>.json` | `fcntl.flock`-locked live-streamer ownership markers paired with the exclusive `udp56700.lock` mutex (automatically pruned after crashes/SIGKILL). |
| `~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist` | Persistent macOS LaunchAgent descriptor (`KeepAlive: true`, `RunAtLoad: true`). |
| `~/Library/Logs/lifx-lighting-studio.log` | Stdout/stderr log when running under `launchd`. |

### Identifier Validation & Corrupt-JSON Non-Clobbering
- **New custom preset & playlist names** are lowercased with whitespace normalized to `_` and must match `^[a-z0-9][a-z0-9_-]{0,63}$` while rejecting bare digits (`2`, `123` that collide with TUI jump hotkeys), empty/whitespace names, reserved prefixes (`playlist:`, `preset:`), `:`, `@`, `/`, `\`, leading `.` or `-`, control chars, and built-in preset names. Lookups match exact keys first (so pre-existing legacy names such as `"2"` remain readable, playable, and deletable) and fall back to normalized identifiers (e.g., `"Warm Glow"` resolves `"warm_glow"`).
- **Corrupt JSON protection:** Read-only operations (`list`, `play <builtin>`, TUI catalog) survive malformed or partially corrupt `custom_presets.json` / `playlists.json` by skipping invalid entries (warning on `stderr` in CLI mode and staying silent over the TUI alt-screen) without modifying disk. All mutators (`save_*`, `delete_*`) open with `strict=True` and raise `ConfigLoadError` rather than overwriting or clobbering a damaged user config file.

### `config/custom_presets.json` Schema

```json
{
  "version": 1,
  "presets": {
    "velvet_hearth": {
      "base": "solstice",
      "variant": "ember_lounge",
      "description": "Ultra-dim slow late-night ember hearth",
      "modifiers": {
        "brightness": 0.72,
        "speed": 0.7,
        "hue_shift": -4.0,
        "sat_scale": 1.05,
        "kelvin_offset": -150.0,
        "flip_vertical": false,
        "mirror_horizontal": false
      }
    }
  }
}
```

### `config/playlists.json` Schema

```json
{
  "version": 1,
  "playlists": {
    "late_night_journey": {
      "description": "Warm hearth -> rain glass -> bioluminescence -> ember wind-down",
      "loop": true,
      "cues": [
        {
          "preset": "solstice",
          "variant": "hearth",
          "duration_sec": 120,
          "transition_sec": 8,
          "modifiers": { "brightness": 0.95, "speed": 0.9 }
        }
      ]
    }
  }
}
```

---

## 7. Environment Variables

All 11 runtime `LIFX_*` environment variables supported across `lib/*.py` and `cli/*.py`:

| Variable | Default | Description |
|---|---|---|
| `LIFX_LOOPBACK_ONLY` | `0` (off) | Set `1`/`true`/`yes`/`on` to enforce strict loopback-only UDP safety (`ipaddress.is_loopback`); disables broadcast and LAN fallback hints and raises `LoopbackPolicyError` on any non-loopback target. |
| `LIFX_DISCOVERY_TARGETS` | unset | Comma-separated `host:port` unicast discovery targets (e.g., `127.0.0.1:56701,127.0.0.1:56702`); disables broadcast and fallback hints when set. |
| `LIFX_LAN_PORT` | `56700` | Default LIFX LAN UDP port used when omitted from targets. |
| `LIFX_DEVICES_CONFIG` | `config/devices.yaml` | Path override for the canonical devices YAML file. |
| `LIFX_DISCOVERY_TIMEOUT` | `2.4` | Discovery response wait timeout in seconds. |
| `LIFX_RETRY_INTERVAL` | `4.0` | Offline / reconnecting discovery retry interval in seconds. |
| `LIFX_REFRESH_INTERVAL` | `60.0` | Periodic non-blocking background fixture refresh interval in seconds. |
| `LIFX_RECONNECT_ERRORS` | `40` | Consecutive UDP send `OSError` count before waking immediate reconnect discovery. |
| `LIFX_RUNTIME_DIR` | `.runtime/` | Directory override for `studio.pid`, `studio.state.json`, `studio.log`, `studio.sock`, and `live_owners/`. |
| `LIFX_DAEMON_SOCK` | `.runtime/studio.sock` | Explicit Unix domain IPC socket path override (auto-falls back to `/tmp/lifx-studio-<hash>.sock` if default exceeds 98 bytes). |
| `LIFX_CONFIG_DIR` | `config/` | Directory override for `custom_presets.json` and `playlists.json` (resolution order: explicit arg → `LIFX_CONFIG_DIR` → module path). |

---

## 8. Verification Suite & Workflow Recipes

### Run the Zero-Dependency Loopback Verification Suite

```bash
# Full Sprint 01-05 suite on stock macOS Python 3.9 (zero live LAN traffic)
LIFX_LOOPBACK_ONLY=1 /usr/bin/python3 -m unittest discover -s tests -v

# Strict zero-ResourceWarning verification
LIFX_LOOPBACK_ONLY=1 /usr/bin/python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

### Sculpt a New Warm Night Preset and Test Without Touching Live Lights
```bash
lifx-studio preset save amber_rain \
  --base monsoon_glass \
  --brightness 0.80 \
  --speed 0.75 \
  --hue-shift -12 \
  --kelvin-offset -500 \
  --description "Warmer slower midnight rain bokeh"

lifx-studio play amber_rain --dry-run --dry-seconds 15
```

### Build and Deploy an Overnight Show (Including `afterglow:lowtide` & `night_sky`)
```bash
lifx-studio playlist create midnight_unwind \
  afterglow:afterglow@150:10 \
  night_sky@180:10 \
  afterglow:lowtide@300:12 \
  --description "Sensual afterglow -> starlight -> 5h lowtide overnight sink"

# Append an existing custom preset while negating its saved vertical flip
lifx-studio playlist add-cue midnight_unwind --preset rose_aurora --no-flip-vertical --duration 120 --transition 10

# Preview the exact daemon command first, then deploy live
lifx-studio deploy daemon playlist:midnight_unwind --dry-run
lifx-studio deploy daemon playlist:midnight_unwind

# Hot-tune or skip cues on the live daemon without restarting
lifx-studio ctl status
lifx-studio ctl next-cue
lifx-studio ctl tune --brightness 0.75
```

### Install a Persistent Boot-Time LaunchAgent
```bash
# Inspect generated plist XML before installing
lifx-studio deploy launchagent solstice --variant hearth --dry-run

# Install and start under launchd (boots cleanly in [WAIT] even before Wi-Fi is up)
lifx-studio deploy launchagent solstice --variant hearth

# Verify running PID, live IPC telemetry, and 24-zone hardware readback
lifx-studio status

# Later: stop and remove LaunchAgent completely
lifx-studio deploy stop --uninstall-agent
```

### Audition Standalone Effect CLIs Locally (Zero Dependencies)
```bash
/usr/bin/python3 effects/studio.py --list
/usr/bin/python3 effects/afterglow.py lowtide --dry-run
/usr/bin/python3 effects/night_sky.py --dry-run
/usr/bin/python3 effects/night-sky.py --dry-run
```

---

## 9. Troubleshooting & Operations

| Symptom | Likely Cause | Resolution |
|---|---|---|
| `status` reports `LAN Fixtures (0)` | Mac is off the fixture Wi-Fi subnet, firewall blocks UDP `56700`, `LIFX_LOOPBACK_ONLY=1` is exported, or command ran inside a network-restricted sandbox. | Verify Wi-Fi connection (`en1`), unset `LIFX_LOOPBACK_ONLY` for live LAN use, confirm fixtures are powered (`arp -a \| grep d0:73:d5`), and run outside restricted sandboxes. |
| Daemon logs `[WAIT]` at boot | Fixtures or Wi-Fi are not reachable yet. | Expected resilient behavior: the daemon retries discovery automatically every `LIFX_RETRY_INTERVAL` seconds and transitions to `[LIVE]` as soon as fixtures respond. |
| Lights flicker rapidly between two palettes | Two streamers are writing UDP `56700` simultaneously (e.g., an external script + a `KeepAlive` LaunchAgent). | Run `lifx-studio status` to spot duplicate PIDs or loaded agents, then run `lifx-studio deploy stop` before re-deploying. |
| `ctl` exits with `Daemon IPC error` | No detached studio daemon is currently running, or `LIFX_RUNTIME_DIR` / `LIFX_DAEMON_SOCK` points elsewhere. | Run `lifx-studio status --no-lan` to check daemon state, or start one with `lifx-studio deploy daemon <target>`. |
| Subtle stepping or drift jitter during smooth animations | Onboard LIFX firmware `MOVE` effect is still active on a fixture. | `lifx-studio` automatically clears firmware `MOVE` (`SetMultiZoneEffect type=0`) on live connect; re-run with `--takeover` or `lifx-studio deploy daemon ...`. |
| `Interactive TUI requires a TTY` | `lifx-studio` invoked in a non-interactive pipe/CI shell without a subcommand. | Pass an explicit subcommand (`list`, `status`, `ctl ...`, `play --dry-run`, `deploy ...`) when scripting. |
| `ConfigLoadError` when saving a preset or playlist | `config/custom_presets.json` or `config/playlists.json` has invalid JSON syntax or corrupt entry schema. | `lifx-studio` intentionally refuses to overwrite corrupt files so user data is never lost; inspect and repair the JSON file (or back it up) before saving again. |
| Detached daemon exited immediately | Syntax/config error or active socket collision with another live daemon. | Inspect `.runtime/studio.log` (or `~/Library/Logs/lifx-lighting-studio.log` for LaunchAgents). |
| Restoring prior legacy LaunchAgent (`com.theneonblvck.ragga-dub-streamer`) | Unloaded cleanly during handoff; plist remains intact on disk. | Run `lifx-studio deploy stop` followed by `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.theneonblvck.ragga-dub-streamer.plist`. |
