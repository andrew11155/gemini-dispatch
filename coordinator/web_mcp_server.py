#!/usr/bin/env python3
"""Web-facing OAuth 2.1 + Streamable HTTP MCP server for Gemini Dispatch.

Binds to 127.0.0.1:8766 by default (intended to sit behind Tailscale Funnel or
an HTTPS reverse proxy) and delegates MCP tool handling to DispatchCoordinator
and MCPProtocol from coordinator/mcp_server.py.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import hashlib
import hmac
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

COORDINATOR_DIR = Path(__file__).resolve().parent
if str(COORDINATOR_DIR) not in sys.path:
    sys.path.insert(0, str(COORDINATOR_DIR))

from mcp_server import (  # noqa: E402
    DispatchCoordinator,
    MCPProtocol,
    SERVER_NAME,
    SERVER_VERSION,
    get_tailscale_status,
)

DEFAULT_DATA_DIR = Path.home() / ".gemini-dispatch"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-03-26")
SCOPES_SUPPORTED = ["dispatch", "mcp"]

AUTH_CODE_TTL_SECONDS = 5 * 60
PENDING_TXN_TTL_SECONDS = 10 * 60
ACCESS_TOKEN_TTL_SECONDS = 60 * 60
DEFAULT_REFRESH_TOKEN_TTL_DAYS = 90

RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_FAILURES = 5
MAX_TXN_FAILURES = 5

PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_]{43,128}$")
HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

DEFAULT_ALLOWED_REDIRECT_HOSTS = frozenset(
    {
        "oauth-redirect.googleusercontent.com",
        "oauth-redirect-sandbox.googleusercontent.com",
        "gemini.google.com",
    }
)


def detect_tailscale_base_url() -> str | None:
    """Detect this node's HTTPS Tailscale MagicDNS base URL if available."""
    ts = get_tailscale_status()
    if not ts or not isinstance(ts.get("Self"), dict):
        return None
    dns_name = (ts["Self"].get("DNSName") or "").strip().rstrip(".")
    if dns_name:
        return f"https://{dns_name}"
    return None


def normalize_prefix(prefix: str | None) -> str:
    """Normalize an optional URL path prefix ('' or '/subpath' without trailing slash)."""
    if not prefix:
        return ""
    cleaned = "/" + prefix.strip().strip("/")
    return "" if cleaned == "/" else cleaned


