#!/usr/bin/env python3
"""End-to-end unit and integration tests for Gemini Dispatch."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

_DIRECT_OPENER = build_opener(ProxyHandler({}))

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "worker"))
sys.path.insert(0, str(ROOT_DIR / "coordinator"))

import mcp_server  # noqa: E402
import worker_server  # noqa: E402


def http_call(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    req_headers = dict(headers or {})
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = Request(url, data=body, headers=req_headers, method=method)
    try:
        with _DIRECT_OPENER.open(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw) if raw else {}


class TestGeminiDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)

        # Create a mock `agy` executable that echoes the prompt or sleeps
        self.fake_agy = self.tmp_path / "agy"
        self.fake_agy.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "arg = sys.argv[-1]\n"
            "prompt = arg[len('--print='):] if arg.startswith('--print=') else arg\n"
            "if 'SLEEP' in prompt:\n"
            "    time.sleep(5)\n"
            "    print('slept')\n"
            "else:\n"
            "    print(f'ECHO:{prompt}')\n",
            encoding="utf-8",
        )
        self.fake_agy.chmod(self.fake_agy.stat().st_mode | stat.S_IXUSR)

        self.store = worker_server.JobStore(str(self.tmp_path / "jobs.db"))
        self.executor = worker_server.TaskExecutor(
            store=self.store,
            agy_bin=str(self.fake_agy),
        )
        handler = worker_server.make_handler(
            executor=self.executor,
            store=self.store,
            auth_token="secret-token",
            tailscale_ip="100.64.0.99",
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        # Write a nodes.json pointing to our test worker
        self.nodes_file = self.tmp_path / "nodes.json"
        self.nodes_file.write_text(
            json.dumps(
                {
                    "default_port": self.port,
                    "nodes": {
                        "test-node": {
                            "host": "127.0.0.1",
                            "port": self.port,
                            "token": "secret-token",
                            "description": "Local test worker",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def test_worker_health_and_auth(self) -> None:
        status, data = http_call(f"{self.base_url}/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["agy_available"])
        self.assertEqual(data["tailscale_ip"], "100.64.0.99")

        # Unauthenticated /tasks must be rejected
        status, _ = http_call(f"{self.base_url}/tasks")
        self.assertEqual(status, 401)

    def test_worker_sync_and_async_and_cancel(self) -> None:
        auth = {"Authorization": "Bearer secret-token"}

        # Sync dispatch
        status, data = http_call(
            f"{self.base_url}/tasks",
            method="POST",
            payload={"prompt": "hello world", "mode": "sync"},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["output"].strip(), "ECHO:hello world")

        # Async dispatch + cancel
        status, data = http_call(
            f"{self.base_url}/tasks",
            method="POST",
            payload={"prompt": "SLEEP now", "mode": "async"},
            headers=auth,
        )
        self.assertEqual(status, 202)
        job_id = data["job_id"]

        # Wait briefly so process starts, then cancel
        time.sleep(0.15)
        status, cancelled = http_call(
            f"{self.base_url}/tasks/{job_id}/cancel",
            method="POST",
            payload={},
            headers=auth,
        )
        self.assertEqual(status, 200)

        # Wait for worker thread to finalize status
        for _ in range(20):
            _, job = http_call(f"{self.base_url}/tasks/{job_id}", headers=auth)
            if job["status"] == "cancelled":
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "cancelled")

    def test_mcp_protocol_and_tailscale_discovery(self) -> None:
        fake_ts = {
            "Self": {
                "HostName": "local-box",
                "DNSName": "local-box.ts.net.",
                "TailscaleIPs": ["100.64.0.1"],
                "OS": "linux",
                "Online": True,
            },
            "Peer": {
                "nodekey:abc": {
                    "HostName": "offline-box",
                    "DNSName": "offline-box.ts.net.",
                    "TailscaleIPs": ["100.64.0.2"],
                    "OS": "linux",
                    "Online": False,
                }
            },
        }
        coord = mcp_server.DispatchCoordinator(nodes_file=str(self.nodes_file))
        proto = mcp_server.MCPProtocol(coord)

        init_resp = proto.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "gemini-dispatch")

        tools_resp = proto.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
        self.assertIn("list_nodes", tool_names)
        self.assertIn("dispatch_task", tool_names)

        with patch.object(mcp_server, "get_tailscale_status", return_value=fake_ts):
            nodes_resp = proto.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "list_nodes", "arguments": {"probe_health": True}},
                }
            )
            payload = json.loads(nodes_resp["result"]["content"][0]["text"])
            by_name = {n["name"]: n for n in payload["nodes"]}
            self.assertTrue(by_name["test-node"]["worker_reachable"])
            self.assertFalse(by_name["offline-box"]["worker_reachable"])

            dispatch_resp = proto.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "dispatch_task",
                        "arguments": {
                            "node": "test-node",
                            "prompt": "via mcp",
                            "mode": "sync",
                        },
                    },
                }
            )
            self.assertFalse(dispatch_resp["result"]["isError"])
            d_payload = json.loads(dispatch_resp["result"]["content"][0]["text"])
            self.assertEqual(d_payload["output"].strip(), "ECHO:via mcp")

    def test_mcp_stdio_roundtrip(self) -> None:
        env = os.environ.copy()
        env["GEMINI_DISPATCH_NODES_FILE"] = str(self.nodes_file)
        reqs = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "dispatch_task",
                        "arguments": {
                            "node": "test-node",
                            "prompt": "stdio test",
                            "mode": "sync",
                        },
                    },
                }
            )
            + "\n"
        )
        proc = subprocess.run(
            [sys.executable, str(ROOT_DIR / "coordinator" / "mcp_server.py")],
            input=reqs,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["id"], 1)
        result_payload = json.loads(lines[1]["result"]["content"][0]["text"])
        self.assertEqual(result_payload["output"].strip(), "ECHO:stdio test")

    def test_build_command_attaches_prompt_to_print_flag(self) -> None:
        executor = worker_server.TaskExecutor(
            store=self.store,
            agy_bin="agy",
            allow_skip_permissions=True,
        )
        cmd = executor.build_command(
            prompt="hello world",
            model="gemini-4-hydrogen-medium",
            execution_mode="plan",
            skip_permissions=True,
            cwd="/tmp/repo",
        )
        self.assertEqual(
            cmd,
            [
                "agy",
                "--output-format",
                "text",
                "--remote-control",
                "--model",
                "gemini-4-hydrogen-medium",
                "--mode",
                "plan",
                "--add-dir",
                "/tmp/repo",
                "--dangerously-skip-permissions",
                "--print=hello world",
            ],
        )

    def test_discord_reporter_forum_thread_and_text_fallback(self) -> None:
        calls: list[tuple[str, str, dict]] = []

        def fake_request(url: str, payload: dict, method: str = "POST") -> tuple[int, dict]:
            calls.append((method, url, payload))
            if "thread_name" in payload:
                return 200, {"id": "msg-1", "channel_id": "thread-123"}
            return 200, {"id": "msg-2"}

        reporter = worker_server.DiscordReporter("https://discord.example/api/webhooks/1/tok", hostname="nodeA")
        reporter._request = fake_request  # type: ignore[method-assign]
        job = worker_server.JobRecord(job_id="abc123", prompt="check ebay bot", status="running")
        reporter.notify_started(job)
        job.status = "completed"
        job.exit_code = 0
        job.output = "all good"
        reporter.notify_finished(job)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "POST")
        self.assertIn("wait=true", calls[0][1])
        self.assertIn("thread_name", calls[0][2])
        self.assertEqual(calls[1][0], "POST")
        self.assertIn("thread_id=thread-123", calls[1][1])

        # Text-channel fallback: 400 on thread_name -> POST without thread_name -> PATCH on finish
        calls.clear()

        def fake_text_request(url: str, payload: dict, method: str = "POST") -> tuple[int, dict]:
            calls.append((method, url, payload))
            if "thread_name" in payload:
                raise worker_server.HTTPError(url, 400, "Bad Request", {}, None)  # type: ignore[arg-type]
            return 200, {"id": "msg-99"}

        reporter._request = fake_text_request  # type: ignore[method-assign]
        job2 = worker_server.JobRecord(job_id="def456", prompt="check ebay bot", status="running")
        reporter.notify_started(job2)
        job2.status = "failed"
        job2.exit_code = 1
        job2.error = "boom"
        reporter.notify_finished(job2)

        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1][0], "POST")
        self.assertNotIn("thread_name", calls[1][2])
        self.assertEqual(calls[2][0], "PATCH")
        self.assertTrue(calls[2][1].endswith("/messages/msg-99"))

    def test_worker_dashboard_html(self) -> None:
        for path in ("/", "/dashboard"):
            req = Request(f"{self.base_url}{path}", method="GET")
            with _DIRECT_OPENER.open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                body = resp.read().decode("utf-8")
                self.assertIn("Gemini Dispatch Worker", body)


if __name__ == "__main__":
    unittest.main()
