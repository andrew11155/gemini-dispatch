#!/usr/bin/env bash
# One-command installer for Gemini Dispatch (Antigravity plugin + Tailscale worker).
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="${GEMINI_DISPATCH_PLUGIN_DIR:-$HOME/.gemini/config/plugins/gemini-dispatch}"
STATE_DIR="$HOME/.gemini-dispatch"
PORT="${GEMINI_DISPATCH_PORT:-8765}"
TOKEN="${GEMINI_DISPATCH_TOKEN:-}"
DISCORD_WEBHOOK=""
MODE="both"          # both | plugin | worker
USE_SERVICE="auto"   # auto | nohup
ALLOW_SKIP_PERMS=0
UNINSTALL=0

usage() {
  cat <<'EOF'
Gemini Dispatch Installer

Usage:
  ./install.sh [options]

Options:
  --port <port>              Worker listen port (default: 8765)
  --token <secret>           Optional Bearer token for worker /tasks endpoints
  --discord-webhook <url>    Save Discord webhook URL to ~/.gemini-dispatch/discord_webhook.txt
  --plugin-dir <path>        Plugin install path (default: ~/.gemini/config/plugins/gemini-dispatch)
  --plugin-only              Only install the Antigravity plugin (do not start worker)
  --worker-only              Only install/start the worker daemon
  --no-service               Start worker with nohup instead of launchd/systemd
  --allow-skip-permissions   Allow callers to pass --dangerously-skip-permissions
  --uninstall                Stop worker service and remove installed plugin
  -h, --help                 Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="${2:?missing port}"; shift 2 ;;
    --token) TOKEN="${2:?missing token}"; shift 2 ;;
    --discord-webhook) DISCORD_WEBHOOK="${2:?missing webhook url}"; shift 2 ;;
    --plugin-dir) PLUGIN_DIR="${2:?missing plugin dir}"; shift 2 ;;
    --plugin-only) MODE="plugin"; shift ;;
    --worker-only) MODE="worker"; shift ;;
    --no-service) USE_SERVICE="nohup"; shift ;;
    --allow-skip-permissions) ALLOW_SKIP_PERMS=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

find_python() {
  for cand in "$(command -v python3 || true)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        echo "$cand"
        return 0
      fi
    fi
  done
  echo "Error: Python 3.10+ is required." >&2
  exit 1
}

