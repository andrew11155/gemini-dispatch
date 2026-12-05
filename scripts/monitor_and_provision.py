#!/usr/bin/env python3
"""Monitor Tailscale peers and auto-provision Gemini Dispatch when they come online.

Runs on an always-on Tailscale node (e.g., a home server or Raspberry Pi). Polls
`tailscale status --json`, provisions target nodes over SSH once they come
online, starts their worker daemon, verifies /health, and optionally posts a
notification to a Discord webhook.
"""

from __future__ import annotations

import argparse
import json
import os
import getpass
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

DEFAULT_TARGETS: list[str] = [
    t.strip() for t in os.environ.get("GEMINI_DISPATCH_TARGETS", "").split(",") if t.strip()
]
DEFAULT_SSH_USERS: list[str] = list(
    dict.fromkeys([getpass.getuser(), "ubuntu", "admin", "root"])
)


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def load_webhook_url(cli_url: str | None) -> str | None:
    if cli_url:
        return cli_url.strip()
    env_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if env_url:
        return env_url
    cfg_file = Path.home() / ".gemini-dispatch" / "discord_webhook.txt"
    if cfg_file.is_file():
        val = cfg_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    return None


def notify_discord(webhook_url: str | None, content: str) -> None:
    if not webhook_url:
        return
    payload = json.dumps({"content": content}).encode("utf-8")
    req = Request(
        webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "GeminiDispatchProvisioner/1.0",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            _ = resp.read()
    except (URLError, OSError) as exc:
        log(f"Discord webhook failed: {exc}")


def check_worker_health(ip: str, port: int = 8765) -> dict[str, Any] | None:
    try:
        with urlopen(f"http://{ip}:{port}/health", timeout=3) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, json.JSONDecodeError):
        pass
    return None


