"""
Single-source-of-truth stdlib parser for config/devices.yaml (L1).

Parses quote-aware YAML scalars with '#' preservation inside quotes and inline
comment stripping, validates MAC/IP/zone counts, and derives fixture roles,
fallback discovery hints, and canonical virtual fixtures on demand without
import-time filesystem side effects.
"""

import ipaddress
import os
from typing import Dict, List, Optional, Tuple

from lib.runtime_io import CONFIG_DIR

DEFAULT_DEVICES_CONFIG_PATH = os.path.join(CONFIG_DIR, "devices.yaml")
DEFAULT_LIFX_PORT = 56700

DEFAULT_DEVICES: List[dict] = [
    {
        "label": "LightLines #1 (T)",
        "mac": "d0:73:d5:78:07:08",
        "serial": "d073d5780708",
        "ip": "10.0.0.117",
        "zones_count": 24,
        "role": "top",
    },
    {
        "label": "LightLines #2 (B)",
        "mac": "d0:73:d5:77:e6:1e",
        "serial": "d073d577e61e",
        "ip": "10.0.0.179",
        "zones_count": 24,
        "role": "bottom",
    },
]


def _parse_yaml_scalar(raw: str) -> str:
    """Parse a YAML scalar preserving '#' inside quotes and stripping trailing comments."""
    s = raw.strip()
    if not s:
        return ""
    quote = s[0]
    if quote in ('"', "'"):
        out = []
        i = 1
        n = len(s)
        while i < n:
            ch = s[i]
            if quote == '"' and ch == "\\" and i + 1 < n:
                nxt = s[i + 1]
                escapes = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
                out.append(escapes.get(nxt, nxt))
                i += 2
                continue
            if quote == "'" and ch == "'" and i + 1 < n and s[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            if ch == quote:
                return "".join(out)
            out.append(ch)
            i += 1
        return "".join(out)

    for idx, ch in enumerate(s):
        if ch == "#" and (idx == 0 or s[idx - 1].isspace()):
            return s[:idx].strip()
    return s.strip()


def _normalize_serial(raw_mac: str) -> Optional[str]:
    """Normalize MAC/serial (':', '-', uppercase, bare 12-hex) into 12 lowercase hex chars."""
    if not raw_mac:
        return None
    cleaned = raw_mac.strip().lower().replace(":", "").replace("-", "").replace(" ", "")
    if len(cleaned) != 12:
        return None
    if not all(c in "0123456789abcdef" for c in cleaned):
        return None
    return cleaned


def _format_mac(serial: str) -> str:
    return ":".join(serial[i : i + 2] for i in range(0, 12, 2))


def _validate_device_entry(item: dict) -> Optional[dict]:
    """Validate and normalize a single parsed light entry from devices.yaml."""
    raw_mac = item.get("mac") or item.get("serial") or ""
    serial = _normalize_serial(str(raw_mac))
    if serial is None:
        return None

    raw_ip = str(item.get("ip", "")).strip()
    if not raw_ip:
        return None
    try:
        ipaddress.ip_address(raw_ip)
    except ValueError:
        return None

    if "zones" in item or "zones_count" in item:
        raw_zones = str(item.get("zones") if "zones" in item else item.get("zones_count")).strip()
        if not raw_zones:
            return None
        try:
            zones = int(raw_zones)
        except ValueError:
            return None
        if zones <= 0:
            return None
    else:
        zones = 24

    raw_role = str(item.get("position") or item.get("role") or "peer").strip().lower()
    role = raw_role if raw_role else "peer"

    raw_label = str(item.get("label") or "").strip()
    label = raw_label if raw_label else serial

    return {
        "label": label,
        "mac": _format_mac(serial),
        "serial": serial,
        "ip": raw_ip,
        "zones_count": zones,
        "role": role,
    }


def load_device_config(config_path: Optional[str] = None) -> List[dict]:
    """Parse config/devices.yaml via Python stdlib with safe fallback defaults.

    Resolution order for config_path:
      1. Explicit `config_path` argument
      2. `LIFX_DEVICES_CONFIG` environment variable (if non-empty)
      3. `DEFAULT_DEVICES_CONFIG_PATH` (`config/devices.yaml`)

    Valid entries in a partially malformed file are preserved; falls back to
    `DEFAULT_DEVICES` only if the file is missing/unreadable or has zero valid lights.
    """
    path = config_path if config_path is not None else (os.environ.get("LIFX_DEVICES_CONFIG") or DEFAULT_DEVICES_CONFIG_PATH)
    if not path or not os.path.isfile(path):
        return [dict(d) for d in DEFAULT_DEVICES]

    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return [dict(d) for d in DEFAULT_DEVICES]

    raw_items: List[dict] = []
    cur_item: Optional[dict] = None
    in_lights = False

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" \t"))
        if indent == 0:
            if cur_item is not None:
                raw_items.append(cur_item)
                cur_item = None
            if ":" in stripped:
                top_key = stripped.split(":", 1)[0].strip().lower()
                in_lights = top_key == "lights"
            else:
                in_lights = False
            continue

        if not in_lights:
            continue

        if stripped.startswith("- ") or stripped == "-":
            if cur_item is not None:
                raw_items.append(cur_item)
            cur_item = {}
            rest = stripped[1:].strip()
            if rest and not rest.startswith("#") and ":" in rest:
                k, v = rest.split(":", 1)
                cur_item[k.strip().lower()] = _parse_yaml_scalar(v)
        elif cur_item is not None and ":" in stripped:
            k, v = stripped.split(":", 1)
            cur_item[k.strip().lower()] = _parse_yaml_scalar(v)

    if cur_item is not None:
        raw_items.append(cur_item)

    valid_by_serial: Dict[str, dict] = {}
    order: List[str] = []
    for item in raw_items:
        validated = _validate_device_entry(item)
        if validated is not None:
            ser = validated["serial"]
            if ser not in valid_by_serial:
                order.append(ser)
            valid_by_serial[ser] = validated

    if not order:
        return [dict(d) for d in DEFAULT_DEVICES]
    return [valid_by_serial[ser] for ser in order]


def build_fixture_roles(devices: List[dict]) -> Dict[str, str]:
    return {d["serial"]: d["role"] for d in devices}


def build_fallback_hints(devices: List[dict]) -> List[Tuple[str, str, int, str]]:
    return [(d["serial"], d["ip"], d["zones_count"], d["label"]) for d in devices]


def get_virtual_fixtures(
    devices: Optional[List[dict]] = None,
    config_path: Optional[str] = None,
) -> List[dict]:
    """Build canonical virtual fixture descriptors from device config (bottom-first)."""
    devs = devices if devices is not None else load_device_config(config_path=config_path)
    out = [
        {
            "serial": d["serial"],
            "ip": d["ip"],
            "port": DEFAULT_LIFX_PORT,
            "local_ip": "127.0.0.1",
            "interface": "virtual",
            "label": d["label"],
            "zones_count": d["zones_count"],
            "role": d["role"],
        }
        for d in devs
    ]
    return sorted(out, key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]))