def _atomic_write_secret(path: Path, content: bytes) -> None:
    """Atomically write a secret file with strict 0o600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(content)
            written = 0
            while written < len(content):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)
        os.chmod(str(tmp_path), 0o600)
        os.replace(str(tmp_path), str(path))
        os.chmod(str(path), 0o600)
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def load_or_create_admin_secret(data_dir: Path) -> str:
    """Load or generate the admin passphrase in web_admin_secret (0o600)."""
    path = data_dir / "web_admin_secret"
    if path.is_file():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            os.chmod(str(path), 0o600)
            return existing
    secret = secrets.token_urlsafe(24)
    _atomic_write_secret(path, (secret + "\n").encode("utf-8"))
    return secret


def load_or_create_hmac_secret(data_dir: Path) -> bytes:
    """Load or generate a 32-byte HMAC signing key in oauth_hmac_secret (0o600)."""
    path = data_dir / "oauth_hmac_secret"
    if path.is_file():
        raw = path.read_bytes()
        os.chmod(str(path), 0o600)
        text = raw.decode("utf-8", errors="ignore").strip()
        if len(text) == 64:
            try:
                decoded = bytes.fromhex(text)
                if len(decoded) == 32:
                    return decoded
            except ValueError:
                pass
        if len(raw) == 32:
            return raw
    secret = secrets.token_bytes(32)
    _atomic_write_secret(path, (secret.hex() + "\n").encode("ascii"))
    return secret


def is_allowed_redirect_uri(
    uri: str, extra_hosts: frozenset[str] = frozenset()
) -> bool:
    """Validate DCR redirect_uri against the Google/Gemini + configured allowlist."""
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        return False
    try:
        parsed = urlparse(uri)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.fragment:
        return False
    if parsed.port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in DEFAULT_ALLOWED_REDIRECT_HOSTS or host in extra_hosts:
        return True
    if host.endswith(".googleusercontent.com"):
        prefix = host[: -len(".googleusercontent.com")]
        labels = prefix.split(".")
        return bool(labels) and all(HOST_LABEL_RE.match(lbl) for lbl in labels)
    return False


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    padding = (-len(text)) % 4
    return base64.urlsafe_b64decode(text + ("=" * padding))


def _ensure_single_iss(url: str, issuer: str) -> str:
    """Attach RFC 9207 `iss` query param exactly once."""
    parsed = urlparse(url)
    params = [
        (k, v)
        for k, vs in parse_qs(parsed.query, keep_blank_values=True).items()
        for v in vs
        if k != "iss"
    ]
    params.append(("iss", issuer))
    return urlunparse(parsed._replace(query=urlencode(params)))


def _append_query_params(url: str, extra: dict[str, str | None]) -> str:
    parsed = urlparse(url)
    params = [
        (k, v)
        for k, vs in parse_qs(parsed.query, keep_blank_values=True).items()
        for v in vs
        if k not in extra
    ]
    for k, v in extra.items():
        if v is not None:
            params.append((k, v))
    return urlunparse(parsed._replace(query=urlencode(params)))


def _accepts_sse_preferred(accept_header: str) -> bool:
    """Determine whether POST /mcp should respond with text/event-stream."""
    if not accept_header:
        return False
    lower = accept_header.lower()
    if "text/event-stream" not in lower:
        return False
    if "application/json" not in lower:
        return True

    def _q_for(media_type: str) -> float:
        for part in lower.split(","):
            segs = [s.strip() for s in part.split(";")]
            if segs[0] == media_type:
                for seg in segs[1:]:
                    if seg.startswith("q="):
                        try:
                            return float(seg[2:])
                        except ValueError:
                            return 1.0
                return 1.0
        return 0.0

    return _q_for("text/event-stream") > _q_for("application/json")


def _render_consent_html(
    client_name: str,
    redirect_uri: str,
    scopes: list[str],
    txn_id: str,
    consent_action: str,
    error_message: str | None = None,
) -> str:
    """Render the OAuth consent page without ever pre-filling the passphrase."""
    parsed = urlparse(redirect_uri)
    safe_domain = html.escape(parsed.netloc or redirect_uri)
    safe_client = html.escape(client_name or "MCP Client")
    safe_scopes = html.escape(" ".join(scopes) if scopes else "dispatch mcp")
    safe_txn = html.escape(txn_id)
    safe_action = html.escape(consent_action)
    error_block = ""
    if error_message:
        error_block = (
            f'<div class="error" role="alert">{html.escape(error_message)}</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Authorize Gemini Dispatch MCP</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #0f172a;
    --card: #1e293b;
    --text: #f8fafc;
    --muted: #94a3b8;
    --border: #334155;
    --accent: #38bdf8;
    --accent-hover: #0ea5e9;
    --danger: #f87171;
    --danger-bg: rgba(248, 113, 113, 0.12);
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --bg: #f1f5f9;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #475569;
      --border: #cbd5e1;
      --accent: #0284c7;
      --accent-hover: #0369a1;
      --danger: #dc2626;
      --danger-bg: #fef2f2;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
  }}
  .card {{
    width: 100%;
    max-width: 440px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 28px;
    box-shadow: 0 12px 30px rgba(0, 0, 0, 0.2);
  }}
  h1 {{ margin: 0 0 8px; font-size: 21px; }}
  p {{ margin: 0 0 16px; color: var(--muted); font-size: 14px; line-height: 1.5; }}
  .meta {{
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    margin-bottom: 18px;
    font-size: 13px;
  }}
  .meta div {{ margin: 4px 0; }}
  .meta strong {{ color: var(--text); }}
  .error {{
    background: var(--danger-bg);
    border: 1px solid var(--danger);
    color: var(--danger);
    border-radius: 8px;
    padding: 10px 12px;
    margin-bottom: 16px;
    font-size: 13px;
  }}
  label {{ display: block; font-size: 13px; font-weight: 600; margin-bottom: 6px; }}
  input[type="password"] {{
    width: 100%;
    padding: 11px 12px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: transparent;
    color: var(--text);
    font-size: 15px;
  }}
  .actions {{
    display: flex;
    gap: 10px;
    margin-top: 20px;
  }}
  button {{
    flex: 1;
    padding: 11px 16px;
    border-radius: 8px;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
  }}
  .btn-deny {{
    background: transparent;
    border: 1px solid var(--border);
    color: var(--text);
  }}
  .btn-approve {{
    background: var(--accent);
    border: none;
    color: #fff;
  }}
  .btn-approve:hover {{ background: var(--accent-hover); }}
</style>
</head>
<body>
  <div class="card">
    <h1>Gemini Dispatch MCP</h1>
    <p>An application is requesting permission to dispatch tasks across your Tailscale nodes.</p>
    {error_block}
    <div class="meta">
      <div><strong>Client:</strong> {safe_client}</div>
      <div><strong>Redirect host:</strong> {safe_domain}</div>
      <div><strong>Scopes:</strong> {safe_scopes}</div>
    </div>
    <form method="POST" action="{safe_action}">
      <input type="hidden" name="txn_id" value="{safe_txn}">
      <label for="passphrase">Admin Passphrase</label>
      <input type="password" id="passphrase" name="passphrase" value="" autocomplete="off" required autofocus placeholder="Enter web_admin_secret">
      <div class="actions">
        <button type="submit" name="action" value="deny" class="btn-deny" formnovalidate>Deny</button>
        <button type="submit" name="action" value="approve" class="btn-approve">Authorize</button>
      </div>
    </form>
  </div>
</body>
</html>
"""


