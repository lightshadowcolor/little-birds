# little-birds

Infrastructure monitoring for local AI stack: **Ollama + OpenClaw + Hermes Agent on macOS.**

## Quick start

```bash
cd ~/workspace/little-birds
python3 monitor.py tick    # Run one monitoring tick
python3 monitor.py hourly  # Generate hourly summary
python3 monitor.py status  # Show monitor health
```

Schedule via Hermes cron every 5 minutes (see below).

## What's tracked

### Ollama
- Request count (POST /api/chat, /v1/chat/completions, /api/generate)
- Per-request latency (p50 / min / max from request count (loads/unloads)
- KV cache allocation events
- Models currently loaded (via /api/tags)

### OpenClaw
- Errors, websocket reconnects, config reloads, shutdowns

### Hermes Agent
- Errors, warnings, tool errors
- Agent runs, API call counts, response times
- Gateway restarts

### System (macOS)
- Unified memory (total / used / free), pressure level, compressor usage
- Per-process RSS (Ollama server, runner, OpenClaw, Hermes)
- Model disk usage

## Configuration

All paths are auto-detected from `~/.ollama/`, `~/.openclaw/`, `~/.hermes/`.

Offsets (log read positions) are persisted in `.cache/offsets.json`.
Metrics are appended to `.cache/metrics.jsonl` (append-only, human readable).

## Hermes cron integration

To run every 5 minutes:

```
hermes cron --schedule "every 5m" --name "infra-monitor" \
  --path ~/workspace/little-birds/monitor.py tick
```

(Or use the cronjob tool in Hermes.)
