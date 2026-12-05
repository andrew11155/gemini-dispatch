#!/usr/bin/env python3
"""Tailscale worker daemon for Gemini Dispatch.

Exposes a lightweight HTTP JSON API on the node's Tailscale IP to execute
prompts via the Antigravity CLI (`agy`) either synchronously or asynchronously.
Zero external dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen
import uuid

VERSION = "0.1.0"
DEFAULT_PORT = 8765
DEFAULT_SYNC_TIMEOUT = 120

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Gemini Dispatch - Live Worker Dashboard</title>
<style>
  :root {
    --bg: #0b0f14; --panel: #121821; --panel-2: #18202c; --border: #253041;
    --text: #e6edf5; --muted: #8b9bb0; --accent: #58a6ff;
    --ok: #2ecc71; --run: #3498db; --err: #e74c3c; --warn: #e67e22;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg); color: var(--text); }
  .wrap { max-width: 1100px; margin: 0 auto; padding: 24px 16px 48px; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 18px; }
  h1 { font-size: 20px; margin: 0; display: flex; align-items: center; gap: 10px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--muted); display: inline-block; }
  .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
  .dot.err { background: var(--err); }
  .meta { font-size: 13px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
  .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .kpi { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .kpi .label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
  .kpi .val { font-size: 24px; font-weight: 700; margin-top: 4px; }
  .toolbar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }
  .tabs { display: flex; gap: 6px; flex-wrap: wrap; }
  button, input { font: inherit; color: var(--text); background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 6px 12px; }
  button { cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button.active { background: var(--accent); color: #081018; border-color: var(--accent); font-weight: 600; }
  button.danger { border-color: var(--err); color: var(--err); }
  button.danger:hover { background: var(--err); color: #fff; }
  .auth { display: none; gap: 8px; align-items: center; margin-bottom: 14px; background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; }
  .auth.show { display: flex; flex-wrap: wrap; }
  .list { display: flex; flex-direction: column; gap: 10px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  .card-head { padding: 12px 16px; display: flex; justify-content: space-between; align-items: center; gap: 12px; cursor: pointer; }
  .card-head:hover { background: var(--panel-2); }
  .left { min-width: 0; flex: 1; }
  .title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 4px; }
  .pill { font-size: 11px; font-weight: 700; text-transform: uppercase; padding: 2px 8px; border-radius: 999px; }
  .pill.running, .pill.queued { background: rgba(52,152,219,.18); color: var(--run); }
  .pill.completed { background: rgba(46,204,113,.18); color: var(--ok); }
  .pill.failed { background: rgba(231,76,60,.18); color: var(--err); }
  .pill.cancelled { background: rgba(230,126,34,.18); color: var(--warn); }
  .jid { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--muted); }
  .prompt { font-size: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .right { font-size: 12px; color: var(--muted); text-align: right; white-space: nowrap; }
  .body { display: none; border-top: 1px solid var(--border); padding: 14px 16px; background: #0e131b; }
  .card.open .body { display: block; }
  .sec-label { font-size: 11px; text-transform: uppercase; color: var(--muted); margin: 10px 0 4px; letter-spacing: .04em; }
  .sec-label:first-child { margin-top: 0; }
  pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; line-height: 1.45; background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 10px; max-height: 360px; overflow: auto; }
  .empty { text-align: center; color: var(--muted); padding: 36px 16px; background: var(--panel); border: 1px dashed var(--border); border-radius: 10px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1><span id="dot" class="dot"></span> Gemini Dispatch Worker</h1>
    <div class="meta">
      <span id="hostInfo">Connecting...</span>
      <span id="agyInfo"></span>
      <span id="updatedInfo"></span>
    </div>
  </header>

  <div id="authBox" class="auth">
    <span style="font-size:13px;color:var(--muted);">Worker requires a Bearer token:</span>
    <input id="tokenInput" type="password" placeholder="Paste token..." />
    <button id="saveTokenBtn">Connect</button>
  </div>

  <div class="kpis">
    <div class="kpi"><div class="label">Total Shown</div><div class="val" id="kTotal">-</div></div>
    <div class="kpi"><div class="label">Running</div><div class="val" id="kRun" style="color:var(--run)">-</div></div>
    <div class="kpi"><div class="label">Completed</div><div class="val" id="kOk" style="color:var(--ok)">-</div></div>
    <div class="kpi"><div class="label">Failed / Cancelled</div><div class="val" id="kFail" style="color:var(--err)">-</div></div>
  </div>

  <div class="toolbar">
    <div class="tabs" id="filterTabs">
      <button data-status="" class="active">All</button>
      <button data-status="running">Running</button>
      <button data-status="completed">Completed</button>
      <button data-status="failed">Failed</button>
      <button data-status="cancelled">Cancelled</button>
    </div>
    <div style="display:flex;gap:8px;align-items:center;">
      <button id="refreshBtn">Refresh</button>
      <button id="autoBtn" class="active">Auto: 3s</button>
    </div>
  </div>

  <div id="list" class="list"><div class="empty">Loading tasks...</div></div>
</div>
<script>
(() => {
  const openIds = new Set();
  let statusFilter = "";
  let autoRefresh = true;
  let timer = null;

  const getToken = () => sessionStorage.getItem("gd_token") || "";
  const authHeaders = () => {
    const t = getToken();
    return t ? { Authorization: "Bearer " + t } : {};
  };

  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  async function refresh() {
    try {
      const hResp = await fetch("/health");
      if (hResp.ok) {
        const h = await hResp.json();
        document.getElementById("dot").className = "dot ok";
        document.getElementById("hostInfo").textContent = `${h.hostname || "worker"} (${h.tailscale_ip || "local"})`;
        document.getElementById("agyInfo").textContent = h.agy_available ? "agy: ready" : "agy: missing";
      }
    } catch {
      document.getElementById("dot").className = "dot err";
    }

    const q = statusFilter ? `?limit=50&status=${encodeURIComponent(statusFilter)}` : "?limit=50";
    try {
      const tResp = await fetch("/tasks" + q, { headers: authHeaders() });
      if (tResp.status === 401) {
        document.getElementById("authBox").classList.add("show");
        document.getElementById("list").replaceChildren(el("div", "empty", "Enter Bearer token above to view tasks."));
        return;
      }
      document.getElementById("authBox").classList.remove("show");
      const data = await tResp.json();
      const tasks = data.tasks || [];
      renderTasks(tasks);
      document.getElementById("updatedInfo").textContent = "Updated " + new Date().toLocaleTimeString();
    } catch (e) {
      document.getElementById("list").replaceChildren(el("div", "empty", "Failed to load tasks."));
    }
  }

  function renderTasks(tasks) {
    document.getElementById("kTotal").textContent = String(tasks.length);
    document.getElementById("kRun").textContent = String(tasks.filter(t => t.status === "running" || t.status === "queued").length);
    document.getElementById("kOk").textContent = String(tasks.filter(t => t.status === "completed").length);
    document.getElementById("kFail").textContent = String(tasks.filter(t => t.status === "failed" || t.status === "cancelled").length);

    const list = document.getElementById("list");
    if (!tasks.length) {
      list.replaceChildren(el("div", "empty", "No tasks match this filter."));
      return;
    }

    const nodes = tasks.map(t => {
      const card = el("div", "card" + (openIds.has(t.job_id) ? " open" : ""));
      const head = el("div", "card-head");
      head.onclick = () => {
        if (openIds.has(t.job_id)) openIds.delete(t.job_id);
        else openIds.add(t.job_id);
        card.classList.toggle("open");
      };

      const left = el("div", "left");
      const titleRow = el("div", "title-row");
      titleRow.appendChild(el("span", "pill " + t.status, t.status));
      titleRow.appendChild(el("span", "jid", t.job_id));
      if (t.model) titleRow.appendChild(el("span", "jid", "• " + t.model));
      left.appendChild(titleRow);
      left.appendChild(el("div", "prompt", (t.prompt || "").replace(/\\s+/g, " ")));

      const right = el("div", "right");
      right.appendChild(el("div", "", (t.started_at || t.created_at || "").replace("T", " ").replace("Z", " UTC")));
      if (t.exit_code !== null && t.exit_code !== undefined) {
        right.appendChild(el("div", "", "exit " + t.exit_code));
      }
      head.appendChild(left);
      head.appendChild(right);
      card.appendChild(head);

      const body = el("div", "body");
      if (t.status === "running" || t.status === "queued") {
        const cancelBtn = el("button", "danger", "Cancel Task");
        cancelBtn.style.marginBottom = "10px";
        cancelBtn.onclick = async (ev) => {
          ev.stopPropagation();
          await fetch(`/tasks/${encodeURIComponent(t.job_id)}/cancel`, { method: "POST", headers: authHeaders() });
          refresh();
        };
        body.appendChild(cancelBtn);
      }
      body.appendChild(el("div", "sec-label", "Prompt"));
      body.appendChild(el("pre", "", t.prompt || ""));
      if (t.output) {
        body.appendChild(el("div", "sec-label", "Output"));
        body.appendChild(el("pre", "", t.output));
      }
      if (t.stderr) {
        body.appendChild(el("div", "sec-label", "Stderr"));
        body.appendChild(el("pre", "", t.stderr));
      }
      if (t.error) {
        body.appendChild(el("div", "sec-label", "Error"));
        body.appendChild(el("pre", "", t.error));
      }
      card.appendChild(body);
      return card;
    });
    list.replaceChildren(...nodes);
  }

  document.getElementById("filterTabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-status]");
    if (!btn) return;
    statusFilter = btn.dataset.status || "";
    document.querySelectorAll("#filterTabs button").forEach(b => b.classList.toggle("active", b === btn));
    refresh();
  });

  document.getElementById("refreshBtn").onclick = refresh;
  document.getElementById("autoBtn").onclick = (e) => {
    autoRefresh = !autoRefresh;
    e.target.classList.toggle("active", autoRefresh);
    e.target.textContent = autoRefresh ? "Auto: 3s" : "Auto: Off";
  };
  document.getElementById("saveTokenBtn").onclick = () => {
    sessionStorage.setItem("gd_token", document.getElementById("tokenInput").value.trim());
    refresh();
  };

  refresh();
  timer = setInterval(() => { if (autoRefresh) refresh(); }, 3000);
})();
</script>
</body>
</html>
"""


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_discord_webhook_url(cli_url: str | None = None) -> str | None:
    """Resolve Discord webhook URL from CLI flag, env var, or config file."""
    if cli_url and cli_url.strip():
        return cli_url.strip()
    for env_key in ("GEMINI_DISPATCH_DISCORD_WEBHOOK", "DISCORD_WEBHOOK_URL"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    cfg_file = Path.home() / ".gemini-dispatch" / "discord_webhook.txt"
    if cfg_file.is_file():
        try:
            val = cfg_file.read_text(encoding="utf-8").strip()
            if val:
                return val
        except OSError:
            pass
    return None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


class DiscordReporter:
    """Posts per-task Discord status updates (creating a thread on Forum webhooks)."""

    def __init__(self, webhook_url: str, hostname: str | None = None) -> None:
        self.webhook_url = webhook_url.rstrip("/")
        self.hostname = hostname or socket.gethostname()
        self._lock = threading.Lock()
        self._targets: dict[str, tuple[str | None, str | None]] = {}

    def _request(
        self, url: str, payload: dict[str, Any], method: str = "POST"
    ) -> tuple[int, dict[str, Any]]:
        req = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "GeminiDispatchWorker/1.0",
            },
            method=method,
        )
        with urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}

    def _build_embed(self, job: JobRecord, phase: str) -> dict[str, Any]:
        colors = {
            "running": 0x3498DB,
            "completed": 0x2ECC71,
            "failed": 0xE74C3C,
            "cancelled": 0xE67E22,
        }
        icons = {
            "running": "🚀",
            "completed": "✅",
            "failed": "❌",
            "cancelled": "🛑",
        }
        icon = icons.get(phase, "ℹ️")
        fields = [
            {"name": "Node", "value": self.hostname, "inline": True},
            {"name": "Status", "value": phase, "inline": True},
            {"name": "Model", "value": job.model or "default", "inline": True},
        ]
        if phase == "running":
            if job.cwd:
                fields.append({"name": "Folder", "value": f"`{job.cwd}`", "inline": False})
            desc = _truncate(job.prompt.strip(), 1500)
        else:
            fields.append(
                {
                    "name": "Exit Code",
                    "value": str(job.exit_code) if job.exit_code is not None else "n/a",
                    "inline": True,
                }
            )
            parts: list[str] = []
            if job.error:
                parts.append(f"**What went wrong:** {job.error}")
            if job.output.strip():
                parts.append(_truncate(job.output.strip(), 3500))
            if job.stderr.strip():
                parts.append(f"**Error details:**\n```\n{_truncate(job.stderr.strip(), 800)}\n```")
            desc = "\n\n".join(parts) if parts else "_No output._"

        return {
            "title": f"{icon} Task `{job.job_id}` ({phase.capitalize()})",
            "description": _truncate(desc, 4000),
            "color": colors.get(phase, 0x95A5A6),
            "fields": fields,
            "footer": {"text": f"Gemini Dispatch • {job.finished_at or job.started_at or job.created_at}"},
        }

    @staticmethod
    def _chunk_text(text: str, limit: int = 1900, max_chunks: int = 5) -> list[str]:
        chunks: list[str] = []
        remaining = text.strip()
        while remaining and len(chunks) < max_chunks:
            if len(remaining) <= limit:
                chunks.append(remaining)
                remaining = ""
                break
            split_at = remaining.rfind("\n\n", 0, limit)
            if split_at < limit // 2:
                split_at = remaining.rfind("\n", 0, limit)
            if split_at < limit // 2:
                split_at = limit
            chunks.append(remaining[:split_at].rstrip())
            remaining = remaining[split_at:].lstrip()
        if remaining and chunks:
            chunks[-1] = _truncate(chunks[-1], limit - 40) + "\n\n_(output truncated)_"
        return chunks

    def notify_started(self, job: JobRecord) -> None:
        short_prompt = " ".join(job.prompt.split())
        thread_name = _truncate(f"[{self.hostname}] {job.job_id}: {short_prompt}", 100)
        embed = self._build_embed(job, "running")
        payload_with_thread = {"thread_name": thread_name, "embeds": [embed]}
        wait_url = f"{self.webhook_url}?wait=true"
        try:
            _, data = self._request(wait_url, payload_with_thread, method="POST")
            thread_id = data.get("channel_id")
            msg_id = data.get("id")
            with self._lock:
                self._targets[job.job_id] = (thread_id, msg_id)
            return
        except HTTPError as exc:
            if exc.code != 400:
                return
        except (URLError, OSError, json.JSONDecodeError):
            return

        # Fallback for standard Text channels (thread_name is Forum-only)
        try:
            _, data = self._request(wait_url, {"embeds": [embed]}, method="POST")
            with self._lock:
                self._targets[job.job_id] = (None, data.get("id"))
        except (HTTPError, URLError, OSError, json.JSONDecodeError):
            pass

    def notify_finished(self, job: JobRecord) -> None:
        with self._lock:
            thread_id, msg_id = self._targets.pop(job.job_id, (None, None))
        embed = self._build_embed(job, job.status)
        try:
            if thread_id:
                output_text = job.output.strip()
                if len(output_text) > 3500:
                    summary_embed = dict(embed)
                    summary_embed["description"] = "Finished. Full report posted below."
                    self._request(
                        f"{self.webhook_url}?thread_id={thread_id}",
                        {"embeds": [summary_embed]},
                        method="POST",
                    )
                    for chunk in self._chunk_text(output_text):
                        self._request(
                            f"{self.webhook_url}?thread_id={thread_id}",
                            {"content": chunk},
                            method="POST",
                        )
                else:
                    self._request(
                        f"{self.webhook_url}?thread_id={thread_id}",
                        {"embeds": [embed]},
                        method="POST",
                    )
            elif msg_id:
                self._request(
                    f"{self.webhook_url}/messages/{msg_id}",
                    {"embeds": [embed]},
                    method="PATCH",
                )
            else:
                self._request(self.webhook_url, {"embeds": [embed]}, method="POST")
        except (HTTPError, URLError, OSError, json.JSONDecodeError):
            pass