def _render_error_html(title: str, detail: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(title)}</title>
<style>
  body {{
    font-family: system-ui, sans-serif;
    background: #0f172a;
    color: #f8fafc;
    display: flex;
    align-items: center;
    justify-content: center;
    min-height: 100vh;
    margin: 0;
    padding: 24px;
  }}
  .card {{
    max-width: 440px;
    width: 100%;
    background: #1e293b;
    border: 1px solid #334155;
    border-radius: 12px;
    padding: 24px;
  }}
  h1 {{ margin: 0 0 10px; font-size: 20px; color: #f87171; }}
  p {{ margin: 0; color: #cbd5e1; font-size: 14px; line-height: 1.5; }}
</style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(detail)}</p>
  </div>
</body>
</html>
"""


class OAuthState:
    """Thread-safe OAuth 2.1 state, client registry, and HMAC token issuer."""

    def __init__(
        self,
        data_dir: Path,
        base_url: str,
        prefix: str = "",
        extra_redirect_hosts: frozenset[str] = frozenset(),
        refresh_token_ttl_seconds: int = DEFAULT_REFRESH_TOKEN_TTL_DAYS * 24 * 60 * 60,
    ) -> None:
        self.data_dir = data_dir
        self.base_url = base_url.rstrip("/")
        self.prefix = normalize_prefix(prefix)
        self.extra_redirect_hosts = extra_redirect_hosts
        self.refresh_token_ttl_seconds = max(60, int(refresh_token_ttl_seconds))

        self.issuer = f"{self.base_url}{self.prefix}" if self.prefix else self.base_url
        self.resource = f"{self.issuer}/mcp"
        self.resource_metadata_url = (
            f"{self.base_url}/.well-known/oauth-protected-resource{self.prefix}/mcp"
        )

        self._lock = threading.Lock()
        self.admin_secret = load_or_create_admin_secret(data_dir)
        self.hmac_secret = load_or_create_hmac_secret(data_dir)
        self.clients_path = data_dir / "oauth_clients.json"
        self.clients: dict[str, dict[str, Any]] = self._load_clients()
        self.pending_txns: dict[str, dict[str, Any]] = {}
        self.auth_codes: dict[str, dict[str, Any]] = {}
        self.failed_attempts_by_ip: dict[str, list[float]] = {}
        self.revoked_jtis: dict[str, float] = {}
        self.sessions: dict[str, float] = {}

    def _load_clients(self) -> dict[str, dict[str, Any]]:
        if not self.clients_path.is_file():
            return {}
        try:
            data = json.loads(self.clients_path.read_text(encoding="utf-8"))
            os.chmod(str(self.clients_path), 0o600)
            if isinstance(data, dict):
                return {
                    str(k): v for k, v in data.items() if isinstance(v, dict)
                }
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save_clients_locked(self) -> None:
        payload = json.dumps(self.clients, indent=2).encode("utf-8")
        _atomic_write_secret(self.clients_path, payload)

    def _prune_locked(self, now: float) -> None:
        expired_txns = [
            k for k, v in self.pending_txns.items() if v["expires_at"] <= now
        ]
        for k in expired_txns:
            del self.pending_txns[k]
        expired_codes = [
            k for k, v in self.auth_codes.items() if v["expires_at"] <= now
        ]
        for k in expired_codes:
            del self.auth_codes[k]
        expired_jtis = [k for k, exp in self.revoked_jtis.items() if exp <= now]
        for k in expired_jtis:
            del self.revoked_jtis[k]

    def is_redirect_allowed(self, uri: str) -> bool:
        return is_allowed_redirect_uri(uri, self.extra_redirect_hosts)

    def register_client(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        redirect_uris = body.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return HTTPStatus.BAD_REQUEST, {
                "error": "invalid_redirect_uri",
                "error_description": "redirect_uris must be a non-empty list.",
            }
        for uri in redirect_uris:
            if not self.is_redirect_allowed(uri):
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_redirect_uri",
                    "error_description": f"Redirect URI not permitted: {uri}",
                }

        auth_method = body.get("token_endpoint_auth_method")
        if auth_method is None:
            auth_method = "client_secret_basic"
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            return HTTPStatus.BAD_REQUEST, {
                "error": "invalid_client_metadata",
                "error_description": "Unsupported token_endpoint_auth_method.",
            }

        grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
        response_types = body.get("response_types") or ["code"]
        scope = body.get("scope") or " ".join(SCOPES_SUPPORTED)
        client_name = str(body.get("client_name") or "MCP Client")

        client_id = f"gd_client_{secrets.token_hex(16)}"
        now = int(time.time())
        record: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": now,
            "client_name": client_name,
            "redirect_uris": list(redirect_uris),
            "grant_types": list(grant_types),
            "response_types": list(response_types),
            "token_endpoint_auth_method": auth_method,
            "scope": str(scope),
        }
        if auth_method != "none":
            record["client_secret"] = secrets.token_urlsafe(32)
            record["client_secret_expires_at"] = 0

        with self._lock:
            self.clients[client_id] = record
            self._save_clients_locked()

        return HTTPStatus.CREATED, record

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            c = self.clients.get(client_id)
            return dict(c) if c else None

    def create_pending_txn(
        self,
        client_id: str,
        client_name: str,
        redirect_uri: str,
        state: str | None,
        scopes: list[str],
        code_challenge: str,
    ) -> str:
        txn_id = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self.pending_txns[txn_id] = {
                "client_id": client_id,
                "client_name": client_name,
                "redirect_uri": redirect_uri,
                "state": state,
                "scopes": scopes,
                "code_challenge": code_challenge,
                "failures": 0,
                "expires_at": now + PENDING_TXN_TTL_SECONDS,
            }
        return txn_id

    def get_pending_txn(self, txn_id: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            txn = self.pending_txns.get(txn_id)
            return dict(txn) if txn else None

    def deny_txn(self, txn_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self.pending_txns.pop(txn_id, None)

    def verify_consent(
        self, txn_id: str, passphrase: str, client_ip: str
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        """Verify passphrase with constant-time compare and per-IP/txn rate limits.

        Returns (status, txn_or_auth, auth_code) where status is one of:
        'rate_limited', 'invalid_txn', 'forbidden', 'ok'.
        """
        now = time.time()
        cutoff = now - RATE_LIMIT_WINDOW_SECONDS
        with self._lock:
            self._prune_locked(now)
            recent = [
                ts for ts in self.failed_attempts_by_ip.get(client_ip, []) if ts > cutoff
            ]
            if len(recent) >= RATE_LIMIT_MAX_FAILURES:
                self.failed_attempts_by_ip[client_ip] = recent
                return "rate_limited", None, None

            txn = self.pending_txns.get(txn_id)
            if not txn:
                return "invalid_txn", None, None

            candidate = passphrase.strip()
            valid = bool(candidate) and hmac.compare_digest(
                candidate.encode("utf-8"), self.admin_secret.encode("utf-8")
            )
            if not valid:
                recent.append(now)
                self.failed_attempts_by_ip[client_ip] = recent
                txn["failures"] = txn.get("failures", 0) + 1
                if txn["failures"] >= MAX_TXN_FAILURES:
                    self.pending_txns.pop(txn_id, None)
                return "forbidden", dict(txn), None

            self.failed_attempts_by_ip.pop(client_ip, None)
            txn_data = self.pending_txns.pop(txn_id)
            code = f"gd_code_{secrets.token_urlsafe(32)}"
            self.auth_codes[code] = {
                "client_id": txn_data["client_id"],
                "redirect_uri": txn_data["redirect_uri"],
                "scopes": txn_data["scopes"],
                "code_challenge": txn_data["code_challenge"],
                "expires_at": now + AUTH_CODE_TTL_SECONDS,
            }
            return "ok", txn_data, code

    def sign_token(
        self,
        token_type: str,
        client_id: str,
        scopes: list[str],
        ttl_seconds: int,
    ) -> str:
        now = int(time.time())
        payload = {
            "iss": self.issuer,
            "sub": "admin",
            "aud": self.resource,
            "client_id": client_id,
            "scope": " ".join(scopes) if scopes else "dispatch mcp",
            "type": token_type,
            "iat": now,
            "exp": now + ttl_seconds,
            "jti": secrets.token_hex(16),
        }
        payload_b64 = _b64u_encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        sig = hmac.new(
            self.hmac_secret, payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        return f"{payload_b64}.{_b64u_encode(sig)}"

    def verify_token(
        self, token: str, expected_type: str = "access"
    ) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig_b64 = parts
        expected_sig = hmac.new(
            self.hmac_secret, payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        try:
            provided_sig = _b64u_decode(sig_b64)
        except (binascii.Error, ValueError):
            return None
        if not hmac.compare_digest(provided_sig, expected_sig):
            return None
        try:
            payload = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("type") != expected_type:
            return None
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)) or exp <= time.time():
            return None
        jti = payload.get("jti")
        with self._lock:
            if jti and jti in self.revoked_jtis:
                return None
        return payload

    def revoke_token(self, token: str) -> None:
        for ttype in ("access", "refresh"):
            payload = self.verify_token(token, expected_type=ttype)
            if payload and payload.get("jti"):
                with self._lock:
                    self.revoked_jtis[str(payload["jti"])] = float(payload["exp"])
                return

    def _authenticate_client(
        self,
        client_id: str | None,
        client_secret: str | None,
        basic_auth_header: str | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Resolve and authenticate OAuth client for /token."""
        if basic_auth_header and basic_auth_header.lower().startswith("basic "):
            try:
                raw = base64.b64decode(basic_auth_header[6:].strip()).decode("utf-8")
                if ":" in raw:
                    b_id, b_sec = raw.split(":", 1)
                    if not client_id:
                        client_id = b_id
                    if not client_secret:
                        client_secret = b_sec
            except (binascii.Error, UnicodeDecodeError):
                return None, "Invalid Basic authentication header."

        if not client_id:
            return None, "client_id is required."

        client = self.get_client(client_id)
        if not client:
            return None, "Unknown client_id."

        method = client.get("token_endpoint_auth_method", "none")
        stored_secret = client.get("client_secret")
        if method != "none" and stored_secret:
            if not client_secret or not hmac.compare_digest(
                str(client_secret).encode("utf-8"),
                str(stored_secret).encode("utf-8"),
            ):
                return None, "Invalid client_secret."
        return client, None

    def exchange_token(
        self, form: dict[str, str], auth_header: str | None
    ) -> tuple[int, dict[str, Any]]:
        grant_type = form.get("grant_type")
        client, auth_err = self._authenticate_client(
            form.get("client_id"), form.get("client_secret"), auth_header
        )
        if auth_err or not client:
            return HTTPStatus.UNAUTHORIZED, {
                "error": "invalid_client",
                "error_description": auth_err or "Client authentication failed.",
            }

        if grant_type == "authorization_code":
            code = form.get("code", "")
            redirect_uri = form.get("redirect_uri", "")
            code_verifier = form.get("code_verifier", "")
            if not code or not redirect_uri or not code_verifier:
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_request",
                    "error_description": "code, redirect_uri, and code_verifier are required.",
                }
            if not PKCE_VERIFIER_RE.match(code_verifier):
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_grant",
                    "error_description": "Invalid PKCE code_verifier format.",
                }

            now = time.time()
            with self._lock:
                self._prune_locked(now)
                code_data = self.auth_codes.pop(code, None)

            if not code_data or code_data["expires_at"] <= now:
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_grant",
                    "error_description": "Authorization code is invalid or expired.",
                }
            if code_data["client_id"] != client["client_id"]:
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_grant",
                    "error_description": "Authorization code was issued to another client.",
                }
            if code_data["redirect_uri"] != redirect_uri:
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_grant",
                    "error_description": "redirect_uri mismatch.",
                }

            computed_challenge = _b64u_encode(
                hashlib.sha256(code_verifier.encode("ascii")).digest()
            )
            if not hmac.compare_digest(
                computed_challenge, code_data["code_challenge"]
            ):
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_grant",
                    "error_description": "PKCE verification failed.",
                }

            scopes = code_data.get("scopes") or SCOPES_SUPPORTED
            return self._issue_token_pair(client["client_id"], scopes)

        if grant_type == "refresh_token":
            refresh_token = form.get("refresh_token", "")
            payload = self.verify_token(refresh_token, expected_type="refresh")
            if not payload:
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_grant",
                    "error_description": "Refresh token is invalid or expired.",
                }
            if payload.get("client_id") != client["client_id"]:
                return HTTPStatus.BAD_REQUEST, {
                    "error": "invalid_grant",
                    "error_description": "Refresh token belongs to another client.",
                }
            # Issue a fresh token pair without invalidating the previous refresh
            # token until expiry or explicit /revoke, preventing dropped or raced
            # refresh requests from breaking the OAuth connection.
            scopes = str(payload.get("scope", "")).split() or SCOPES_SUPPORTED
            return self._issue_token_pair(client["client_id"], scopes)

        return HTTPStatus.BAD_REQUEST, {
            "error": "unsupported_grant_type",
            "error_description": f"Unsupported grant_type: {grant_type}",
        }

    def _issue_token_pair(
        self, client_id: str, scopes: list[str]
    ) -> tuple[int, dict[str, Any]]:
        access_token = self.sign_token(
            "access", client_id, scopes, ACCESS_TOKEN_TTL_SECONDS
        )
        refresh_token = self.sign_token(
            "refresh", client_id, scopes, self.refresh_token_ttl_seconds
        )
        return HTTPStatus.OK, {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            "refresh_token": refresh_token,
            "scope": " ".join(scopes),
        }

    def create_session(self) -> str:
        sid = secrets.token_hex(16)
        with self._lock:
            self.sessions[sid] = time.time()
        return sid