find_agy() {
  for cand in "$(command -v agy || true)" "$HOME/.local/bin/agy" /opt/homebrew/bin/agy /usr/local/bin/agy; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

stop_worker() {
  local os_name
  os_name="$(uname -s)"
  if [[ "$os_name" == "Darwin" ]]; then
    local plist="$HOME/Library/LaunchAgents/com.gemini-dispatch.worker.plist"
    if [[ -f "$plist" ]]; then
      launchctl bootout "gui/$(id -u)" "$plist" 2>/dev/null || launchctl unload "$plist" 2>/dev/null || true
      rm -f "$plist"
    fi
  elif [[ "$os_name" == "Linux" ]] && command -v systemctl >/dev/null 2>&1; then
    local unit="$HOME/.config/systemd/user/gemini-dispatch-worker.service"
    if [[ -f "$unit" ]]; then
      systemctl --user disable --now gemini-dispatch-worker.service 2>/dev/null || true
      rm -f "$unit"
      systemctl --user daemon-reload 2>/dev/null || true
    fi
  fi
  pkill -f "worker_server\.py" 2>/dev/null || true
}

if [[ "$UNINSTALL" -eq 1 ]]; then
  echo "Stopping Gemini Dispatch worker..."
  stop_worker
  if [[ -d "$PLUGIN_DIR" ]]; then
    rm -rf "$PLUGIN_DIR"
    echo "Removed $PLUGIN_DIR"
  fi
  echo "Uninstalled. (State in $STATE_DIR was preserved.)"
  exit 0
fi

PYTHON_BIN="$(find_python)"
AGY_BIN="$(find_agy || true)"

mkdir -p "$STATE_DIR"

if [[ -n "$DISCORD_WEBHOOK" ]]; then
  printf '%s\n' "$DISCORD_WEBHOOK" > "$STATE_DIR/discord_webhook.txt"
  chmod 600 "$STATE_DIR/discord_webhook.txt"
  echo "Saved Discord webhook to $STATE_DIR/discord_webhook.txt"
fi

if [[ "$MODE" == "both" || "$MODE" == "plugin" ]]; then
  echo "Installing plugin to $PLUGIN_DIR..."
  mkdir -p "$PLUGIN_DIR"
  for item in plugin.json nodes.example.json README.md coordinator worker skills rules scripts tests; do
    if [[ -e "$SRC_DIR/$item" ]]; then
      rm -rf "$PLUGIN_DIR/$item"
      cp -R "$SRC_DIR/$item" "$PLUGIN_DIR/$item"
    fi
  done

  "$PYTHON_BIN" - "$PLUGIN_DIR/mcp_config.json" "$PLUGIN_DIR/coordinator/mcp_server.py" "$PYTHON_BIN" "$PORT" <<'PYEOF'
import json, sys
out_path, server_path, py_bin, port = sys.argv[1:5]
cfg = {
    "mcpServers": {
        "gemini-dispatch": {
            "command": py_bin,
            "args": [server_path],
            "env": {"GEMINI_DISPATCH_PORT": str(port)},
        }
    }
}
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PYEOF
  echo "Updated $PLUGIN_DIR/mcp_config.json"
fi

if [[ "$MODE" == "both" || "$MODE" == "worker" ]]; then
  WORKER_SCRIPT="$PLUGIN_DIR/worker/worker_server.py"
  if [[ ! -f "$WORKER_SCRIPT" ]]; then
    WORKER_SCRIPT="$SRC_DIR/worker/worker_server.py"
  fi

  stop_worker

  EXTRA_ARGS=()
  EXTRA_ARGS+=("--port" "$PORT")
  if [[ -n "$AGY_BIN" ]]; then
    EXTRA_ARGS+=("--agy-bin" "$AGY_BIN")
  fi
  if [[ -n "$TOKEN" ]]; then
    EXTRA_ARGS+=("--token" "$TOKEN")
  fi
  if [[ "$ALLOW_SKIP_PERMS" -eq 1 ]]; then
    EXTRA_ARGS+=("--allow-skip-permissions")
  fi

  OS_NAME="$(uname -s)"
  STARTED_VIA_SERVICE=0

  if [[ "$USE_SERVICE" == "auto" && "$OS_NAME" == "Darwin" ]]; then
    PLIST_DIR="$HOME/Library/LaunchAgents"
    PLIST_PATH="$PLIST_DIR/com.gemini-dispatch.worker.plist"
    mkdir -p "$PLIST_DIR"
    "$PYTHON_BIN" - "$PLIST_PATH" "$PYTHON_BIN" "$WORKER_SCRIPT" "$STATE_DIR/worker.log" "$HOME" "${EXTRA_ARGS[@]}" <<'PYEOF'
import plistlib, sys
plist_path, py_bin, script_path, log_path, home_dir, *extra = sys.argv[1:]
plist = {
    "Label": "com.gemini-dispatch.worker",
    "ProgramArguments": [py_bin, script_path, *extra],
    "RunAtLoad": True,
    "KeepAlive": True,
    "StandardOutPath": log_path,
    "StandardErrorPath": log_path,
    "EnvironmentVariables": {
        "HOME": home_dir,
        "PATH": f"{home_dir}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    },
}
with open(plist_path, "wb") as f:
    plistlib.dump(plist, f)
PYEOF
    if launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH" 2>/dev/null || launchctl load "$PLIST_PATH" 2>/dev/null; then
      STARTED_VIA_SERVICE=1
      echo "Started launchd service: com.gemini-dispatch.worker"
    fi
  elif [[ "$USE_SERVICE" == "auto" && "$OS_NAME" == "Linux" ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    UNIT_DIR="$HOME/.config/systemd/user"
    UNIT_PATH="$UNIT_DIR/gemini-dispatch-worker.service"
    mkdir -p "$UNIT_DIR"
    EXEC_LINE="$PYTHON_BIN $WORKER_SCRIPT ${EXTRA_ARGS[*]}"
    cat > "$UNIT_PATH" <<EOF
[Unit]
Description=Gemini Dispatch Tailscale Worker
After=network-online.target

[Service]
Type=simple
ExecStart=$EXEC_LINE
Restart=always
RestartSec=3
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now gemini-dispatch-worker.service
    STARTED_VIA_SERVICE=1
    echo "Started systemd user service: gemini-dispatch-worker.service"
  fi

  if [[ "$STARTED_VIA_SERVICE" -eq 0 ]]; then
    nohup "$PYTHON_BIN" "$WORKER_SCRIPT" "${EXTRA_ARGS[@]}" > "$STATE_DIR/worker.log" 2>&1 < /dev/null &
    echo "Started worker in background (log: $STATE_DIR/worker.log)"
  fi

  sleep 1
  TS_IP=""
  if command -v tailscale >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null | head -n 1 || true)"
  fi
  HEALTH_HOST="${TS_IP:-127.0.0.1}"
  if command -v curl >/dev/null 2>&1; then
    echo "Checking http://${HEALTH_HOST}:${PORT}/health..."
    curl -fsS --max-time 5 "http://${HEALTH_HOST}:${PORT}/health" || true
    echo
  fi
fi

if [[ -n "$AGY_BIN" ]]; then
  echo
  "$AGY_BIN" plugin list 2>/dev/null | grep -A 2 "gemini-dispatch" || true
else
  echo
  echo "Note: 'agy' CLI was not found on PATH. Install Antigravity CLI and log in before dispatching tasks to this node."
fi

echo "Done! Restart your Antigravity session to load the gemini-dispatch MCP tools."
