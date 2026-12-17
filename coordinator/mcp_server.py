#!/usr/bin/env python3
"""MCP Coordinator Server for Gemini Dispatch.

Supports both Stdio (for Antigravity `mcp_config.json`) and Streamable HTTP
(`/mcp`, for the Gemini app or remote MCP clients) using pure Python stdlib.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

_DIRECT_OPENER = build_opener(ProxyHandler({}))

SERVER_NAME = "gemini-dispatch"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2025-03-26"
DEFAULT_WORKER_PORT = int(os.environ.get("GEMINI_DISPATCH_PORT", "8765"))


def load_nodes_config(config_path: str | None = None) -> dict[str, Any]:
    """Load optional static node aliases/overrides from nodes.json."""
    candidates = []
    if config_path:
        candidates.append(Path(config_path))
    env_path = os.environ.get("GEMINI_DISPATCH_NODES_FILE")
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(Path.home() / ".gemini-dispatch" / "nodes.json")
    candidates.append(Path(__file__).resolve().parent.parent / "nodes.json")

    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                pass
    return {"default_port": DEFAULT_WORKER_PORT, "nodes": {}}


def get_tailscale_status() -> dict[str, Any] | None:
    """Run `tailscale status --json` and return parsed JSON if available."""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        return None
    try:
        res = subprocess.run(
            [ts_bin, "status", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            if isinstance(data, dict):
                return data
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        pass
    return None


def _format_url_host(host: str) -> str:
    """Bracket raw IPv6 literals when formatting http://host:port URLs."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json"}
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = Request(url, data=body, headers=headers, method=method)
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"error": raw or str(exc)}
        return exc.code, data
    except (URLError, TimeoutError, OSError) as exc:
        return 0, {"error": str(exc)}