def create_server(
    host: str,
    port: int,
    oauth: OAuthState,
    protocol: MCPProtocol,
) -> ThreadingHTTPServer:
    """Build ThreadingHTTPServer for OAuth 2.1 + Streamable HTTP MCP."""
    prefix = oauth.prefix
    mcp_path = f"{prefix}/mcp"
    health_path = f"{prefix}/health"
    authorize_path = f"{prefix}/authorize"
    consent_path = f"{prefix}/consent"
    register_path = f"{prefix}/register"
    token_path = f"{prefix}/token"
    revoke_path = f"{prefix}/revoke"

    protected_resource_paths = {
        "/.well-known/oauth-protected-resource",
        f"/.well-known/oauth-protected-resource{mcp_path}",
    }
    if prefix:
        protected_resource_paths.update(
            {
                f"/.well-known/oauth-protected-resource{prefix}",
                f"{prefix}/.well-known/oauth-protected-resource",
            }
        )

    auth_server_paths = {
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
    }
    if prefix:
        auth_server_paths.update(
            {
                f"{prefix}/.well-known/oauth-authorization-server",
                f"/.well-known/oauth-authorization-server{prefix}",
                f"/.well-known/oauth-authorization-server{mcp_path}",
                f"{prefix}/.well-known/openid-configuration",
                f"/.well-known/openid-configuration{prefix}",
                f"/.well-known/openid-configuration{mcp_path}",
            }
        )

    csp_extra_hosts = " ".join(
        f"https://{h}" for h in sorted(oauth.extra_redirect_hosts)
    )
    csp_header = (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self' https://oauth-redirect.googleusercontent.com "
        "https://oauth-redirect-sandbox.googleusercontent.com "
        "https://gemini.google.com https://*.googleusercontent.com"
        + (f" {csp_extra_hosts}" if csp_extra_hosts else "")
    )

    class DispatchWebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            if os.environ.get("GEMINI_DISPATCH_DEBUG"):
                super().log_message(format, *args)

        def _client_ip(self) -> str:
            xff = self.headers.get("X-Forwarded-For", "").strip()
            if xff:
                return xff.split(",", 1)[0].strip()
            return self.client_address[0]

        def _send_cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header(
                "Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS"
            )
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, Accept, Mcp-Protocol-Version, Mcp-Session-Id",
            )
            self.send_header(
                "Access-Control-Expose-Headers",
                "Mcp-Session-Id, Mcp-Protocol-Version, WWW-Authenticate",
            )
            self.send_header("Access-Control-Max-Age", "86400")

        def _send_json(
            self,
            status: int,
            data: Any,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(
            self,
            status: int,
            body_html: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = body_html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", csp_header)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_redirect(self, location: str, status: int = HTTPStatus.FOUND) -> None:
            self.send_response(status)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_unauthorized(self) -> None:
            body = json.dumps(
                {
                    "error": "unauthorized",
                    "error_description": "Missing or invalid Bearer access token.",
                }
            ).encode("utf-8")
            self.close_connection = True
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self._send_cors_headers()
            self.send_header(
                "WWW-Authenticate",
                f'Bearer resource_metadata="{oauth.resource_metadata_url}"',
            )
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _require_bearer_auth(self) -> dict[str, Any] | None:
            auth = self.headers.get("Authorization", "")
            if not auth.lower().startswith("bearer "):
                self._send_unauthorized()
                return None
            token = auth[7:].strip()
            claims = oauth.verify_token(token, expected_type="access")
            if not claims:
                self._send_unauthorized()
                return None
            return claims

        def _read_body(self, max_bytes: int = 4 * 1024 * 1024) -> bytes:
            te = self.headers.get("Transfer-Encoding", "").lower()
            if "chunked" in te:
                chunks: list[bytes] = []
                total = 0
                while True:
                    size_line = self.rfile.readline().strip()
                    if not size_line:
                        break
                    chunk_size = int(size_line.split(b";", 1)[0], 16)
                    if chunk_size == 0:
                        self.rfile.readline()
                        break
                    total += chunk_size
                    if total > max_bytes:
                        raise ValueError("Request body too large")
                    chunks.append(self.rfile.read(chunk_size))
                    self.rfile.readline()
                return b"".join(chunks)
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > max_bytes:
                raise ValueError("Invalid Content-Length")
            return self.rfile.read(length) if length > 0 else b""

        def _auth_server_metadata(self) -> dict[str, Any]:
            return {
                "issuer": oauth.issuer,
                "authorization_endpoint": f"{oauth.issuer}/authorize",
                "token_endpoint": f"{oauth.issuer}/token",
                "registration_endpoint": f"{oauth.issuer}/register",
                "revocation_endpoint": f"{oauth.issuer}/revoke",
                "scopes_supported": SCOPES_SUPPORTED,
                "response_types_supported": ["code"],
                "response_modes_supported": ["query"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": [
                    "none",
                    "client_secret_post",
                    "client_secret_basic",
                ],
                "revocation_endpoint_auth_methods_supported": [
                    "none",
                    "client_secret_post",
                    "client_secret_basic",
                ],
                "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": True,
            }

        def _protected_resource_metadata(self) -> dict[str, Any]:
            return {
                "resource": oauth.resource,
                "authorization_servers": [oauth.issuer],
                "scopes_supported": SCOPES_SUPPORTED,
                "bearer_methods_supported": ["header"],
            }

        def _handle_jsonrpc_message(
            self, msg: dict[str, Any]
        ) -> tuple[dict[str, Any] | None, bool]:
            is_init = msg.get("method") == "initialize" and msg.get("id") is not None
            resp = protocol.handle_message(msg)
            if resp is not None and is_init and isinstance(resp.get("result"), dict):
                params = msg.get("params") or {}
                req_ver = (
                    params.get("protocolVersion") if isinstance(params, dict) else None
                )
                negotiated = (
                    req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else "2025-11-25"
                )
                resp["result"]["protocolVersion"] = negotiated
            return resp, is_init

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in (health_path, "/health"):
                self.send_response(HTTPStatus.OK)
                self._send_cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path in (health_path, "/health"):
                self._send_json(
                    HTTPStatus.OK,
                    {"status": "ok", "server": SERVER_NAME, "version": SERVER_VERSION},
                )
                return

            if path in protected_resource_paths:
                self._send_json(
                    HTTPStatus.OK,
                    self._protected_resource_metadata(),
                    {"Cache-Control": "public, max-age=3600"},
                )
                return

            if path in auth_server_paths:
                self._send_json(
                    HTTPStatus.OK,
                    self._auth_server_metadata(),
                    {"Cache-Control": "public, max-age=3600"},
                )
                return

            if path == authorize_path:
                self._handle_authorize(parsed.query)
                return

            if path == consent_path:
                self._handle_consent_get(parsed.query)
                return

            if path == mcp_path:
                self._handle_mcp_get()
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == register_path:
                self._handle_register()
                return

            if path == consent_path:
                self._handle_consent_post()
                return

            if path == token_path:
                self._handle_token()
                return

            if path == revoke_path:
                self._handle_revoke()
                return

            if path == mcp_path:
                self._handle_mcp_post()
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != mcp_path:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            if not self._require_bearer_auth():
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _handle_register(self) -> None:
            try:
                raw = self._read_body()
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "invalid_request", "error_description": "Invalid JSON."},
                )
                return
            if not isinstance(body, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": "invalid_request",
                        "error_description": "Request body must be a JSON object.",
                    },
                )
                return
            status, result = oauth.register_client(body)
            if status >= 400:
                print(
                    f"[OAuth /register] HTTP {status}: {result.get('error')} - {result.get('error_description')}",
                    file=sys.stderr,
                    flush=True,
                )
            self._send_json(status, result)

        def _handle_authorize(self, raw_query: str) -> None:
            qs = parse_qs(raw_query, keep_blank_values=True)
            first = lambda k: (qs.get(k) or [None])[0]

            client_id = first("client_id")
            redirect_uri = first("redirect_uri")
            response_type = first("response_type")
            state = first("state")
            scope_raw = first("scope")
            code_challenge = first("code_challenge")
            code_challenge_method = first("code_challenge_method")

            if not client_id:
                self._send_html(
                    HTTPStatus.BAD_REQUEST,
                    _render_error_html("Invalid Request", "Missing client_id."),
                )
                return

            client = oauth.get_client(client_id)
            if not client:
                self._send_html(
                    HTTPStatus.BAD_REQUEST,
                    _render_error_html("Unknown Client", "Client is not registered."),
                )
                return

            registered_uris: list[str] = client.get("redirect_uris") or []
            if not redirect_uri:
                if len(registered_uris) == 1:
                    redirect_uri = registered_uris[0]
                else:
                    self._send_html(
                        HTTPStatus.BAD_REQUEST,
                        _render_error_html("Invalid Request", "Missing redirect_uri."),
                    )
                    return

            if redirect_uri not in registered_uris or not oauth.is_redirect_allowed(
                redirect_uri
            ):
                self._send_html(
                    HTTPStatus.BAD_REQUEST,
                    _render_error_html(
                        "Invalid Redirect URI",
                        "redirect_uri does not match registered URIs.",
                    ),
                )
                return

            def _error_redirect(err: str, desc: str) -> None:
                target = _append_query_params(
                    redirect_uri,
                    {
                        "error": err,
                        "error_description": desc,
                        "state": state,
                    },
                )
                self._send_redirect(_ensure_single_iss(target, oauth.issuer))

            if response_type != "code":
                _error_redirect(
                    "unsupported_response_type", "Only response_type=code is supported."
                )
                return

            if (
                code_challenge_method != "S256"
                or not code_challenge
                or not PKCE_CHALLENGE_RE.match(code_challenge)
            ):
                _error_redirect(
                    "invalid_request",
                    "PKCE with code_challenge_method=S256 is required.",
                )
                return

            scopes = (
                [s for s in scope_raw.split() if s in SCOPES_SUPPORTED]
                if scope_raw
                else list(SCOPES_SUPPORTED)
            )
            if not scopes:
                scopes = list(SCOPES_SUPPORTED)

            txn_id = oauth.create_pending_txn(
                client_id=client_id,
                client_name=client.get("client_name", client_id),
                redirect_uri=redirect_uri,
                state=state,
                scopes=scopes,
                code_challenge=code_challenge,
            )
            self._send_redirect(f"{consent_path}?{urlencode({'txn_id': txn_id})}")

        def _handle_consent_get(self, raw_query: str) -> None:
            qs = parse_qs(raw_query, keep_blank_values=True)
            txn_id = (qs.get("txn_id") or [""])[0]
            if not txn_id:
                self._send_html(
                    HTTPStatus.BAD_REQUEST,
                    _render_error_html("Invalid Request", "Missing txn_id."),
                )
                return
            txn = oauth.get_pending_txn(txn_id)
            if not txn:
                self._send_html(
                    HTTPStatus.BAD_REQUEST,
                    _render_error_html(
                        "Session Expired",
                        "Authorization request expired or not found. Please start again.",
                    ),
                )
                return
            self._send_html(
                HTTPStatus.OK,
                _render_consent_html(
                    client_name=txn.get("client_name", txn["client_id"]),
                    redirect_uri=txn["redirect_uri"],
                    scopes=txn.get("scopes", SCOPES_SUPPORTED),
                    txn_id=txn_id,
                    consent_action=consent_path,
                ),
            )

        def _handle_consent_post(self) -> None:
            try:
                raw = self._read_body(max_bytes=64 * 1024)
            except ValueError:
                self._send_html(
                    HTTPStatus.BAD_REQUEST,
                    _render_error_html("Invalid Request", "Malformed request body."),
                )
                return

            ctype = self.headers.get("Content-Type", "").lower()
            if "application/json" in ctype:
                try:
                    data = json.loads(raw.decode("utf-8"))
                    form = {
                        str(k): str(v)
                        for k, v in (data.items() if isinstance(data, dict) else [])
                    }
                except (UnicodeDecodeError, json.JSONDecodeError):
                    form = {}
            else:
                parsed = parse_qs(
                    raw.decode("utf-8", errors="replace"), keep_blank_values=True
                )
                form = {k: vs[0] for k, vs in parsed.items() if vs}

            txn_id = form.get("txn_id", "")
            action = form.get("action", "approve")
            passphrase = form.get("passphrase", "")

            if not txn_id:
                self._send_html(
                    HTTPStatus.BAD_REQUEST,
                    _render_error_html("Invalid Request", "Missing txn_id."),
                )
                return

            if action == "deny":
                txn = oauth.deny_txn(txn_id)
                if not txn:
                    self._send_html(
                        HTTPStatus.BAD_REQUEST,
                        _render_error_html(
                            "Session Expired", "Authorization request not found."
                        ),
                    )
                    return
                target = _append_query_params(
                    txn["redirect_uri"],
                    {"error": "access_denied", "state": txn.get("state")},
                )
                self._send_redirect(
                    _ensure_single_iss(target, oauth.issuer),
                    status=HTTPStatus.SEE_OTHER,
                )
                return

            client_ip = self._client_ip()
            status, txn, code = oauth.verify_consent(txn_id, passphrase, client_ip)
            if status == "rate_limited":
                self._send_html(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    _render_error_html(
                        "Too Many Attempts",
                        "Too many failed passphrase attempts. Please wait 60 seconds and try again.",
                    ),
                    {"Retry-After": str(RATE_LIMIT_WINDOW_SECONDS)},
                )
                return
            if status == "invalid_txn" or not txn:
                self._send_html(
                    HTTPStatus.BAD_REQUEST,
                    _render_error_html(
                        "Session Expired",
                        "Authorization request expired or not found. Please start again.",
                    ),
                )
                return
            if status == "forbidden":
                still_active = oauth.get_pending_txn(txn_id) is not None
                if still_active:
                    body = _render_consent_html(
                        client_name=txn.get("client_name", txn["client_id"]),
                        redirect_uri=txn["redirect_uri"],
                        scopes=txn.get("scopes", SCOPES_SUPPORTED),
                        txn_id=txn_id,
                        consent_action=consent_path,
                        error_message="Invalid admin passphrase.",
                    )
                else:
                    body = _render_error_html(
                        "Authorization Failed",
                        "Too many invalid passphrase attempts for this authorization request.",
                    )
                self._send_html(HTTPStatus.FORBIDDEN, body)
                return

            assert code is not None
            target = _append_query_params(
                txn["redirect_uri"],
                {"code": code, "state": txn.get("state")},
            )
            self._send_redirect(
                _ensure_single_iss(target, oauth.issuer),
                status=HTTPStatus.SEE_OTHER,
            )

        def _handle_token(self) -> None:
            try:
                raw = self._read_body(max_bytes=64 * 1024)
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "invalid_request", "error_description": "Invalid body."},
                )
                return

            ctype = self.headers.get("Content-Type", "").lower()
            if "application/json" in ctype:
                try:
                    data = json.loads(raw.decode("utf-8"))
                    form = {
                        str(k): str(v)
                        for k, v in (data.items() if isinstance(data, dict) else [])
                    }
                except (UnicodeDecodeError, json.JSONDecodeError):
                    form = {}
            else:
                parsed = parse_qs(
                    raw.decode("utf-8", errors="replace"), keep_blank_values=True
                )
                form = {k: vs[0] for k, vs in parsed.items() if vs}

            status, payload = oauth.exchange_token(
                form, self.headers.get("Authorization")
            )
            if status >= 400:
                print(
                    f"[OAuth /token grant={form.get('grant_type')}] HTTP {status}: "
                    f"{payload.get('error')} - {payload.get('error_description')}",
                    file=sys.stderr,
                    flush=True,
                )
            self._send_json(
                status,
                payload,
                {"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

        def _handle_revoke(self) -> None:
            try:
                raw = self._read_body(max_bytes=64 * 1024)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})
                return
            parsed = parse_qs(
                raw.decode("utf-8", errors="replace"), keep_blank_values=True
            )
            token = (parsed.get("token") or [""])[0]
            if token:
                oauth.revoke_token(token)
            self._send_json(HTTPStatus.OK, {})

        def _handle_mcp_get(self) -> None:
            if not self._require_bearer_auth():
                return
            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    time.sleep(15)
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def _handle_mcp_post(self) -> None:
            if not self._require_bearer_auth():
                return

            try:
                raw = self._read_body()
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    MCPProtocol._err(None, -32600, "Invalid request body"),
                )
                return

            try:
                msg = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    MCPProtocol._err(None, -32700, f"Parse error: {exc}"),
                )
                return

            session_id = self.headers.get("Mcp-Session-Id")
            extra_headers: dict[str, str] = {}

            if isinstance(msg, list):
                if not msg:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        MCPProtocol._err(None, -32600, "Empty batch"),
                    )
                    return
                responses: list[dict[str, Any]] = []
                for item in msg:
                    if not isinstance(item, dict):
                        continue
                    r, is_init = self._handle_jsonrpc_message(item)
                    if is_init and not session_id:
                        session_id = oauth.create_session()
                    if r is not None:
                        responses.append(r)
                if not responses:
                    self.send_response(HTTPStatus.ACCEPTED)
                    self._send_cors_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload_obj: Any = responses
            elif isinstance(msg, dict):
                resp, is_init = self._handle_jsonrpc_message(msg)
                if is_init and not session_id:
                    session_id = oauth.create_session()
                if resp is None:
                    self.send_response(HTTPStatus.ACCEPTED)
                    self._send_cors_headers()
                    if session_id:
                        self.send_header("Mcp-Session-Id", session_id)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload_obj = resp
            else:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    MCPProtocol._err(None, -32600, "Invalid JSON-RPC payload"),
                )
                return

            if session_id:
                extra_headers["Mcp-Session-Id"] = session_id

            if _accepts_sse_preferred(self.headers.get("Accept", "")):
                sse_body = (
                    f"event: message\ndata: {json.dumps(payload_obj)}\n\n"
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self._send_cors_headers()
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(sse_body)))
                for k, v in extra_headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(sse_body)
                self.wfile.flush()
                return

            self._send_json(HTTPStatus.OK, payload_obj, extra_headers)

    class _Server(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return _Server((host, port), DispatchWebHandler)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Gemini Dispatch Web MCP Server (OAuth 2.1 + Streamable HTTP)"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument(
        "--base-url",
        default=os.environ.get("GEMINI_DISPATCH_BASE_URL"),
        help="Public HTTPS base URL (default: auto-detected from `tailscale status --json`)",
    )
    parser.add_argument(
        "--prefix",
        default=os.environ.get("GEMINI_DISPATCH_MCP_PREFIX", ""),
        help="Optional URL path prefix, e.g. '/dispatch' (default: '')",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("GEMINI_DISPATCH_DATA_DIR", str(DEFAULT_DATA_DIR)),
        help="Directory for OAuth secrets and client registry (default: ~/.gemini-dispatch)",
    )
    parser.add_argument("--nodes-file", default=None)
    parser.add_argument(
        "--allow-redirect-host",
        action="append",
        default=[],
        help="Additional allowed HTTPS OAuth redirect hostname (repeatable)",
    )
    parser.add_argument(
        "--refresh-token-ttl-days",
        type=int,
        default=int(
            os.environ.get(
                "GEMINI_DISPATCH_REFRESH_TTL_DAYS", str(DEFAULT_REFRESH_TOKEN_TTL_DAYS)
            )
        ),
        help=f"Refresh token lifetime in days (default: {DEFAULT_REFRESH_TOKEN_TTL_DAYS})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base_url = (
        args.base_url
        or detect_tailscale_base_url()
        or f"http://{args.host}:{args.port}"
    )
    env_hosts = [
        h.strip().lower()
        for h in os.environ.get("GEMINI_DISPATCH_ALLOWED_REDIRECT_HOSTS", "").split(",")
        if h.strip()
    ]
    extra_hosts = frozenset(
        [*env_hosts, *(h.strip().lower() for h in args.allow_redirect_host if h.strip())]
    )

    data_dir = Path(args.data_dir)
    oauth = OAuthState(
        data_dir=data_dir,
        base_url=base_url,
        prefix=args.prefix,
        extra_redirect_hosts=extra_hosts,
        refresh_token_ttl_seconds=args.refresh_token_ttl_days * 24 * 60 * 60,
    )
    coordinator = DispatchCoordinator(nodes_file=args.nodes_file)
    protocol = MCPProtocol(coordinator)
    server = create_server(args.host, args.port, oauth, protocol)
    print(
        f"Gemini Dispatch Web MCP listening on http://{args.host}:{args.port} "
        f"(public: {oauth.resource}, secret: {data_dir / 'web_admin_secret'})",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