def get_tailscale_peers() -> list[dict[str, Any]]:
    res = subprocess.run(
        ["tailscale", "status", "--json"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    data = json.loads(res.stdout)
    peers = []
    for p in (data.get("Peer") or {}).values():
        if isinstance(p, dict):
            peers.append(p)
    return peers


def ssh_run(user: str, ip: str, cmd: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "ssh",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            f"{user}@{ip}",
            cmd,
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def provision_node(
    ip: str,
    name: str,
    plugin_dir: Path,
    ssh_users: list[str],
    port: int,
) -> tuple[bool, str]:
    # 1. Already healthy?
    health = check_worker_health(ip, port)
    if health and health.get("status") == "ok":
        return True, f"Worker already running (agy_available={health.get('agy_available')})"

    # 2. Find working SSH user
    chosen_user: str | None = None
    remote_home = ""
    for user in ssh_users:
        res = ssh_run(user, ip, "printf '%s' \"$HOME\"")
        if res.returncode == 0 and res.stdout.strip():
            chosen_user = user
            remote_home = res.stdout.strip()
            break

    if not chosen_user:
        return False, f"SSH failed for all candidate users ({', '.join(ssh_users)})"

    remote_plugin = f"{remote_home}/.gemini/config/plugins/gemini-dispatch"
    remote_dispatch = f"{remote_home}/.gemini-dispatch"

    # 3. Create directories and copy plugin files
    mk = ssh_run(
        chosen_user,
        ip,
        f"mkdir -p {shlex.quote(remote_plugin)} {shlex.quote(remote_dispatch)}",
    )
    if mk.returncode != 0:
        return False, f"mkdir failed: {mk.stderr.strip()}"

    items = [
        "plugin.json",
        "mcp_config.json",
        "skills",
        "rules",
        "coordinator",
        "worker",
    ]
    existing_items = [str(plugin_dir / item) for item in items if (plugin_dir / item).exists()]
    scp_res = subprocess.run(
        [
            "scp",
            "-r",
            "-q",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "BatchMode=yes",
            *existing_items,
            f"{chosen_user}@{ip}:{remote_plugin}/",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if scp_res.returncode != 0:
        return False, f"scp failed: {scp_res.stderr.strip()}"

    # 4. Update mcp_config.json with remote absolute path & start worker
    mcp_cfg = json.dumps(
        {
            "mcpServers": {
                "gemini-dispatch": {
                    "command": "python3",
                    "args": [f"{remote_plugin}/coordinator/mcp_server.py"],
                    "env": {"GEMINI_DISPATCH_PORT": str(port)},
                }
            }
        },
        indent=2,
    )
    setup_cmd = (
        f"cat <<'EOF' > {shlex.quote(remote_plugin + '/mcp_config.json')}\n"
        f"{mcp_cfg}\nEOF\n"
        f"AGY_BIN=$(command -v agy || ls {shlex.quote(remote_home)}/.local/bin/agy "
        f"/opt/homebrew/bin/agy /usr/local/bin/agy 2>/dev/null | head -n 1)\n"
        f"PY_BIN=$(command -v python3 || ls /opt/homebrew/bin/python3 /usr/local/bin/python3 2>/dev/null | head -n 1)\n"
        f"nohup \"$PY_BIN\" {shlex.quote(remote_plugin + '/worker/worker_server.py')} "
        f"--port {port} ${{AGY_BIN:+--agy-bin \"$AGY_BIN\"}} "
        f"> {shlex.quote(remote_dispatch + '/worker.log')} 2>&1 < /dev/null &"
    )
    start_res = ssh_run(chosen_user, ip, setup_cmd, timeout=30)
    if start_res.returncode != 0:
        return False, f"Remote start failed: {start_res.stderr.strip()}"

    time.sleep(2)
    health = check_worker_health(ip, port)
    if health and health.get("status") == "ok":
        return True, (
            f"Provisioned as `{chosen_user}` and started worker "
            f"(agy_available={health.get('agy_available')})"
        )
    return False, "Files copied and worker launched, but /health did not respond yet"


def load_state(state_file: Path) -> dict[str, Any]:
    if state_file.is_file():
        try:
            return json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {"provisioned": {}}


def save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-provision Tailscale nodes")
    parser.add_argument("--interval", type=int, default=30, help="Poll interval seconds")
    parser.add_argument("--port", type=int, default=8765, help="Worker port")
    parser.add_argument(
        "--plugin-dir",
        default=str(Path.home() / ".gemini" / "config" / "plugins" / "gemini-dispatch"),
    )
    parser.add_argument(
        "--state-file",
        default=str(Path.home() / ".gemini-dispatch" / "provisioned.json"),
    )
    parser.add_argument("--webhook-url", default=None)
    parser.add_argument(
        "--targets",
        nargs="*",
        default=DEFAULT_TARGETS,
        help="Tailscale IPs or hostnames to watch (or set GEMINI_DISPATCH_TARGETS)",
    )
    parser.add_argument(
        "--ssh-users",
        nargs="+",
        default=DEFAULT_SSH_USERS,
        help="Candidate SSH usernames to try when provisioning",
    )
    parser.add_argument("--once", action="store_true", help="Run a single check and exit")
    args = parser.parse_args()

    plugin_dir = Path(args.plugin_dir)
    state_file = Path(args.state_file)
    target_set = {t.lower() for t in args.targets}
    if not target_set:
        log("No targets specified. Pass --targets <ip_or_hostname...> or set GEMINI_DISPATCH_TARGETS.")
        return 1
    state = load_state(state_file)
    last_failures: dict[str, str] = {}

    log(f"Started monitor for targets={sorted(target_set)} interval={args.interval}s")

    while True:
        webhook_url = load_webhook_url(args.webhook_url)
        try:
            peers = get_tailscale_peers()
        except Exception as exc:
            log(f"Error reading tailscale status: {exc}")
            peers = []

        for peer in peers:
            ips = peer.get("TailscaleIPs") or []
            ipv4 = next((ip for ip in ips if ":" not in ip), "")
            name = (peer.get("HostName") or ipv4).strip()
            online = bool(peer.get("Online"))

            if not online:
                continue
            if ipv4.lower() not in target_set and name.lower() not in target_set:
                continue
            if ipv4 in state["provisioned"]:
                continue

            log(f"Target {name} ({ipv4}) is ONLINE! Provisioning...")
            ok, msg = provision_node(ipv4, name, plugin_dir, args.ssh_users, args.port)
            log(f"Result for {name} ({ipv4}): ok={ok} msg={msg}")

            if ok:
                last_failures.pop(ipv4, None)
                state["provisioned"][ipv4] = {
                    "name": name,
                    "provisioned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "details": msg,
                }
                save_state(state_file, state)
                notify_discord(
                    webhook_url,
                    f"✅ **Gemini Dispatch** provisioned **{name}** (`{ipv4}`): {msg}",
                )
            elif last_failures.get(ipv4) != msg:
                last_failures[ipv4] = msg
                notify_discord(
                    webhook_url,
                    f"⚠️ **Gemini Dispatch** saw **{name}** (`{ipv4}`) online, but setup failed: {msg}",
                )

        if args.once:
            break
        time.sleep(args.interval)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
