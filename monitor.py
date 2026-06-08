#!/usr/bin/env python3
"""
Infra Monitor — tracks Ollama, OpenClaw, Hermes Agent, and macOS memory.

Usage:
  python3 monitor.py tick     # Run one monitoring tick (cron)
  python3 monitor.py hourly   # Generate hourly summary
  python3 monitor.py status   # Show monitor health
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from dataclasses import dataclass, field

# ── Configuration ──────────────────────────────────────────────

HOME = Path(os.environ.get("HOME", "~")).expanduser()
BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / ".cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# Log files
OLLAMA_LOG = HOME / ".ollama" / "logs" / "server.log"
OPENCLAW_LOG = HOME / ".openclaw" / "logs" / "gateway.log"
HERMES_ERRORS_LOG = HOME / ".hermes" / "logs" / "errors.log"
HERMES_GATEWAY_LOG = HOME / ".hermes" / "logs" / "gateway.log"

# State files
OFFSET_FILE = CACHE_DIR / "offsets.json"
METRICS_FILE = CACHE_DIR / "metrics.jsonl"

# ── Data classes ───────────────────────────────────────────────

@dataclass
class TickResult:
    ts: str = ""
    lines_since_last: int = 0

    # Ollama
    ollama_requests: int = 0
    ollama_durations: list = field(default_factory=list)
    ollama_model_loads: int = 0
    ollama_model_unloads: int = 0
    ollama_loaded_runners: int | None = None
    ollama_kv_cache_events: int = 0
    ollama_gpu_layers: str | None = None

    # OpenClaw
    openclaw_errors: int = 0
    openclaw_reconnects: int = 0
    openclaw_config_reloads: int = 0
    openclaw_shutdowns: int = 0

    # Hermes
    hermes_errors: int = 0
    hermes_warnings: int = 0
    hermes_tool_errors: int = 0
    hermes_agent_runs: int = 0
    hermes_api_calls: int = 0
    hermes_restarts: int = 0
    hermes_response_times: list = field(default_factory=list)

    # System
    sys_total_mem_gb: float = 0.0
    sys_used_mem_gb: float = 0.0
    sys_free_mem_gb: float = 0.0
    sys_compressor_mb: float = 0.0
    sys_mem_pressure: str = ""
    ollama_server_rss_mb: float = 0.0
    ollama_runner_rss_mb: float = 0.0
    openclaw_rss_mb: float = 0.0
    hermes_rss_mb: float = 0.0
    model_disk_used_gb: float = 0.0
    model_disk_avail_gb: float = 0.0

    # API probes
    api_loaded_models: list = field(default_factory=list)
    api_running_processes: list = field(default_factory=list)

    # Alerts
    alerts: list = field(default_factory=list)

# ── Helpers ────────────────────────────────────────────────────

def parse_duration(s: str) -> float:
    """Parse Ollama GIN duration strings to seconds."""
    s = s.strip()
    m = re.match(r"(\d+)m([\d.]+)s", s)
    if m:
        return int(m.group(1)) * 60 + float(m.group(2))
    m = re.match(r"([\d.]+)µs", s)
    if m:
        return float(m.group(1)) / 1_000_000
    m = re.match(r"([\d.]+)ms", s)
    if m:
        return float(m.group(1)) / 1_000
    m = re.match(r"([\d.]+)s", s)
    if m:
        return float(m.group(1))
    return 0.0

GIN_RE = re.compile(
    r'\[GIN\] (\d{4}/\d{2}/\d{2} - \d{2}:\d{2}:\d{2}) '
    r'\| (\d{3}) \| (.+?) \| (\S+) \| (\w+)\s+"(/[^"]*)"'
)

def get_process_rss(name_pattern: str) -> float:
    """RSS in MB for processes matching name_pattern (via pgrep + ps)."""
    try:
        pids = subprocess.check_output(
            ["pgrep", "-f", name_pattern], timeout=5, text=True
        ).strip()
        if not pids:
            return 0.0
        rss_out = subprocess.check_output(
            ["ps", "-o", "rss=", "-p", pids], timeout=5, text=True
        )
        total_kb = sum(
            int(r.strip()) for r in rss_out.strip().splitlines()
            if r.strip().isdigit()
        )
        return total_kb / 1024
    except Exception:
        return 0.0

def get_memory_info() -> dict:
    """macOS unified memory via vm_stat + sysctl."""
    info = {"total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0,
            "compressor_mb": 0.0, "pressure": ""}

    try:
        total = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"], timeout=5, text=True
        ).strip()
        info["total_gb"] = int(total) / (1024 ** 3)
    except Exception:
        pass

    try:
        out = subprocess.check_output(["vm_stat"], timeout=5, text=True)
        pages = {}

        for line in out.splitlines():
            m = re.match(r'Pages (\w+):\s+([\d.]+)\.?\s*$', line)
            if m:
                pages[m.group(1).lower()] = float(m.group(2))

            if not m:
                m = re.match(r'Pages (.+):\s+([\d.]+)\.?\s*$', line)
                if m:
                    pages[m.group(1).lower()] = float(m.group(2))

            m = re.search(r'"([^"]+)"\s+([\d.]+)', line)
            if m:
                pages[m.group(1).lower().replace(" ", "_")] = float(m.group(2))

        psize = 16384  # 16 KB pages on ARM64 macOS

        free_p = pages.get("free", 0)
        active_p = pages.get("active", 0)
        inactive_p = pages.get("inactive", 0)
        wired = pages.get("wired down", 0)
        purgeable = pages.get("purgeable", 0)
        compressor_stored = pages.get("stored in compressor", 0)
        compressor_occupied = pages.get("occupied by compressor", 0)

        used = (active_p + wired + purgeable + compressor_stored) * psize / (1024**3)
        free = (free_p + inactive_p) * psize / (1024**3)

        info["used_gb"] = round(used, 1)
        info["free_gb"] = round(free, 1)
        info["compressor_mb"] = round(compressor_occupied * psize / (1024**2), 0)

        total_used_p = active_p + wired + purgeable + compressor_stored
        total_free_p = free_p + inactive_p
        ratio = total_free_p / max(total_used_p + total_free_p, 1)

        if ratio > 0.10:
            info["pressure"] = "normal"
        elif ratio > 0.05:
            info["pressure"] = "normal but constrained"
        elif ratio > 0.02:
            info["pressure"] = "moderate"
        elif ratio > 0.01:
            info["pressure"] = "serious"
        else:
            info["pressure"] = "critical"
    except Exception:
        info["pressure"] = "unknown"

    return info

def get_disk_info(path: Path) -> tuple[float, float]:
    """Return (used_gb, avail_gb) for filesystem containing path."""
    try:
        out = subprocess.check_output(["df", "-g", str(path)], timeout=5, text=True)
        lines = out.strip().splitlines()
        if len(lines) >= 2:
            parts = lines[1].split()
            return float(parts[2]), float(parts[3])
    except Exception:
        pass
    return 0.0, 0.0

def probe_ollama_api() -> dict:
    """Query Ollama REST API for current loaded models/processes."""
    result = {"loaded_models": [], "running_processes": []}

    for endpoint, key in [
        ("/api/tags", "loaded_models"),
        ("/api/ps", "running_processes"),
    ]:
        try:
            out = subprocess.check_output(
                ["curl", "-s", "--max-time", "3",
                 f"http://localhost:11434{endpoint}"],
                timeout=5, text=True
            )
            data = json.loads(out)
            if endpoint == "/api/tags":
                for m in data.get("models", []):
                    result[key].append({
                        "name": m.get("name"),
                        "size_mb": m.get("size", 0) / (1024**2),
                    })
            else:
                items = data if isinstance(data, list) else [data]
                for p in items:
                    result[key].append({
                        "name": p.get("name"),
                        "size_mb": p.get("size", 0) / (1024**2),
                    })
        except Exception:
            pass

    return result

# ── Log tailer ───────────────────────────────────────────────────

class OffsetManager:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text())
            except Exception:
                pass
        return {}

    def save(self, data: dict):
        self.path.write_text(json.dumps(data, indent=2))

def tail_file(path: Path, offset: int, max_bytes: int = 500_000) -> tuple[list[str], int]:
    """Read new lines from file since offset."""
    if not path.exists():
        return [], 0
    with open(path, "r", errors="replace") as f:
        f.seek(offset)
        data = f.read(max_bytes)
        new_offset = f.tell()
    return data.splitlines() if data else [], new_offset

# ── Parsers ────────────────────────────────────────────────────

def parse_ollama_lines(lines: list[str]) -> dict:
    m = {
        "requests": [], "loads": 0, "unloads": 0,
        "kv_events": 0, "runners": None, "layers": None,
    }
    for line in lines:
        g = GIN_RE.match(line)
        if g:
            ts, status, dur, ip, method, path = g.groups()
            if method == "POST" and path in (
                "/api/chat", "/v1/chat/completions", "/api/generate"
            ):
                m["requests"].append({
                    "ts": ts, "status": int(status),
                    "duration_sec": parse_duration(dur),
                })

        if 'msg="loading model"' in line:
            m["loads"] += 1
            g2 = re.search(r'"model layers"=(\d+)', line)
            if g2:
                m["layers"] = g2.group(1)

        if 'msg="loaded runners"' in line:
            g2 = re.search(r'count=(\d+)', line)
            if g2:
                val = int(g2.group(1))
                m["runners"] = val
                if val == 0:
                    m["unloads"] += 1

        if 'msg="kv cache"' in line:
            m["kv_events"] += 1

    return m

def parse_openclaw_lines(lines: list[str]) -> dict:
    m = {"errors": 0, "reconnects": 0, "config_reloads": 0, "shutdowns": 0}
    for line in lines:
        ll = line.lower()
        if any(kw in ll for kw in ["error:", " error ", "err ", "exception"]):
            m["errors"] += 1
        if any(kw in ll for kw in [
            "websocket closed", "auto-reconnect", "auto-restart", "reconnecting"
        ]):
            m["reconnects"] += 1
        if "loading configuration" in ll:
            m["config_reloads"] += 1
        if any(kw in ll for kw in ["shutdown", "graceful"]):
            m["shutdowns"] += 1
    return m

def parse_hermes_errors(lines: list[str]) -> dict:
    m = {"errors": 0, "warnings": 0, "tool_errors": 0}
    for line in lines:
        if " ERROR " in line:
            m["errors"] += 1
            if "tool_executor" in line:
                m["tool_errors"] += 1
        elif " WARNING " in line:
            m["warnings"] += 1
            if "tool_executor" in line:
                m["tool_errors"] += 1
    return m

def parse_hermes_gateway(lines: list[str]) -> dict:
    m = {"runs": 0, "api_calls": 0, "response_times": [], "restarts": 0}
    for line in lines:
        g = re.search(r'response ready:.*?time=([\d.]+)s\s+api_calls=(\d+)', line)
        if g:
            m["runs"] += 1
            m["api_calls"] += int(g.group(2))
            m["response_times"].append(float(g.group(1)))
        if "Starting Hermes Gateway" in line:
            m["restarts"] += 1
    return m

# ── Main tick ─────────────────────────────────────────────────

def run_tick() -> TickResult:
    r = TickResult()
    r.ts = datetime.now(timezone.utc).isoformat()

    om = OffsetManager(OFFSET_FILE)
    off = om.load()

    # Tail all log files
    o_lines, o_off = tail_file(OLLAMA_LOG, off.get("ollama", 0))
    c_lines, c_off = tail_file(OPENCLAW_LOG, off.get("openclaw", 0))
    e_lines, e_off = tail_file(HERMES_ERRORS_LOG, off.get("hermes_errors", 0))
    g_lines, g_off = tail_file(HERMES_GATEWAY_LOG, off.get("hermes_gateway", 0))

    # Save offsets immediately (before parsing — prevents re-read on crash)
    om.save({
        "ollama": o_off, "openclaw": c_off,
        "hermes_errors": e_off, "hermes_gateway": g_off,
    })

    r.lines_since_last = len(o_lines) + len(c_lines) + len(e_lines) + len(g_lines)

    # ── Parse Ollama ──
    o = parse_ollama_lines(o_lines)
    r.ollama_requests = len(o["requests"])
    r.ollama_durations = [
        x["duration_sec"] for x in o["requests"] if x["duration_sec"] > 0.001
    ]
    r.ollama_model_loads = o["loads"]
    r.ollama_model_unloads = o["unloads"]
    r.ollama_loaded_runners = o["runners"]
    r.ollama_kv_cache_events = o["kv_events"]
    r.ollama_gpu_layers = o["layers"]

    # ── Parse OpenClaw ──
    oc = parse_openclaw_lines(c_lines)
    r.openclaw_errors = oc["errors"]
    r.openclaw_reconnects = oc["reconnects"]
    r.openclaw_config_reloads = oc["config_reloads"]
    r.openclaw_shutdowns = oc["shutdowns"]

    # ── Parse Hermes ──
    he = parse_hermes_errors(e_lines)
    r.hermes_errors = he["errors"]
    r.hermes_warnings = he["warnings"]
    r.hermes_tool_errors = he["tool_errors"]

    hg = parse_hermes_gateway(g_lines)
    r.hermes_agent_runs = hg["runs"]
    r.hermes_api_calls = hg["api_calls"]
    r.hermes_restarts = hg["restarts"]
    r.hermes_response_times = hg["response_times"]

    # ── System metrics ──
    mem = get_memory_info()
    r.sys_total_mem_gb = mem["total_gb"]
    r.sys_used_mem_gb = mem["used_gb"]
    r.sys_free_mem_gb = mem["free_gb"]
    r.sys_compressor_mb = mem["compressor_mb"]
    r.sys_mem_pressure = mem["pressure"]

    r.ollama_server_rss_mb = get_process_rss("ollama serve")
    r.ollama_runner_rss_mb = get_process_rss("ollama runner")
    r.openclaw_rss_mb = get_process_rss("openclaw")
    r.hermes_rss_mb = get_process_rss("hermes_cli")

    r.model_disk_used_gb, r.model_disk_avail_gb = get_disk_info(HOME / ".ollama" / "models")

    # ── Ollama API ──
    api = probe_ollama_api()
    r.api_loaded_models = api["loaded_models"]
    r.api_running_processes = api["running_processes"]

    # ── Alerts ──
    if r.ollama_model_loads >= 2:
        r.alerts.append(
            f"⚠️ Ollama model reloads this tick: {r.ollama_model_loads}"
        )

    if r.openclaw_errors > 0:
        r.alerts.append(f"🔴 OpenClaw errors: {r.openclaw_errors}")

    if r.hermes_errors > 0:
        r.alerts.append(f"🔴 Hermes errors: {r.hermes_errors}")

    if r.hermes_tool_errors > 3:
        r.alerts.append(f"🟡 Hermes tool errors: {r.hermes_tool_errors}")

    if r.ollama_model_loads > 0 and r.sys_used_mem_gb > 50:
        r.alerts.append(
            f"⚠️ Reloads + high memory ({r.sys_used_mem_gb:.0f}GB) — "
            f"likely eviction"
        )

    if r.sys_mem_pressure in ("critical", "serious"):
        r.alerts.append(f"🔴 Memory pressure: {r.sys_mem_pressure}")

    if r.model_disk_avail_gb < 5:
        r.alerts.append(
            f"🔴 Low model disk: {r.model_disk_avail_gb:.0f}GB"
        )

    for rt in r.hermes_response_times:
        if rt > 600:
            r.alerts.append(f"🟡 Agent run took {rt:.0f}s (>10min)")

    if r.hermes_restarts > 0:
        r.alerts.append(f"🟡 Hermes gateway restarted: {r.hermes_restarts}x")

    if r.openclaw_shutdowns > 0:
        r.alerts.append(f"🟡 OpenClaw shutdowns: {r.openclaw_shutdowns}")

    # ── Persist ──
    entry = {
        "ts": r.ts,
        "ollama": {
            "requests": r.ollama_requests,
            "loads": r.ollama_model_loads,
            "unloads": r.ollama_model_unloads,
            "runners": r.ollama_loaded_runners,
            "kv_events": r.ollama_kv_cache_events,
        },
        "openclaw": {
            "errors": r.openclaw_errors,
            "reconnects": r.openclaw_reconnects,
            "config_reloads": r.openclaw_config_reloads,
            "shutdowns": r.openclaw_shutdowns,
        },
        "hermes": {
            "errors": r.hermes_errors,
            "warnings": r.hermes_warnings,
            "tool_errors": r.hermes_tool_errors,
            "runs": r.hermes_agent_runs,
            "api_calls": r.hermes_api_calls,
            "restarts": r.hermes_restarts,
        },
        "system": {
            "total_gb": r.sys_total_mem_gb,
            "used_gb": r.sys_used_mem_gb,
            "free_gb": r.sys_free_mem_gb,
            "compressor_mb": r.sys_compressor_mb,
            "pressure": r.sys_mem_pressure,
            "ollama_server_mb": r.ollama_server_rss_mb,
            "ollama_runner_mb": r.ollama_runner_rss_mb,
            "openclaw_mb": r.openclaw_rss_mb,
            "hermes_mb": r.hermes_rss_mb,
            "disk_used_gb": r.model_disk_used_gb,
            "disk_avail_gb": r.model_disk_avail_gb,
        },
    }

    with open(METRICS_FILE, "a") as f:
        f.write(json.dumps(entry) + "\n")

    return r

# ── Formatters ───────────────────────────────────────────────

def format_report(r: TickResult) -> str:
    lines = [f"📊 Infra Monitor — {r.ts[:19]}Z"]

    # Ollama
    lines.append("\n━━━ Ollama ━━━")
    lines.append(f"  Requests: **{r.ollama_requests}**")
    if r.ollama_durations:
        d = sorted(r.ollama_durations)
        n = len(d)
        p50 = d[n // 2]
        lines.append(
            f"  Latency: p50={p50:.1f}s  "
            f"min={d[0]:.1f}s  max={d[-1]:.1f}s  "
            f"avg={sum(d) / n:.1f}s"
        )
    if r.ollama_model_loads:
        lines.append(f"  ⚠️ Model loads: **{r.ollama_model_loads}**")
    if r.ollama_model_unloads:
        lines.append(f"  📦 Model unloads: {r.ollama_model_unloads}")
    if r.ollama_loaded_runners is not None:
        lines.append(f"  Loaded runners: {r.ollama_loaded_runners}")
    if r.ollama_kv_cache_events:
        lines.append(f"  KV cache allocs: {r.ollama_kv_cache_events}")
    if r.api_loaded_models:
        names = [
            f"{m['name']} ({m['size_mb']:.0f}MB)"
            for m in r.api_loaded_models
        ]
        lines.append(f"  Models in memory: {', '.join(names)}")

    # System
    lines.append("\n━━━ System ━━━")
    pct = (
        r.sys_used_mem_gb / r.sys_total_mem_gb * 100
        if r.sys_total_mem_gb else 0
    )
    lines.append(
        f"  Mem: {r.sys_used_mem_gb:.0f}GB / {r.sys_total_mem_gb:.0f}GB "
        f"({pct:.0f}%) — {r.sys_mem_pressure}"
    )
    lines.append(f"  Compressor: {r.sys_compressor_mb:.0f}MB")
    lines.append(
        f"  RSS — Ollama: {r.ollama_server_rss_mb:.0f}MB, "
        f"Runner: {r.ollama_runner_rss_mb:.0f}MB"
    )
    lines.append(
        f"  RSS — OpenClaw: {r.openclaw_rss_mb:.0f}MB, "
        f"Hermes: {r.hermes_rss_mb:.0f}MB"
    )
    lines.append(
        f"  Model disk: {r.model_disk_used_gb:.0f}GB used, "
        f"{r.model_disk_avail_gb:.0f}GB free"
    )

    # OpenClaw
    lines.append("\n━━━ OpenClaw ━━━")
    lines.append(f"  Errors: {r.openclaw_errors}")
    lines.append(f"  WS reconnects: {r.openclaw_reconnects}")
    if r.openclaw_config_reloads:
        lines.append(f"  Config reloads: {r.openclaw_config_reloads}")
    if r.openclaw_shutdowns:
        lines.append(f"  Shutdowns: {r.openclaw_shutdowns}")

    # Hermes
    lines.append("\n━━━ Hermes Agent ━━━")
    if r.hermes_agent_runs:
        avg = (
            sum(r.hermes_response_times) / len(r.hermes_response_times)
            if r.hermes_response_times else 0
        )
        lines.append(
            f"  Runs: {r.hermes_agent_runs}  "
            f"API calls: {r.hermes_api_calls}  "
            f"avg response: {avg:.0f}s"
        )
    else:
        lines.append(f"  Runs: 0")
    lines.append(
        f"  Errors: {r.hermes_errors}, "
        f"Warnings: {r.hermes_warnings}"
    )
    if r.hermes_tool_errors:
        lines.append(f"  Tool errors: {r.hermes_tool_errors}")
    if r.hermes_restarts:
        lines.append(f"  Gateway restarts: {r.hermes_restarts}")

    # Alerts
    if r.alerts:
        lines.append("\n━━━ ⚠️ Alerts ━━━")
        for a in r.alerts:
            lines.append(f"  {a}")

    return "\n".join(lines)

def cmd_hourly() -> str:
    if not METRICS_FILE.exists():
        return "No metrics data yet."
    entries = []
    with open(METRICS_FILE) as f:
        for line in f:
            if line.strip():
                entries.append(json.loads(line))
    if not entries:
        return "No metrics data yet."

    total_req = sum(e.get("ollama", {}).get("requests", 0) for e in entries)
    total_loads = sum(e.get("ollama", {}).get("loads", 0) for e in entries)
    total_runs = sum(e.get("hermes", {}).get("runs", 0) for e in entries)
    total_api = sum(e.get("hermes", {}).get("api_calls", 0) for e in entries)
    total_oc_err = sum(e.get("openclaw", {}).get("errors", 0) for e in entries)
    total_h_err = sum(e.get("hermes", {}).get("errors", 0) for e in entries)
    latest = entries[-1]["ts"][:19]

    return (
        f"📊 Summary ({len(entries)} ticks, latest: {latest}Z)\n"
        f"  Ollama requests: {total_req}, loads: {total_loads}\n"
        f"  Hermes runs: {total_runs}, API calls: {total_api}\n"
        f"  Errors: OC={total_oc_err}, Hermes={total_h_err}"
    )

def cmd_status() -> str:
    parts = ["🔧 Monitor Status"]
    parts.append(f"  Base dir: {BASE_DIR}")
    parts.append(f"  Cache: {CACHE_DIR}")

    for key, path in [
        ("ollama", OLLAMA_LOG),
        ("openclaw", OPENCLAW_LOG),
        ("hermes_errors", HERMES_ERRORS_LOG),
        ("hermes_gateway", HERMES_GATEWAY_LOG),
    ]:
        exists = "✓" if path.exists() else "✗"
        size = path.stat().st_size if path.exists() else 0
        parts.append(f"  {key}: {exists} ({size / 1024:.0f}KB)")

    if OFFSET_FILE.exists():
        for k, v in json.loads(OFFSET_FILE.read_text()).items():
            parts.append(f"    offset[{k}] = {v}")

    if METRICS_FILE.exists():
        with open(METRICS_FILE) as f:
            ticks = sum(1 for _ in f)
        parts.append(f"  Ticks stored: {ticks}")

    return "\n".join(parts)

# ── CLI ────────────────────────────────────────────────────────

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "tick"

    if cmd == "tick":
        r = run_tick()
        has_activity = (
            r.ollama_requests > 0 or r.ollama_model_loads > 0 or
            r.openclaw_errors > 0 or r.hermes_errors > 0 or
            r.hermes_agent_runs > 0 or r.alerts or
            r.hermes_tool_errors > 0
        )
        if has_activity:
            print(format_report(r))
        # else: print nothing — no_agent=true delivers stdout to Discord,
        # so silence = "no message delivered"

    elif cmd == "hourly":
        print(cmd_hourly())

    elif cmd == "status":
        print(cmd_status())

    else:
        print(f"Unknown: {cmd}. Use: tick | hourly | status")
        sys.exit(1)
