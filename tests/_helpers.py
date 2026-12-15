"""
Shared zero-dependency test helpers for LIFX Lighting Studio test suites.
"""

import io
import math
import os
import shutil
import socket
import sys
from contextlib import redirect_stderr, redirect_stdout
from typing import Dict, List, Optional, Sequence, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import studio_cli
from lib.lan_color import hsb_to_rgb
from lib.lan_protocol import TransportConfig

PYTHON = "/usr/bin/python3"
LIFX_STUDIO_BIN = os.path.join(ROOT_DIR, "lifx-studio")


def loopback_cfg(targets=None, **kwargs) -> TransportConfig:
    return TransportConfig(
        unicast_targets=list(targets or []),
        loopback_only=True,
        discovery_timeout=kwargs.pop("discovery_timeout", 0.12),
        retry_interval=kwargs.pop("retry_interval", 0.08),
        refresh_interval=kwargs.pop("refresh_interval", 30.0),
        reconnect_error_threshold=kwargs.pop("reconnect_error_threshold", 5),
        **kwargs,
    )


def reserve_loopback_ports(count: int) -> List[int]:
    """Reserve `count` ephemeral 127.0.0.1 UDP ports and release them for delayed-bind tests."""
    ports: List[int] = []
    socks: List[socket.socket] = []
    try:
        for _ in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
            socks.append(s)
    finally:
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
    return ports


def copy_seed_configs(cfg_dir: str) -> None:
    os.makedirs(cfg_dir, exist_ok=True)
    for fn in ("custom_presets.json", "playlists.json"):
        shutil.copy2(os.path.join(ROOT_DIR, "config", fn), os.path.join(cfg_dir, fn))


def lan_colors_to_hsbk(colors) -> List[Tuple[float, float, float, float]]:
    return [((h / 65535.0) * 360.0, s / 65535.0, b / 65535.0, float(k)) for (h, s, b, k) in colors]


def frame_deltas(prev_zones, cur_zones) -> Tuple[float, float]:
    """Return (max_abs_bri_delta, max_rgb_euclidean_delta) between two HSBK frames."""
    max_db = 0.0
    max_drgb = 0.0
    for (h0, s0, b0, _k0), (h1, s1, b1, _k1) in zip(prev_zones, cur_zones):
        db = abs(b1 - b0)
        if db > max_db:
            max_db = db
        r0, g0, bl0 = hsb_to_rgb(h0, s0, b0)
        r1, g1, bl1 = hsb_to_rgb(h1, s1, b1)
        dr = math.sqrt((r1 - r0) ** 2 + (g1 - g0) ** 2 + (bl1 - bl0) ** 2)
        if dr > max_drgb:
            max_drgb = dr
    return max_db, max_drgb


def run_cli_inproc(argv: Sequence[str], env: Optional[Dict[str, str]] = None) -> Tuple[int, str, str]:
    """Execute studio_cli.main() in-process with isolated sys.argv & env overrides."""
    saved_argv = list(sys.argv)
    saved_env: Dict[str, Optional[str]] = {}
    if env:
        for k, v in env.items():
            saved_env[k] = os.environ.get(k)
            os.environ[k] = v
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    rc = 0
    try:
        sys.argv = ["cli/studio_cli.py"] + list(argv)
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            try:
                studio_cli.main()
            except SystemExit as exc:
                code = exc.code
                if code is None:
                    rc = 0
                elif isinstance(code, int):
                    rc = code
                else:
                    err_buf.write(str(code) + "\n")
                    rc = 1
    finally:
        sys.argv = saved_argv
        for k, old in saved_env.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
    return rc, out_buf.getvalue(), err_buf.getvalue()
