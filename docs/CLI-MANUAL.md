# `lifx-studio` CLI Manual

Complete operational manual for the **LIFX Lighting Studio** interactive TrueColor TUI, 4-track guided wizard, preset/playlist orchestrator, and daemon/LaunchAgent deployment CLI.

---

## Table of Contents

1. [Synopsis & Global Options](#1-synopsis--global-options)
2. [Startup Safety & Conflict Resolution](#2-startup-safety--conflict-resolution)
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
   - [`deploy` (`daemon` | `launchagent` | `stop`)](#deploy-daemon--launchagent--stop)
   - [`wizard`](#wizard)
6. [Configuration & Runtime Files](#6-configuration--runtime-files)
7. [Workflow Recipes](#7-workflow-recipes)
8. [Troubleshooting & Operations](#8-troubleshooting--operations)

---

## 1. Synopsis & Global Options

```text
lifx-studio [GLOBAL OPTIONS]
lifx-studio <subcommand> [SUBCOMMAND OPTIONS]
```

Running `lifx-studio` with no subcommand launches the **Interactive TrueColor TUI** (requires a TTY).

### Global Options (TUI Mode)

| Flag | Default | Description |
|---|---|---|
| `--live` | auto | Force live LAN UDP `56700` streaming on startup (even if another streamer is running). |
| `--preview` | off | Launch in safe virtual preview mode (zero UDP packets; full 24-zone terminal rendering). |
| `--takeover` | off | Stop conflicting local streamers & unload competing LaunchAgents, then stream live. |
| `--preset <name>` | `solstice` | Initial built-in or custom preset to load into the TUI. |
| `--variant <name>` | `hearth` | Initial sub-variant (for presets with variants, e.g., `solstice`). |
| `--playlist <name>` | none | Start orchestrating a saved playlist immediately on TUI launch. |
| `--fps <float>` | `20.0` | Streaming / synthesis frame rate in Hz (clamped `5.0–40.0`). |
| `--device <sel>` | `all` | Fixture filter: `all` or comma-separated serial (`id:...`), label, or IP. |

---

## 2. Startup Safety & Conflict Resolution

LIFX LAN animations rely on exclusive ownership of UDP `56700` zone writes per fixture—two concurrent streamers will visibly flicker against each other. `lifx-studio` handles this automatically:

- **No external streamer detected** → Interactive TUI discovers live LAN fixtures and connects live automatically (falling back to virtual preview if no fixtures respond).
- **External streamer already running** (e.g., `solstice.py`, `studio_cli.py _daemon`, `ragga_dub_daemon.py`, `afterglow.py`) → Interactive TUI opens in **Safe Virtual Preview Mode** and displays an amber warning banner with the active PID(s). Press **`d` → `1`** inside the TUI (or pass `--takeover`) when you want to cleanly stop the prior streamer and take over the wall.
- **Firmware `MOVE` clearing** → On live connect, `lifx-studio` sends `SetLightPower (on)` and `SetMultiZoneEffect (type=0 OFF)` so onboard bulb effects never fight host-driven smooth transitions.
- **Graceful shutdown** → On quit (`q`, `Ctrl+C`, `SIGTERM`), the engine transmits a final smooth resting frame (`1200 ms` fade) rather than snapping off.

---

## 3. Interactive TrueColor TUI

Launch with `lifx-studio` (or `lifx-studio --preview` / `lifx-studio --takeover`). Requires a 24-bit TrueColor terminal (macOS Terminal, iTerm2, Ghostty, WezTerm, Kitty, VS Code/Cursor/Traycer integrated terminal).

### Live Layout

```text
LIFX LIGHTING STUDIO  ● LIVE 20Hz  │  solstice [hearth]
Fixtures: LightLines #2 (B) (bottom @ 10.0.0.179), Neon Indoor2 (top @ 10.0.0.117)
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
   ★ velvet_hearth     custom/solstice │
────────────────────────────────────────────────────────────────────────────────
↑↓ Nav  ⏎ Crossfade  1-7 Jump  Tab View  b/B s/S h/H c/C k/K Tune  v Var ...
```

### Hotkey Reference

| Key | Action |
|---|---|
| `↑` / `↓` | Move cursor through active catalog tab (Presets or Orchestrations). |
| `Enter` (`⏎`) | Cross-dissolve into highlighted preset (using current Crossfade duration) or start highlighted playlist. |
| `1` – `7` | Instant cross-dissolve jump to built-in presets 1–7 (`solstice` through `zen_tide`). |
| `Tab` | Toggle left panel between **Presets** (built-in + custom `★`) and **Orchestrations** (playlists `♫`). |
| `b` / `B` | Decrease / increase **Brightness** (`-0.05` / `+0.05`). |
| `s` / `S` | Decrease / increase **Speed** (`-0.10` / `+0.10`). |
| `h` / `H` | Rotate **Hue Shift** (`-10°` / `+10°`). |
| `c` / `C` | Decrease / increase **Saturation Scale** (`-0.08` / `+0.08`). |
| `k` / `K` | Shift **Kelvin Offset** (`-150K` / `+150K`). |
| `[` / `]` | Decrease / increase **Crossfade** duration (`-0.5 s` / `+0.5 s`, range `0.5–15.0 s`). |
| `v` | Cycle sub-variant of the active preset (e.g., `hearth` → `golden_hour` → `ember_lounge` → `desert_dusk`). |
| `f` | Toggle **Vertical Flip** (swaps Top ↔ Bottom roles and rebuilds renderers immediately). |
| `m` | Toggle **Horizontal Mirror** (reverses zone indices `0..23` ↔ `23..0`). |
| `0` | Reset all live modifiers back to clean defaults. |
| `Space` | Pause / resume animation clocks and cue countdown. |
| `n` / `N` | Skip to **Next** / **Previous** cue while orchestrating a playlist. |
| `r` | Re-run multi-interface LAN fixture discovery. |
| `w` | Open **Save Custom Preset** prompt (saves current tuned look to `config/custom_presets.json`). |
| `W` | Launch the full **4-Track Guided Wizard** (keeps background stream running; auto-crossfades result on return). |
| `e` | Open **Add Cue to Playlist** builder (captures current live preset + variant + modifiers as a cue). |
| `x` | Delete highlighted custom preset (`★`) or playlist (`♫`) with confirmation. |
| `d` | Open **Deployment Center** (`1` Live Takeover, `2` Detach Daemon, `3` Install LaunchAgent, `4` Stop All External, `5` Safe Preview). |
| `:` | Open inline **Command Palette**. |
| `?` | Toggle quick action reminder. |
| `q` / `Ctrl+C` | Quit TUI cleanly (restores terminal screen and sends resting settle frame if live). |

### Live Modifiers & Ranges

All modifiers apply non-destructively in real time on every frame without restarting the stream:

| Modifier | JSON Field | Range | Default | Effect |
|---|---|---|---|---|
| Brightness | `brightness` | `0.15 – 2.00` | `1.0` | Multiplies rendered zone luminance (clamped to hardware `0.03–0.96`). |
| Speed | `speed` | `0.20 – 3.00` | `1.0` | Scales simulation clock delta `dt` smoothly. |
| Hue Shift | `hue_shift` | `-180° .. +180°` | `0.0` | Rotates hue circularly across all 24 zones. |
| Saturation | `sat_scale` | `0.00 – 1.50` | `1.0` | Scales saturation (`0.0` = monochrome white/Kelvin; `>1.0` = richer chroma). |
| Kelvin Offset | `kelvin_offset` | `-1500K .. +2000K` | `0.0` | Shifts white-point temperature (clamped to `1500K–9000K`). |
| Vertical Flip | `flip_vertical` | `true` / `false` | `false` | Swaps `top` and `bottom` fixture choreography roles. |
| Horizontal Mirror | `mirror_horizontal` | `true` / `false` | `false` | Mirrors spatial output horizontally (`zone 0 ↔ zone 23`). |

### Inline Modal Wizards

- **`w` (Save Custom Preset)**: Prompts for a unique name and description, saving the current base engine, active variant, and all 7 live modifiers into `config/custom_presets.json`.
- **`e` (Add Cue to Playlist)**: Prompts for a playlist name (existing or new), hold duration, and crossfade duration, then appends the current tuned look as a cue in `config/playlists.json`.
- **`d` (Deployment Center)**:
  - `1` — **Takeover Live LAN**: Stops conflicting streamers/LaunchAgents and streams live inside the TUI.
  - `2` — **Detach Background Daemon**: Releases TUI live ownership and spawns a detached background daemon running the current preset/playlist.
  - `3` — **Install Persistent LaunchAgent**: Writes and bootstraps `~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist`.
  - `4` — **Stop All External**: Terminates running streamers and unloads studio/legacy LaunchAgents.
  - `5` — **Safe Preview Mode**: Closes UDP socket and continues rendering locally in virtual preview.

### Command Palette (`:`)

Press `:` inside the TUI and enter any command:

| Command | Example | Action |
|---|---|---|
| `play <preset>` / `load <preset>` | `:play stained_prism` | Crossfade into a built-in or custom preset. |
| `playlist <name>` / `orch <name>` | `:playlist late_night_journey` | Start orchestrating a saved playlist. |
| `variant <name>` | `:variant golden_hour` | Crossfade into another variant of the active preset. |
| `bri <float>` | `:bri 0.75` | Set exact brightness scale. |
| `speed <float>` / `spd <float>` | `:speed 0.8` | Set exact tempo scale. |
| `hue <deg>` | `:hue -25` | Set exact hue rotation in degrees. |
| `sat <float>` | `:sat 0.85` | Set exact saturation multiplier. |
| `kelvin <delta>` / `temp <delta>` | `:kelvin -400` | Set exact Kelvin offset. |
| `fade <sec>` | `:fade 8` | Set cross-dissolve duration in seconds (`0.5–15.0`). |
| `save <name>` | `:save warm_rain` | Quick-save current look as a custom preset. |
| `wizard [track]` | `:wizard show` | Launch the guided wizard (optional track: `mood`, `fx`, `show`, `deploy`). |
| `discover` | `:discover` | Re-scan LAN for multizone fixtures. |
| `reset` | `:reset` | Reset all live modifiers to defaults. |

---

## 4. Guided 4-Track Wizard (`lifx-studio wizard`)

Launch from any terminal (`lifx-studio wizard [mood|fx|show|deploy] [--no-lan]`) or from inside the TUI (`W` or `:wizard`).

- Press **`Enter`** at any prompt to accept the highlighted default.
- Type **`b`** or **`back`** to step backward without losing earlier choices.
- Type **`q`** or press **`Ctrl+C`** to exit cleanly with zero partial writes.

### Track 1: `mood` — Mood-to-FX Designer
1. Choose one of 8 atmospheric vibes (Cozy Hearth, Deep Late-Night Smolder, Ethereal Boreal Sky, Neo-Noir Rainy Window, Abyssal Bioluminescence, Cathedral Solar Prism, Minimalist Architectural Zen, Hypnotic Kinetic Weave).
2. Choose room luminance (`0.55x`, `0.80x`, `1.00x`, `1.30x`).
3. Choose motion pace (`0.60x`, `0.85x`, `1.00x`, `1.45x`).
4. Apply an optional tonal/spatial twist (Pure, Warmer/Candlelit, Airy/Crisp, Soft Pastel, Invert Vertical Strata).
5. Inspect a multi-timestamp **24-bit TrueColor dual-tube preview** (`t=3.0s`, `t=14.0s`), then save, deploy as daemon/LaunchAgent, return to the studio session, or jump directly into Track 2 (`fx`) to sculpt individual sliders.

### Track 2: `fx` — Custom FX Preset Builder
1. Browse all 7 built-in engines—each displayed beside a live TrueColor mini-swatch—and select a variant if applicable.
2. Enter exact values for all 7 modifiers (`brightness`, `speed`, `hue_shift`, `sat_scale`, `kelvin_offset`, `flip_vertical`, `mirror_horizontal`).
3. Review the rendered dual-tube TrueColor preview (with option to loop back and re-tune).
4. Name and save to `config/custom_presets.json`, with optional immediate daemon or LaunchAgent deployment.

### Track 3: `show` — Show / Playlist Orchestrator Builder
1. Name the playlist, add a description, choose Loop vs. Play Once, and pick a starter template (*Blank*, *Evening Wind-Down*, *Modern Gallery*, or *Cosmic & Deep Ocean*).
2. Interactively add cues (from any built-in or custom preset, with per-cue hold time, crossfade duration, and brightness) or remove the last cue while viewing the live TrueColor cue timeline and total cycle length.
3. Save to `config/playlists.json` and optionally deploy live.

### Track 4: `deploy` — Live Deployment & LaunchAgent Setup
1. Scans live LAN fixtures (skippable via `--no-lan`), active local streamers, and loaded macOS LaunchAgents (with option to stop everything cleanly).
2. Pick a single preset (built-in/custom) or orchestrated playlist.
3. Choose runtime mode: **Dry-Run Preview** (prints daemon command + full XML plist), **Detached Background Daemon**, or **Persistent macOS LaunchAgent**.
4. Review summary and confirm before mutating live processes or `~/Library/LaunchAgents`.

---

## 5. Subcommand Reference

### `list`
List all built-in presets, custom saved presets, and orchestration playlists.

```bash
lifx-studio list
```

### `status`
Inspect live LAN fixtures (including a 24-bit TrueColor bar read back directly from hardware via `GetExtendedColorZones`), active local streamers, detached daemon state, and macOS LaunchAgents.

```bash
lifx-studio status [--no-lan]
```
- `--no-lan`: Skip LAN UDP discovery and report process/daemon/LaunchAgent state only.

### `play`
Stream a built-in or custom preset in the foreground (or validate via `--dry-run`). When playing a saved custom preset, its saved modifiers are loaded automatically and only flags you explicitly pass override them.

```bash
lifx-studio play <preset> [MODIFIER FLAGS] [--fps 20] [--device all] [--takeover] [--dry-run] [--dry-seconds 12]
```

**Modifier flags** (shared across `play`, `preset save`, `playlist add-cue`, `deploy daemon`, `deploy launchagent`):
- `--variant <name>`: Sub-variant (`hearth`, `golden_hour`, `ember_lounge`, `desert_dusk` for `solstice`).
- `--brightness <float>`: `0.15–2.0`
- `--speed <float>`: `0.20–3.0`
- `--hue-shift <deg>`: `-180..+180`
- `--sat-scale <float>`: `0.0–1.5`
- `--kelvin-offset <K>`: `-1500..+2000`
- `--flip-vertical`: Swap Top and Bottom fixture roles.
- `--mirror-horizontal`: Reverse horizontal zone order.

### `orchestrate`
Run a multi-cue playlist from `config/playlists.json` in the foreground with seamless C² cross-dissolves between cues.

```bash
lifx-studio orchestrate <playlist> [--once] [--fps 20] [--device all] [--takeover] [--dry-run] [--dry-seconds 20]
```
- `--once`: Run through the cue list once instead of looping.

### `preset` (`save` | `show` | `delete`)
Scriptable CRUD for custom modified presets stored in `config/custom_presets.json`.

```bash
# Save a new custom preset derived from any built-in engine
lifx-studio preset save <name> --base <builtin> [--description "..."] [MODIFIER FLAGS]

# Print resolved JSON metadata & modifiers for any built-in or custom preset
lifx-studio preset show <name>

# Remove a custom preset (built-ins are protected)
lifx-studio preset delete <name>
```

### `playlist` (`create` | `add-cue` | `show` | `delete`)
Scriptable CRUD for orchestration cue lists stored in `config/playlists.json`.

```bash
# Create a playlist from compact cue specs: preset[:variant][@hold_sec[:fade_sec]]
lifx-studio playlist create <name> <cue_spec> [<cue_spec> ...] [--description "..."] [--once]

# Append a cue with full per-cue modifiers to an existing playlist
lifx-studio playlist add-cue <name> --preset <preset> [--duration 60] [--transition 6] [MODIFIER FLAGS]

# Print playlist JSON
lifx-studio playlist show <name>

# Delete a playlist
lifx-studio playlist delete <name>
```

**Cue Spec Grammar (`playlist create`)**:
- `aurora_curtain` → hold `60 s`, crossfade `6 s`
- `solstice:golden_hour@120` → variant `golden_hour`, hold `120 s`, crossfade `6 s`
- `monsoon_glass@90:10` → hold `90 s`, crossfade `10 s`

### `deploy` (`daemon` | `launchagent` | `stop`)
Deploy presets or playlists persistently, or stop all active streamers cleanly.

```bash
# Deploy detached background daemon (target: <preset> or playlist:<name>)
lifx-studio deploy daemon <target> [MODIFIER FLAGS] [--fps 20] [--device all] [--once] [--dry-run]

# Install & bootstrap persistent macOS LaunchAgent (KeepAlive + RunAtLoad)
lifx-studio deploy launchagent <target> [MODIFIER FLAGS] [--fps 20] [--device all] [--once] [--dry-run]

# Stop studio daemon, unload studio & legacy LaunchAgents, stop conflicting scripts
lifx-studio deploy stop [--uninstall-agent]
```
- `--dry-run`: Prints the exact detached command line or LaunchAgent XML plist without touching running processes or `~/Library/LaunchAgents`.
- `--uninstall-agent` (on `stop`): Also deletes `~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist`.

### `wizard`
Launch the guided 4-track interactive wizard.

```bash
lifx-studio wizard [mood|fx|show|deploy] [--no-lan]
```

---

## 6. Configuration & Runtime Files

| Path | Purpose |
|---|---|
| `config/devices.yaml` | Canonical fixture labels, MACs, fallback IPs, zone counts, and legacy BoomAudio settings. |
| `config/custom_presets.json` | Persisted custom modified presets (`version: 1`, atomic writes). |
| `config/playlists.json` | Persisted multi-cue orchestration shows (`version: 1`, atomic writes). |
| `.runtime/studio.pid` | PID of the currently deployed detached background daemon. |
| `.runtime/studio.state.json` | Metadata snapshot of the last deployed daemon (`pid`, `mode`, `target`, `modifiers`, `started_at`, `log_file`). |
| `.runtime/studio.log` | Combined stdout/stderr log for detached background daemons. |
| `~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist` | Persistent macOS LaunchAgent descriptor (`KeepAlive: true`, `RunAtLoad: true`). |
| `~/Library/Logs/lifx-lighting-studio.log` | Stdout/stderr log when running under `launchd`. |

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

## 7. Workflow Recipes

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

### Build and Deploy an Evening Orchestration Show
```bash
lifx-studio playlist create evening_arc \
  solstice:golden_hour@180:10 \
  solstice:hearth@240:10 \
  monsoon_glass@180:10 \
  velvet_hearth@300:12 \
  --description "Sunset through late-night wind-down"

# Preview the exact daemon command first
lifx-studio deploy daemon playlist:evening_arc --dry-run

# Deploy live in background (cleanly stops any prior streamer)
lifx-studio deploy daemon playlist:evening_arc
```

### Install a Persistent Boot-Time LaunchAgent
```bash
# Inspect generated plist XML before installing
lifx-studio deploy launchagent solstice --variant hearth --dry-run

# Install and start under launchd
lifx-studio deploy launchagent solstice --variant hearth

# Verify running PID and live zone readback
lifx-studio status

# Later: stop and remove LaunchAgent completely
lifx-studio deploy stop --uninstall-agent
```

### Audition Every Preset Live on a 25-Second Cycle
```bash
lifx-studio orchestrate showcase_loop --takeover
```

---

## 8. Troubleshooting & Operations

| Symptom | Likely Cause | Resolution |
|---|---|---|
| `status` reports `LAN Fixtures (0)` | Mac is off the fixture Wi-Fi subnet, firewall blocks UDP `56700`, or command ran inside a network-restricted sandbox. | Verify Wi-Fi connection (`en1`), confirm fixtures are powered and on LAN (`arp -a \| grep d0:73:d5`), and run outside restricted sandboxes. |
| Lights flicker rapidly between two palettes | Two streamers are writing UDP `56700` simultaneously (e.g., an old script + a `KeepAlive` LaunchAgent). | Run `lifx-studio status` to spot duplicate PIDs or loaded agents, then run `lifx-studio deploy stop` before re-deploying. |
| Subtle stepping or drift jitter during smooth animations | Onboard LIFX firmware `MOVE` effect is still active on a fixture. | `lifx-studio` automatically clears firmware `MOVE` (`SetMultiZoneEffect type=0`) on live connect; re-run with `--takeover` or `lifx-studio deploy daemon ...`. |
| `Interactive TUI requires a TTY` | `lifx-studio` invoked in a non-interactive pipe/CI shell without a subcommand. | Pass an explicit subcommand (`list`, `status`, `play --dry-run`, `deploy ...`) when scripting. |
| Detached daemon exited immediately | Syntax/config error or missing permission. | Inspect `.runtime/studio.log` (or `~/Library/Logs/lifx-lighting-studio.log` for LaunchAgents). |
| Restoring prior legacy LaunchAgent (`com.theneonblvck.ragga-dub-streamer`) | Unloaded cleanly during handoff; plist remains intact on disk. | Run `lifx-studio deploy stop` followed by `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.theneonblvck.ragga-dub-streamer.plist`. |
