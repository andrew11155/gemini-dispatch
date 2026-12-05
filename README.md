# Gemini Dispatch

An Antigravity (`agy`) plugin and zero-dependency Python coordinator/worker for running prompts and background tasks on other machines over Tailscale.

Each machine runs a small Python HTTP worker bound to its Tailscale IP (`8765` by default). From any other machine on your tailnet, an `agy` agent discovers online peers via `tailscale status --json`, sends sync or async jobs, tracks them in SQLite, and optionally posts updates to Discord.

## Requirements

On each machine you want to dispatch from or to:

- Python 3.10+
- Tailscale installed and connected (`tailscale status` works)
- Antigravity CLI (`agy`) installed and logged in once interactively on any target worker

No third-party Python packages are needed. Everything uses the standard library.

## Install

Clone the repo and run the installer for your OS.

macOS / Linux:

```bash
git clone <repo-url>
cd gemini-dispatch
./install.sh
```

Windows (PowerShell):

```powershell
git clone <repo-url>
cd gemini-dispatch
.\install.ps1
```

The installer copies the plugin into `~/.gemini/config/plugins/gemini-dispatch` (`%USERPROFILE%\.gemini\config\plugins\gemini-dispatch` on Windows), writes the local `mcp_config.json`, starts the worker as a background service (`launchd` on macOS, `systemd --user` on Linux, Scheduled Task on Windows), and checks `/health` on your Tailscale IP.

Start a new `agy` session after installing so Antigravity loads the `gemini-dispatch` MCP tools (`list_nodes`, `dispatch_task`, `get_task_status`, `list_tasks`, `cancel_task`).

### Installer Options

```bash
# Save a Discord webhook for per-task updates
./install.sh --discord-webhook "https://discord.com/api/webhooks/..."

# Require a Bearer token on /tasks endpoints
./install.sh --token "your-secret-token"

# Custom port, plugin-only, or worker-only
./install.sh --port 8765 --plugin-only
./install.sh --port 8765 --worker-only

# Uninstall plugin and stop worker service
./install.sh --uninstall
```

On Windows, `install.ps1` takes `-DiscordWebhook`, `-Token`, `-Port`, `-PluginOnly`, `-WorkerOnly`, `-NoService`, and `-Uninstall`.

## Setup with an AI Agent

If you want an agent to handle setup for you, paste this after cloning:

> Run `./install.sh` (or `.\install.ps1` on Windows; pass `--discord-webhook <url>` or `-DiscordWebhook <url>` if I give you one), run `python3 -m unittest discover -s tests -v`, verify `/health` on the Tailscale IP and `agy plugin list`, and confirm `agy` is logged in on this machine.

## Live Dashboard

Every worker serves a live web dashboard at `http://<tailscale-ip>:8765/dashboard` (and `/`). It polls `/health` and `/tasks` every 3 seconds, lets you filter by status, inspect full stdout/stderr, and cancel running tasks. If `--token` is enabled on the worker, the page prompts for your Bearer token in the browser (`sessionStorage`) before loading tasks.

## Discord Notifications

To get per-task updates on Discord, pass `--discord-webhook` to the installer, set `DISCORD_WEBHOOK_URL`, or put the webhook URL in `~/.gemini-dispatch/discord_webhook.txt`.

If the webhook points to a Discord Forum channel, each task gets its own thread and long outputs are split into readable chunks inside that thread. On a standard Text channel, each task creates a status card and updates it in place when finished.

## Auto-Provisioning Sleeping Nodes

If you have an always-on machine with SSH key access to your other devices, `scripts/monitor_and_provision.py` watches `tailscale status --json` and automatically installs the plugin and starts the worker when target nodes come online:

```bash
python3 scripts/monitor_and_provision.py --targets 100.x.y.z my-laptop --interval 30
```

## Optional `nodes.json`

Copy `nodes.example.json` to `~/.gemini-dispatch/nodes.json` if you want friendly aliases, custom ports, or per-node Bearer tokens.

## Streamable HTTP Mode

To expose the coordinator over HTTP instead of stdio:

```bash
python3 coordinator/mcp_server.py --transport http --host 127.0.0.1 --port 8766
```

Point your MCP client to `http://127.0.0.1:8766/mcp`, or expose it on your tailnet with `tailscale serve https /mcp http://127.0.0.1:8766/mcp`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```