def detect_tailscale_ip() -> str | None:
    """Return this machine's Tailscale IPv4 address if available."""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        return None
    try:
        res = subprocess.run(
            [ts_bin, "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                ip = line.strip()
                if ip:
                    return ip
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


@dataclass
class JobRecord:
    job_id: str
    prompt: str
    status: str = "queued"
    cwd: str | None = None
    model: str | None = None
    execution_mode: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    started_at: str | None = None
    finished_at: str | None = None
    exit_code: int | None = None
    output: str = ""
    stderr: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "prompt": self.prompt,
            "status": self.status,
            "cwd": self.cwd,
            "model": self.model,
            "execution_mode": self.execution_mode,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "output": self.output,
            "stderr": self.stderr,
            "error": self.error,
        }


class JobStore:
    """Thread-safe SQLite-backed store for dispatched jobs."""

    def __init__(self, db_path: str) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL,
                    cwd TEXT,
                    model TEXT,
                    execution_mode TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    exit_code INTEGER,
                    output TEXT NOT NULL DEFAULT '',
                    stderr TEXT NOT NULL DEFAULT '',
                    error TEXT
                )
                """
            )
            self._conn.commit()

    def insert(self, job: JobRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (
                    job_id, prompt, status, cwd, model, execution_mode,
                    created_at, started_at, finished_at, exit_code,
                    output, stderr, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.prompt,
                    job.status,
                    job.cwd,
                    job.model,
                    job.execution_mode,
                    job.created_at,
                    job.started_at,
                    job.finished_at,
                    job.exit_code,
                    job.output,
                    job.stderr,
                    job.error,
                ),
            )
            self._conn.commit()

    def update(self, job: JobRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE jobs SET
                    status = ?,
                    started_at = ?,
                    finished_at = ?,
                    exit_code = ?,
                    output = ?,
                    stderr = ?,
                    error = ?
                WHERE job_id = ?
                """,
                (
                    job.status,
                    job.started_at,
                    job.finished_at,
                    job.exit_code,
                    job.output,
                    job.stderr,
                    job.error,
                    job.job_id,
                ),
            )
            self._conn.commit()

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._row_to_job(row) if row else None

    def list_recent(
        self, limit: int = 20, status: str | None = None
    ) -> list[JobRecord]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_job(r) for r in rows]

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> JobRecord:
        return JobRecord(
            job_id=row["job_id"],
            prompt=row["prompt"],
            status=row["status"],
            cwd=row["cwd"],
            model=row["model"],
            execution_mode=row["execution_mode"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            exit_code=row["exit_code"],
            output=row["output"],
            stderr=row["stderr"],
            error=row["error"],
        )


class TaskExecutor:
    """Runs `agy` prompts in background threads and manages cancellation."""

    def __init__(
        self,
        store: JobStore,
        agy_bin: str | None = None,
        allow_skip_permissions: bool = False,
        discord_reporter: DiscordReporter | None = None,
        remote_control: bool = True,
    ) -> None:
        self.store = store
        self.agy_bin = agy_bin or shutil.which("agy") or "agy"
        self.allow_skip_permissions = allow_skip_permissions
        self.discord_reporter = discord_reporter
        self.remote_control = remote_control
        self._lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._events: dict[str, threading.Event] = {}
        self._cancelled: set[str] = set()

    def active_count(self) -> int:
        with self._lock:
            return len(self._procs)

    def build_command(
        self,
        prompt: str,
        model: str | None = None,
        execution_mode: str | None = None,
        skip_permissions: bool = False,
        cwd: str | None = None,
    ) -> list[str]:
        cmd = [self.agy_bin, "--output-format", "text"]
        if os.name == "nt" and self.agy_bin.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd", "/c", self.agy_bin, "--output-format", "text"]
        if self.remote_control:
            cmd.append("--remote-control")
        if model:
            cmd.extend(["--model", model])
        if execution_mode:
            cmd.extend(["--mode", execution_mode])
        if cwd:
            cmd.extend(["--add-dir", cwd])
        if skip_permissions and self.allow_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        cmd.append(f"--print={prompt}")
        return cmd

    def submit(
        self,
        prompt: str,
        cwd: str | None = None,
        model: str | None = None,
        execution_mode: str | None = None,
        skip_permissions: bool = False,
    ) -> tuple[JobRecord, threading.Event]:
        job = JobRecord(
            job_id=uuid.uuid4().hex[:12],
            prompt=prompt,
            cwd=cwd,
            model=model,
            execution_mode=execution_mode,
        )
        done_event = threading.Event()
        self.store.insert(job)
        with self._lock:
            self._events[job.job_id] = done_event

        thread = threading.Thread(
            target=self._run_job,
            args=(job, done_event, skip_permissions),
            daemon=True,
        )
        thread.start()
        return job, done_event

    def _run_job(
        self,
        job: JobRecord,
        done_event: threading.Event,
        skip_permissions: bool,
    ) -> None:
        cmd = self.build_command(
            prompt=job.prompt,
            model=job.model,
            execution_mode=job.execution_mode,
            skip_permissions=skip_permissions,
            cwd=job.cwd,
        )
        job.status = "running"
        job.started_at = utc_now_iso()
        self.store.update(job)
        if self.discord_reporter:
            self.discord_reporter.notify_started(job)

        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=job.cwd or None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            with self._lock:
                if job.job_id in self._cancelled:
                    proc.terminate()
                self._procs[job.job_id] = proc

            stdout, stderr = proc.communicate()
            job.exit_code = proc.returncode
            job.output = stdout or ""
            job.stderr = stderr or ""

            with self._lock:
                was_cancelled = job.job_id in self._cancelled

            if was_cancelled:
                job.status = "cancelled"
            elif proc.returncode == 0:
                job.status = "completed"
            else:
                job.status = "failed"
                job.error = f"Process exited with code {proc.returncode}"
        except OSError as exc:
            job.status = "failed"
            job.error = str(exc)
        finally:
            job.finished_at = utc_now_iso()
            self.store.update(job)
            if self.discord_reporter:
                self.discord_reporter.notify_finished(job)
            with self._lock:
                self._procs.pop(job.job_id, None)
                self._cancelled.discard(job.job_id)
            done_event.set()

    def cancel(self, job_id: str) -> JobRecord | None:
        job = self.store.get(job_id)
        if not job:
            return None
        if job.status in ("completed", "failed", "cancelled"):
            return job
        with self._lock:
            self._cancelled.add(job_id)
            proc = self._procs.get(job_id)
        if proc and proc.poll() is None:
            proc.terminate()
        return self.store.get(job_id)


def make_handler(
    executor: TaskExecutor,
    store: JobStore,
    auth_token: str | None,
    tailscale_ip: str | None,
) -> type[BaseHTTPRequestHandler]:
    """Create a request handler class bound to the worker state."""

    class WorkerHandler(BaseHTTPRequestHandler):
        server_version = f"GeminiDispatchWorker/{VERSION}"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep stderr clean unless debugging
            if os.environ.get("GEMINI_DISPATCH_DEBUG"):
                super().log_message(format, *args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status: int, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if not auth_token:
                return True
            header = self.headers.get("Authorization", "")
            if header == f"Bearer {auth_token}":
                return True
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "Missing or invalid Bearer token"},
            )
            return False

        def _read_json_body(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"}
                )
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"}
                )
                return None
            if not isinstance(data, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": "JSON body must be an object"}
                )
                return None
            return data

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            if path in ("/", "/dashboard"):
                self._send_html(HTTPStatus.OK, DASHBOARD_HTML)
                return

            if path == "/health":
                agy_path = shutil.which(executor.agy_bin) or (
                    executor.agy_bin if Path(executor.agy_bin).exists() else None
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "version": VERSION,
                        "hostname": socket.gethostname(),
                        "tailscale_ip": tailscale_ip,
                        "agy_available": agy_path is not None,
                        "active_jobs": executor.active_count(),
                    },
                )
                return

            if not self._check_auth():
                return

            if path == "/tasks":
                qs = parse_qs(parsed.query)
                try:
                    limit = max(1, min(100, int(qs.get("limit", ["20"])[0])))
                except ValueError:
                    limit = 20
                status_filter = qs.get("status", [None])[0]
                jobs = store.list_recent(limit=limit, status=status_filter)
                self._send_json(
                    HTTPStatus.OK,
                    {"tasks": [j.to_dict() for j in jobs]},
                )
                return

            if path.startswith("/tasks/"):
                job_id = path[len("/tasks/") :]
                job = store.get(job_id)
                if not job:
                    self._send_json(
                        HTTPStatus.NOT_FOUND, {"error": f"Task '{job_id}' not found"}
                    )
                    return
                self._send_json(HTTPStatus.OK, job.to_dict())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return

            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            if path == "/tasks":
                data = self._read_json_body()
                if data is None:
                    return
                prompt = data.get("prompt")
                if not isinstance(prompt, str) or not prompt.strip():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "'prompt' must be a non-empty string"},
                    )
                    return

                mode = data.get("mode", "sync")
                if mode not in ("sync", "async"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "'mode' must be 'sync' or 'async'"},
                    )
                    return

                cwd = data.get("cwd")
                if cwd is not None:
                    if not isinstance(cwd, str) or not Path(cwd).is_dir():
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": f"'cwd' does not exist or is not a directory: {cwd}"},
                        )
                        return

                model = data.get("model")
                execution_mode = data.get("execution_mode")
                skip_permissions = bool(data.get("skip_permissions", False))
                try:
                    timeout = float(data.get("timeout", DEFAULT_SYNC_TIMEOUT))
                except (TypeError, ValueError):
                    timeout = float(DEFAULT_SYNC_TIMEOUT)

                job, done_event = executor.submit(
                    prompt=prompt,
                    cwd=cwd,
                    model=model if isinstance(model, str) else None,
                    execution_mode=(
                        execution_mode if isinstance(execution_mode, str) else None
                    ),
                    skip_permissions=skip_permissions,
                )

                if mode == "async":
                    self._send_json(HTTPStatus.ACCEPTED, job.to_dict())
                    return

                finished = done_event.wait(timeout=max(0.1, timeout))
                latest = store.get(job.job_id) or job
                payload = latest.to_dict()
                if not finished:
                    payload["timed_out_waiting"] = True
                    self._send_json(HTTPStatus.ACCEPTED, payload)
                    return
                self._send_json(HTTPStatus.OK, payload)
                return

            if path.startswith("/tasks/") and path.endswith("/cancel"):
                job_id = path[len("/tasks/") : -len("/cancel")]
                job = executor.cancel(job_id)
                if not job:
                    self._send_json(
                        HTTPStatus.NOT_FOUND, {"error": f"Task '{job_id}' not found"}
                    )
                    return
                self._send_json(HTTPStatus.OK, job.to_dict())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return WorkerHandler


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Gemini Dispatch Tailscale Worker Daemon"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("GEMINI_DISPATCH_HOST", "auto"),
        help="Bind address ('auto' detects Tailscale IPv4, fallback 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("GEMINI_DISPATCH_PORT", DEFAULT_PORT)),
        help=f"Listen port (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get(
            "GEMINI_DISPATCH_DB",
            str(Path.home() / ".gemini-dispatch" / "jobs.db"),
        ),
        help="SQLite database path for job history",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GEMINI_DISPATCH_TOKEN"),
        help="Optional Bearer token required on /tasks endpoints",
    )
    parser.add_argument(
        "--agy-bin",
        default=os.environ.get("GEMINI_DISPATCH_AGY_BIN"),
        help="Path to the agy executable",
    )
    parser.add_argument(
        "--allow-skip-permissions",
        action="store_true",
        default=os.environ.get("GEMINI_DISPATCH_ALLOW_SKIP_PERMISSIONS") == "1",
        help="Allow callers to request --dangerously-skip-permissions",
    )
    parser.add_argument(
        "--discord-webhook",
        default=None,
        help="Optional Discord webhook URL for per-task status notifications",
    )
    parser.add_argument(
        "--no-remote-control",
        action="store_true",
        default=os.environ.get("GEMINI_DISPATCH_REMOTE_CONTROL") == "0",
        help="Disable passing --remote-control to agy on dispatched jobs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ts_ip = detect_tailscale_ip()
    if args.host == "auto":
        bind_host = ts_ip or "127.0.0.1"
    else:
        bind_host = args.host

    if args.db != ":memory:":
        Path(args.db).parent.mkdir(parents=True, exist_ok=True)

    webhook_url = load_discord_webhook_url(args.discord_webhook)
    discord_reporter = DiscordReporter(webhook_url) if webhook_url else None

    store = JobStore(args.db)
    executor = TaskExecutor(
        store=store,
        agy_bin=args.agy_bin,
        allow_skip_permissions=args.allow_skip_permissions,
        discord_reporter=discord_reporter,
        remote_control=not args.no_remote_control,
    )
    handler = make_handler(
        executor=executor,
        store=store,
        auth_token=args.token,
        tailscale_ip=ts_ip,
    )
    server = ThreadingHTTPServer((bind_host, args.port), handler)
    print(
        f"Gemini Dispatch Worker v{VERSION} listening on http://{bind_host}:{args.port} "
        f"(tailscale_ip={ts_ip or 'not detected'})",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down worker...", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