class DispatchCoordinator:
    """Discovers Tailscale nodes and dispatches tasks to worker daemons."""

    def __init__(
        self,
        nodes_file: str | None = None,
        default_token: str | None = None,
    ) -> None:
        self.nodes_file = nodes_file
        self.default_token = default_token or os.environ.get("GEMINI_DISPATCH_TOKEN")

    def _collect_nodes(self) -> list[dict[str, Any]]:
        cfg = load_nodes_config(self.nodes_file)
        default_port = int(cfg.get("default_port", DEFAULT_WORKER_PORT))
        configured_nodes = cfg.get("nodes", {}) or {}

        nodes_by_key: dict[str, dict[str, Any]] = {}

        # 1. Discover Tailscale peers
        ts = get_tailscale_status()
        if ts:
            entries = []
            if isinstance(ts.get("Self"), dict):
                entries.append(("self", ts["Self"]))
            peers = ts.get("Peer") or {}
            if isinstance(peers, dict):
                for peer in peers.values():
                    if isinstance(peer, dict):
                        entries.append(("peer", peer))

            for role, entry in entries:
                hostname = (entry.get("HostName") or "").strip()
                if hostname == "funnel-ingress-node":
                    continue
                dns_name = (entry.get("DNSName") or "").rstrip(".")
                ips = entry.get("TailscaleIPs") or []
                ipv4 = next((ip for ip in ips if ":" not in ip), ips[0] if ips else "")
                if not (hostname or ipv4):
                    continue
                key = (hostname or ipv4).lower()
                nodes_by_key[key] = {
                    "name": hostname or ipv4,
                    "host": ipv4 or dns_name or hostname,
                    "dns_name": dns_name or None,
                    "tailscale_ips": ips,
                    "os": entry.get("OS"),
                    "online": bool(entry.get("Online", role == "self")),
                    "role": role,
                    "port": default_port,
                    "source": "tailscale",
                }

        # 2. Merge static overrides/aliases from nodes.json
        for alias, info in configured_nodes.items():
            if not isinstance(info, dict):
                continue
            host = info.get("host") or alias
            key = alias.lower()
            existing = nodes_by_key.get(key, {})
            nodes_by_key[key] = {
                **existing,
                "name": alias,
                "host": host,
                "port": int(info.get("port", existing.get("port", default_port))),
                "description": info.get("description"),
                "token": info.get("token"),
                "online": existing.get("online", True),
                "source": "nodes.json+tailscale" if existing else "nodes.json",
            }

        return list(nodes_by_key.values())

    def _probe_node(self, node: dict[str, Any]) -> dict[str, Any]:
        result = {k: v for k, v in node.items() if k != "token"}
        if not node.get("online", True):
            result["worker_reachable"] = False
            result["worker_status"] = "tailscale_offline"
            return result

        url = f"http://{_format_url_host(node['host'])}:{node['port']}/health"
        status, data = _http_json(url, timeout=2.5)
        if status == 200:
            result["worker_reachable"] = True
            result["worker_health"] = data
        else:
            result["worker_reachable"] = False
            result["worker_error"] = data.get("error", f"HTTP {status}")
        return result

    def list_nodes(self, probe_health: bool = True) -> dict[str, Any]:
        nodes = self._collect_nodes()
        if not probe_health or not nodes:
            return {
                "nodes": [{k: v for k, v in n.items() if k != "token"} for n in nodes]
            }
        with ThreadPoolExecutor(max_workers=min(16, len(nodes))) as pool:
            probed = list(pool.map(self._probe_node, nodes))
        return {"nodes": probed}

    def resolve_node(self, target: str) -> tuple[str, int, str | None]:
        """Resolve a node name, alias, DNS name, or host[:port] to (host, port, token)."""
        target_clean = target.strip()
        if ":" in target_clean and not target_clean.startswith("["):
            host_part, port_part = target_clean.rsplit(":", 1)
            if port_part.isdigit():
                return host_part, int(port_part), self.default_token

        target_lower = target_clean.lower()
        for node in self._collect_nodes():
            candidates = [
                (node.get("name") or "").lower(),
                (node.get("host") or "").lower(),
                (node.get("dns_name") or "").lower(),
            ]
            candidates.extend(ip.lower() for ip in node.get("tailscale_ips", []))
            if target_lower in candidates:
                return (
                    node["host"],
                    int(node.get("port", DEFAULT_WORKER_PORT)),
                    node.get("token") or self.default_token,
                )

        # Fallback: treat target as a direct hostname/Tailscale MagicDNS name
        return target_clean, DEFAULT_WORKER_PORT, self.default_token

    def dispatch_task(
        self,
        node: str,
        prompt: str,
        mode: str = "sync",
        cwd: str | None = None,
        model: str | None = None,
        execution_mode: str | None = None,
        timeout: float = 120.0,
        skip_permissions: bool = False,
    ) -> dict[str, Any]:
        host, port, token = self.resolve_node(node)
        url = f"http://{_format_url_host(host)}:{port}/tasks"
        body: dict[str, Any] = {
            "prompt": prompt,
            "mode": mode,
            "timeout": timeout,
            "skip_permissions": skip_permissions,
        }
        if cwd is not None:
            body["cwd"] = cwd
        if model is not None:
            body["model"] = model
        if execution_mode is not None:
            body["execution_mode"] = execution_mode

        http_timeout = (timeout + 10.0) if mode == "sync" else 15.0
        status, data = _http_json(
            url, method="POST", payload=body, token=token, timeout=http_timeout
        )
        return {"node": node, "endpoint": f"{host}:{port}", "http_status": status, **data}

    def get_task_status(self, node: str, job_id: str) -> dict[str, Any]:
        host, port, token = self.resolve_node(node)
        url = f"http://{_format_url_host(host)}:{port}/tasks/{job_id}"
        status, data = _http_json(url, method="GET", token=token, timeout=10.0)
        return {"node": node, "http_status": status, **data}

    def list_tasks(
        self, node: str, limit: int = 20, status_filter: str | None = None
    ) -> dict[str, Any]:
        host, port, token = self.resolve_node(node)
        params: dict[str, Any] = {"limit": limit}
        if status_filter:
            params["status"] = status_filter
        url = f"http://{_format_url_host(host)}:{port}/tasks?{urlencode(params)}"
        status, data = _http_json(url, method="GET", token=token, timeout=10.0)
        return {"node": node, "http_status": status, **data}

    def cancel_task(self, node: str, job_id: str) -> dict[str, Any]:
        host, port, token = self.resolve_node(node)
        url = f"http://{_format_url_host(host)}:{port}/tasks/{job_id}/cancel"
        status, data = _http_json(url, method="POST", payload={}, token=token, timeout=10.0)
        return {"node": node, "http_status": status, **data}


TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "list_nodes",
        "description": (
            "Discover Tailscale peers and configured nodes, and probe whether "
            "each node's Gemini Dispatch worker daemon is reachable."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "probe_health": {
                    "type": "boolean",
                    "description": "Probe /health on each online node (default: true).",
                    "default": True,
                }
            },
        },
    },
    {
        "name": "dispatch_task",
        "description": (
            "Dispatch a prompt/task to Gemini via Antigravity (`agy`) on a "
            "remote Tailscale node. Supports sync (waits for output) and async "
            "(returns job_id immediately)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {
                    "type": "string",
                    "description": "Target node name, Tailscale IP, MagicDNS name, or host:port.",
                },
                "prompt": {
                    "type": "string",
                    "description": "The prompt or task instruction to execute on the target node.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["sync", "async"],
                    "description": "Execution mode: 'sync' waits for completion; 'async' returns a job_id.",
                    "default": "sync",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory path on the target node.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model override for `agy --model` (e.g. 'flash', 'pro').",
                },
                "execution_mode": {
                    "type": "string",
                    "enum": ["auto", "plan", "accept-edits"],
                    "description": "Optional `agy --mode` setting.",
                },
                "timeout": {
                    "type": "number",
                    "description": "Max seconds to wait in sync mode (default: 120).",
                    "default": 120,
                },
                "skip_permissions": {
                    "type": "boolean",
                    "description": "Pass --dangerously-skip-permissions if allowed by the worker.",
                    "default": False,
                },
            },
            "required": ["node", "prompt"],
        },
    },
    {
        "name": "get_task_status",
        "description": "Check the status and output of a dispatched job on a target node.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Target node name or host."},
                "job_id": {"type": "string", "description": "Job ID returned by dispatch_task."},
            },
            "required": ["node", "job_id"],
        },
    },
    {
        "name": "list_tasks",
        "description": "List recent dispatched jobs on a target node.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Target node name or host."},
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of jobs to return (default: 20).",
                    "default": 20,
                },
                "status": {
                    "type": "string",
                    "enum": ["queued", "running", "completed", "failed", "cancelled"],
                    "description": "Optional status filter.",
                },
            },
            "required": ["node"],
        },
    },
    {
        "name": "cancel_task",
        "description": "Cancel a running or queued job on a target node.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Target node name or host."},
                "job_id": {"type": "string", "description": "Job ID to cancel."},
            },
            "required": ["node", "job_id"],
        },
    },
]


class MCPProtocol:
    """Handles MCP JSON-RPC 2.0 requests for both Stdio and Streamable HTTP."""

    def __init__(self, coordinator: DispatchCoordinator) -> None:
        self.coordinator = coordinator

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        # Notifications have no 'id' and expect no JSON-RPC response body
        if req_id is None:
            return None

        if method == "initialize":
            return self._ok(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )
        if method == "ping":
            return self._ok(req_id, {})
        if method == "tools/list":
            return self._ok(req_id, {"tools": TOOLS_SCHEMA})
        if method == "tools/call":
            return self._call_tool(req_id, params)

        return self._err(req_id, -32601, f"Method not found: {method}")

    def _call_tool(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return self._err(req_id, -32602, "Tool arguments must be an object")

        try:
            if name == "list_nodes":
                result = self.coordinator.list_nodes(
                    probe_health=bool(args.get("probe_health", True))
                )
            elif name == "dispatch_task":
                if not args.get("node") or not args.get("prompt"):
                    return self._err(req_id, -32602, "'node' and 'prompt' are required")
                result = self.coordinator.dispatch_task(
                    node=str(args["node"]),
                    prompt=str(args["prompt"]),
                    mode=str(args.get("mode", "sync")),
                    cwd=args.get("cwd"),
                    model=args.get("model"),
                    execution_mode=args.get("execution_mode"),
                    timeout=float(args.get("timeout", 120.0)),
                    skip_permissions=bool(args.get("skip_permissions", False)),
                )
            elif name == "get_task_status":
                if not args.get("node") or not args.get("job_id"):
                    return self._err(req_id, -32602, "'node' and 'job_id' are required")
                result = self.coordinator.get_task_status(
                    node=str(args["node"]),
                    job_id=str(args["job_id"]),
                )
            elif name == "list_tasks":
                if not args.get("node"):
                    return self._err(req_id, -32602, "'node' is required")
                result = self.coordinator.list_tasks(
                    node=str(args["node"]),
                    limit=int(args.get("limit", 20)),
                    status_filter=args.get("status"),
                )
            elif name == "cancel_task":
                if not args.get("node") or not args.get("job_id"):
                    return self._err(req_id, -32602, "'node' and 'job_id' are required")
                result = self.coordinator.cancel_task(
                    node=str(args["node"]),
                    job_id=str(args["job_id"]),
                )
            else:
                return self._err(req_id, -32602, f"Unknown tool: {name}")

            is_error = bool(
                result.get("http_status", 200) == 0
                or result.get("http_status", 200) >= 400
            )
            return self._ok(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(result, indent=2)}],
                    "isError": is_error,
                },
            )
        except Exception as exc:
            return self._ok(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            )

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }


def run_stdio(protocol: MCPProtocol) -> int:
    """Run MCP server over newline-delimited JSON on stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = MCPProtocol._err(None, -32700, f"Parse error: {exc}")
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue

        if isinstance(msg, dict):
            resp = protocol.handle_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
    return 0


def run_http(
    protocol: MCPProtocol,
    host: str,
    port: int,
    auth_token: str | None = None,
    mcp_path: str = "/mcp",
) -> int:
    """Run MCP server over Streamable HTTP (`/mcp`)."""
    normalized_path = mcp_path.rstrip("/") or "/mcp"

    class MCPHttpHandler(BaseHTTPRequestHandler):
        server_version = f"GeminiDispatchMCP/{SERVER_VERSION}"

        def log_message(self, format: str, *args: Any) -> None:
            if os.environ.get("GEMINI_DISPATCH_DEBUG"):
                super().log_message(format, *args)

        def _send_cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Accept, Authorization, Mcp-Session-Id",
            )

        def _check_auth(self) -> bool:
            if not auth_token:
                return True
            if self.headers.get("Authorization", "") == f"Bearer {auth_token}":
                return True
            body = json.dumps({"error": "Missing or invalid Bearer token"}).encode(
                "utf-8"
            )
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self._send_cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors()
            self.end_headers()

        def _read_request_body(self) -> bytes:
            te = self.headers.get("Transfer-Encoding", "").lower()
            if "chunked" in te:
                chunks: list[bytes] = []
                while True:
                    size_line = self.rfile.readline().strip()
                    if not size_line:
                        break
                    chunk_size = int(size_line.split(b";", 1)[0], 16)
                    if chunk_size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(chunk_size))
                    self.rfile.readline()
                return b"".join(chunks)
            length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(length) if length > 0 else b""

        def do_HEAD(self) -> None:
            self.send_response(HTTPStatus.OK)
            self._send_cors()
            self.end_headers()

        def do_GET(self) -> None:
            if os.environ.get("GEMINI_DISPATCH_DEBUG"):
                print(f"[DEBUG GET] {self.path} headers={dict(self.headers)}", file=sys.stderr, flush=True)
            if self.path.rstrip("/") == "/health":
                body = json.dumps(
                    {"status": "ok", "server": SERVER_NAME, "version": SERVER_VERSION}
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self._send_cors()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self._send_cors()
            self.end_headers()

        def do_POST(self) -> None:
            if os.environ.get("GEMINI_DISPATCH_DEBUG"):
                print(f"[DEBUG POST] {self.path} headers={dict(self.headers)}", file=sys.stderr, flush=True)
            if self.path.rstrip("/") != normalized_path:
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()
                return
            if not self._check_auth():
                return
            try:
                raw = self._read_request_body()
            except ValueError:
                self.send_response(HTTPStatus.BAD_REQUEST)
                self.end_headers()
                return
            try:
                msg = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                body = json.dumps(
                    MCPProtocol._err(None, -32700, f"Parse error: {exc}")
                ).encode("utf-8")
                self.send_response(HTTPStatus.BAD_REQUEST)
                self._send_cors()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if isinstance(msg, list):
                responses = [
                    r for item in msg if isinstance(item, dict)
                    for r in [protocol.handle_message(item)] if r is not None
                ]
                if not responses:
                    self.send_response(HTTPStatus.ACCEPTED)
                    self._send_cors()
                    self.end_headers()
                    return
                body = json.dumps(responses).encode("utf-8")
            elif isinstance(msg, dict):
                resp = protocol.handle_message(msg)
                if resp is None:
                    self.send_response(HTTPStatus.ACCEPTED)
                    self._send_cors()
                    self.end_headers()
                    return
                body = json.dumps(resp).encode("utf-8")
            else:
                self.send_response(HTTPStatus.BAD_REQUEST)
                self.end_headers()
                return

            self.send_response(HTTPStatus.OK)
            self._send_cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer((host, port), MCPHttpHandler)
    print(
        f"Gemini Dispatch MCP (Streamable HTTP) listening on http://{host}:{port}/mcp",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down MCP HTTP server...", file=sys.stderr)
    finally:
        server.server_close()
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Gemini Dispatch MCP Coordinator")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTP bind host when --transport=http (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8766,
        help="HTTP listen port when --transport=http (default: 8766)",
    )
    parser.add_argument(
        "--nodes-file",
        default=None,
        help="Path to nodes.json override file",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GEMINI_DISPATCH_MCP_TOKEN"),
        help="Optional Bearer token required on HTTP /mcp requests",
    )
    parser.add_argument(
        "--path",
        default=os.environ.get("GEMINI_DISPATCH_MCP_PATH", "/mcp"),
        help="HTTP endpoint path when --transport=http (default: /mcp)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    coordinator = DispatchCoordinator(nodes_file=args.nodes_file)
    protocol = MCPProtocol(coordinator)
    if args.transport == "http":
        return run_http(
            protocol,
            args.host,
            args.port,
            auth_token=args.token,
            mcp_path=args.path,
        )
    return run_stdio(protocol)


if __name__ == "__main__":
    raise SystemExit(main())
