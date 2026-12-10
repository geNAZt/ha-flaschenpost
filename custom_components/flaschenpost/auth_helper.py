"""One-time HTTP callback and local browser helper for Cloudflare login recovery."""

from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .api import (
    FlaschenpostApiClient,
    FlaschenpostAuthError,
    FlaschenpostCloudflareError,
    FlaschenpostError,
)
from .const import (
    AUTH_STORAGE_KEY_PREFIX,
    AUTH_STORAGE_VERSION,
    CONF_EMAIL,
    CONF_PASSWORD,
    DOMAIN,
    FLASCHENPOST_LOGIN_URL,
)
from .coordinator import async_clear_cloudflare_repair_issue

_LOGGER = logging.getLogger(__name__)

AUTH_HELPER_PATH = "/api/flaschenpost/auth_helper/{token}"
AUTH_CALLBACK_PATH = "/api/flaschenpost/auth_callback/{token}"
AUTH_CALLBACK_TTL_SECONDS = 15 * 60
MAX_CALLBACK_ATTEMPTS = 5
_SESSIONS_KEY = f"{DOMAIN}_auth_callbacks"
_VIEWS_REGISTERED_KEY = f"{DOMAIN}_auth_views_registered"


@dataclass
class AuthCallbackSession:
    """Short-lived one-time session linking a local browser helper to HA."""

    token: str
    mode: str  # "repair" | "config_flow"
    entry_id: str | None
    email: str
    expires_at: float
    failed_attempts: int = 0
    completed: bool = False
    captured_state: dict[str, Any] | None = None
    captured_account: dict[str, Any] | None = None

    def is_expired(self) -> bool:
        """Return True if this one-time session has expired."""
        return time.monotonic() >= self.expires_at


def _get_sessions(hass: HomeAssistant) -> dict[str, AuthCallbackSession]:
    """Return and prune the active callback session registry on hass.data."""
    sessions: dict[str, AuthCallbackSession] = hass.data.setdefault(_SESSIONS_KEY, {})
    now = time.monotonic()
    expired = [tok for tok, sess in sessions.items() if now >= sess.expires_at]
    for tok in expired:
        sessions.pop(tok, None)
    return sessions


def create_auth_callback_session(
    hass: HomeAssistant,
    *,
    mode: str,
    entry_id: str | None = None,
    email: str = "",
) -> AuthCallbackSession:
    """Create or reuse a short-lived one-time callback session."""
    sessions = _get_sessions(hass)
    now = time.monotonic()
    for sess in sessions.values():
        if (
            sess.mode == mode
            and sess.entry_id == entry_id
            and not sess.completed
            and sess.failed_attempts < MAX_CALLBACK_ATTEMPTS
            and sess.expires_at - now > 120
        ):
            if email:
                sess.email = email
            return sess

    token = secrets.token_urlsafe(32)
    sess = AuthCallbackSession(
        token=token,
        mode=mode,
        entry_id=entry_id,
        email=email,
        expires_at=now + AUTH_CALLBACK_TTL_SECONDS,
    )
    sessions[token] = sess
    return sess


def get_auth_callback_session(
    hass: HomeAssistant, token: str
) -> AuthCallbackSession | None:
    """Look up an active callback session by token."""
    if not token:
        return None
    return _get_sessions(hass).get(token)


def consume_auth_callback_session(
    hass: HomeAssistant, token: str
) -> AuthCallbackSession | None:
    """Remove and return a callback session by token."""
    if not token:
        return None
    return _get_sessions(hass).pop(token, None)


def resolve_ha_base_url(hass: HomeAssistant) -> str:
    """Resolve the Home Assistant base URL for building helper commands."""
    try:
        from homeassistant.helpers.network import get_url

        url = get_url(hass, allow_internal=True, allow_external=True)
        if url:
            return str(url).rstrip("/")
    except Exception:
        pass
    return "http://homeassistant.local:8123"


def build_auth_helper_command(
    hass: HomeAssistant, session: AuthCallbackSession
) -> tuple[str, str]:
    """Return `(helper_url, shell_command)` for a one-time callback session."""
    base_url = resolve_ha_base_url(hass)
    helper_url = f"{base_url}/api/flaschenpost/auth_helper/{session.token}"
    command = f'curl -sSL "{helper_url}" | python3 -'
    return helper_url, command


def _build_request_callback_url(request: web.Request, token: str) -> str:
    """Build callback URL matching the exact scheme/host used to fetch the helper."""
    proto = (
        request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
        or request.scheme
        or "http"
    )
    host = (
        request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        or request.host
    )
    return f"{proto}://{host}/api/flaschenpost/auth_callback/{token}"


async def _async_process_callback_payload(
    hass: HomeAssistant,
    session: AuthCallbackSession,
    payload: dict[str, Any] | str,
) -> dict[str, Any]:
    """Validate and apply captured auth data for a repair or config_flow session."""
    if session.mode == "repair":
        entry_id = session.entry_id or ""
        entry = (
            hass.config_entries.async_get_entry(entry_id)
            if getattr(hass, "config_entries", None)
            else None
        )
        if entry is None:
            raise FlaschenpostError("Flaschenpost config entry not found")

        domain_data = hass.data.get(DOMAIN)
        coord = domain_data.get(entry_id) if isinstance(domain_data, dict) else None
        temp_client: FlaschenpostApiClient | None = None
        if coord is not None and getattr(coord, "client", None) is not None:
            client = coord.client
        else:
            entry_data = getattr(entry, "data", None) or {}
            temp_client = FlaschenpostApiClient(
                email=str(entry_data.get(CONF_EMAIL) or session.email),
                password=str(entry_data.get(CONF_PASSWORD) or ""),
            )
            client = temp_client

        try:
            account = await client.async_apply_manual_auth(payload)
            auth_store: Store[dict[str, Any]] = Store(
                hass,
                AUTH_STORAGE_VERSION,
                f"{AUTH_STORAGE_KEY_PREFIX}_{entry_id}",
            )
            await auth_store.async_save(client.export_session_state())
            async_clear_cloudflare_repair_issue(hass, entry_id)
            session.completed = True
            session.captured_state = client.export_session_state()
            session.captured_account = account
            if coord is not None:
                await coord.async_resume_after_repair()
            elif hasattr(hass, "async_create_task") and hasattr(
                hass.config_entries, "async_reload"
            ):
                hass.async_create_task(hass.config_entries.async_reload(entry_id))
            return {
                "ok": True,
                "mode": "repair",
                "message": "Flaschenpost session verified and Home Assistant polling resumed.",
            }
        finally:
            if temp_client is not None:
                await temp_client.async_close()

    # ConfigFlow / Reauth mode: verify session and hold it for the open flow step
    temp_client = FlaschenpostApiClient(email=session.email, password="")
    try:
        account = await temp_client.async_apply_manual_auth(payload)
        session.captured_state = temp_client.export_session_state()
        session.captured_account = account
        session.completed = True
        return {
            "ok": True,
            "mode": "config_flow",
            "message": "Flaschenpost session verified and sent to Home Assistant. Return to Home Assistant and click Submit.",
        }
    finally:
        await temp_client.async_close()


class FlaschenpostAuthHelperScriptView(HomeAssistantView):
    """Serve a self-contained Python 3 stdlib browser login helper for a one-time token."""

    url = AUTH_HELPER_PATH
    name = "api:flaschenpost:auth_helper"
    requires_auth = False

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return the tailored Python login helper script."""
        hass: HomeAssistant = request.app["hass"]
        session = get_auth_callback_session(hass, token)
        if session is None or session.is_expired():
            return web.Response(
                status=404,
                text="# Flaschenpost login helper link expired or invalid. Re-open the Repair in Home Assistant.\n",
                content_type="text/plain",
            )
        if session.completed:
            return web.Response(
                status=410,
                text="# This Flaschenpost login link was already completed.\n",
                content_type="text/plain",
            )

        callback_url = _build_request_callback_url(request, token)
        script = render_login_helper_script(
            callback_url=callback_url,
            email=session.email,
        )
        return web.Response(
            text=script,
            content_type="text/x-python",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )


class FlaschenpostAuthCallbackView(HomeAssistantView):
    """Receive verified browser token & cookies from the local login helper."""

    url = AUTH_CALLBACK_PATH
    name = "api:flaschenpost:auth_callback"
    requires_auth = False

    async def post(self, request: web.Request, token: str) -> web.Response:
        """Accept captured session payload and apply it to Home Assistant."""
        hass: HomeAssistant = request.app["hass"]
        session = get_auth_callback_session(hass, token)
        if session is None or session.is_expired():
            return web.json_response(
                {"ok": False, "error": "expired_or_invalid_token"}, status=404
            )
        if session.completed:
            return web.json_response(
                {"ok": False, "error": "already_completed"}, status=410
            )
        if session.failed_attempts >= MAX_CALLBACK_ATTEMPTS:
            consume_auth_callback_session(hass, token)
            return web.json_response(
                {"ok": False, "error": "too_many_attempts"}, status=429
            )

        try:
            raw_text = await request.text()
            try:
                body: dict[str, Any] | str = json.loads(raw_text)
            except json.JSONDecodeError:
                body = raw_text
        except Exception:
            session.failed_attempts += 1
            return web.json_response(
                {"ok": False, "error": "invalid_request_body"}, status=400
            )

        try:
            result = await _async_process_callback_payload(hass, session, body)
        except ValueError as err:
            session.failed_attempts += 1
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except FlaschenpostCloudflareError as err:
            session.failed_attempts += 1
            return web.json_response({"ok": False, "error": str(err)}, status=503)
        except FlaschenpostAuthError as err:
            session.failed_attempts += 1
            return web.json_response({"ok": False, "error": str(err)}, status=401)
        except FlaschenpostError as err:
            session.failed_attempts += 1
            return web.json_response({"ok": False, "error": str(err)}, status=502)
        except Exception as err:
            session.failed_attempts += 1
            _LOGGER.exception("Unexpected error in Flaschenpost auth callback: %s", err)
            return web.json_response({"ok": False, "error": "unknown"}, status=500)

        return web.json_response(result, status=200)


def async_register_auth_helper_views(hass: HomeAssistant) -> None:
    """Register Flaschenpost auth helper HTTP views once per HA instance."""
    if hass.data.get(_VIEWS_REGISTERED_KEY):
        return
    http_comp = getattr(hass, "http", None)
    if http_comp is None or not hasattr(http_comp, "register_view"):
        return
    http_comp.register_view(FlaschenpostAuthHelperScriptView())
    http_comp.register_view(FlaschenpostAuthCallbackView())
    hass.data[_VIEWS_REGISTERED_KEY] = True


_HELPER_SCRIPT_TEMPLATE = r'''#!/usr/bin/env python3
"""Flaschenpost -> Home Assistant automatic browser login helper (Python 3 stdlib)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

CALLBACK_URL = __CALLBACK_URL__
LOGIN_URL = __LOGIN_URL__
ACCOUNT_EMAIL = __ACCOUNT_EMAIL__


def _find_browser(explicit_path: str | None = None) -> str | None:
    """Locate a locally installed Chromium-based browser."""
    if explicit_path:
        if Path(explicit_path).exists():
            return explicit_path
        found = shutil.which(explicit_path)
        if found:
            return found

    system = platform.system().lower()
    candidates: list[str] = []
    if system == "darwin":
        home = str(Path.home())
        for base in ("/Applications", f"{home}/Applications"):
            candidates.extend(
                [
                    f"{base}/Google Chrome.app/Contents/MacOS/Google Chrome",
                    f"{base}/Brave Browser.app/Contents/MacOS/Brave Browser",
                    f"{base}/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                    f"{base}/Chromium.app/Contents/MacOS/Chromium",
                    f"{base}/Vivaldi.app/Contents/MacOS/Vivaldi",
                ]
            )
    elif system == "windows":
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        for root in roots:
            if not root:
                continue
            candidates.extend(
                [
                    os.path.join(root, r"Google\Chrome\Application\chrome.exe"),
                    os.path.join(root, r"Microsoft\Edge\Application\msedge.exe"),
                    os.path.join(root, r"BraveSoftware\Brave-Browser\Application\brave.exe"),
                    os.path.join(root, r"Chromium\Application\chrome.exe"),
                ]
            )
    else:
        for name in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "brave-browser",
            "microsoft-edge",
            "microsoft-edge-stable",
            "vivaldi",
        ):
            found = shutil.which(name)
            if found:
                return found

    for path in candidates:
        if Path(path).exists():
            return path
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _encode_ws_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """Encode a client-to-server masked RFC 6455 WebSocket frame."""
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask = secrets.token_bytes(4)
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


class _CdpClient:
    """Minimal pure-stdlib Chrome DevTools Protocol client over loopback WebSocket."""

    def __init__(self, ws_url: str) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=10.0)
        self._buf = bytearray()
        self._msg_id = 0
        self._events: list[dict[str, Any]] = []
        self._handshake(host, port, path)
        self._sock.settimeout(0.25)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket closed during handshake")
            self._buf.extend(chunk)

        sep = self._buf.index(b"\r\n\r\n")
        header_bytes = bytes(self._buf[:sep])
        del self._buf[: sep + 4]
        status_line = header_bytes.split(b"\r\n", 1)[0].decode("latin1")
        if "101" not in status_line:
            raise ConnectionError(f"CDP WebSocket handshake failed: {status_line}")

        expected_accept = base64.b64encode(
            hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
            ).digest()
        ).decode("ascii")
        if expected_accept.encode("ascii") not in header_bytes:
            raise ConnectionError("Invalid Sec-WebSocket-Accept header from browser")

    def _ensure_bytes(self, n: int, timeout: float) -> None:
        self._sock.settimeout(timeout)
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("Browser closed CDP WebSocket")
            self._buf.extend(chunk)

    def _read_frame(self, timeout: float) -> tuple[bool, int, bytes]:
        self._ensure_bytes(2, timeout)
        b0, b1 = self._buf[0], self._buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        offset = 2
        if length == 126:
            self._ensure_bytes(offset + 2, 5.0)
            length = struct.unpack("!H", self._buf[offset : offset + 2])[0]
            offset += 2
        elif length == 127:
            self._ensure_bytes(offset + 8, 5.0)
            length = struct.unpack("!Q", self._buf[offset : offset + 8])[0]
            offset += 8
        mask_len = 4 if masked else 0
        total = offset + mask_len + length
        self._ensure_bytes(total, 5.0)
        mask = bytes(self._buf[offset : offset + mask_len]) if masked else b""
        payload_start = offset + mask_len
        payload = bytes(self._buf[payload_start:total])
        del self._buf[:total]
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv_json(self, timeout: float = 0.25) -> dict[str, Any] | None:
        """Read one WebSocket JSON message, returning None on timeout."""
        fragments: list[bytes] = []
        while True:
            frame_timeout = 5.0 if fragments else timeout
            try:
                fin, opcode, payload = self._read_frame(frame_timeout)
            except (TimeoutError, socket.timeout):
                if not fragments:
                    return None
                continue
            if opcode == 0x9:  # Ping
                self._sock.sendall(_encode_ws_frame(payload, opcode=0xA))
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise ConnectionError("CDP WebSocket closed")
            fragments.append(payload)
            if fin:
                return json.loads(b"".join(fragments).decode("utf-8"))

    def call(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 5.0
    ) -> dict[str, Any]:
        """Send a CDP command and wait for its matching response."""
        self._msg_id += 1
        req_id = self._msg_id
        msg = {"id": req_id, "method": method, "params": params or {}}
        self._sock.sendall(_encode_ws_frame(json.dumps(msg).encode("utf-8")))

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = self.recv_json(timeout=min(0.25, max(0.05, deadline - time.monotonic())))
            if data is None:
                continue
            if data.get("id") == req_id:
                if "error" in data:
                    raise RuntimeError(f"CDP error for {method}: {data['error']}")
                return data.get("result") or {}
            self._events.append(data)
        raise TimeoutError(f"Timed out waiting for CDP response to {method}")

    def pop_events(self) -> list[dict[str, Any]]:
        """Drain queued CDP events plus any immediately available socket messages."""
        while True:
            try:
                msg = self.recv_json(timeout=0.05)
            except ConnectionError:
                if self._events:
                    break
                raise
            if msg is None:
                break
            self._events.append(msg)
        out = self._events
        self._events = []
        return out

    def close(self) -> None:
        try:
            self._sock.sendall(_encode_ws_frame(b"", opcode=0x8))
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


def _pick_cdp_target(targets: list[dict[str, Any]]) -> tuple[str | None, bool]:
    """Pick the Flaschenpost page/webview target, skipping browser-internal UI pages (e.g. Vivaldi)."""
    fallback_http: str | None = None
    for t in targets:
        ws_url = t.get("webSocketDebuggerUrl")
        if not ws_url:
            continue
        t_type = str(t.get("type") or "").lower()
        if t_type not in ("page", "webview"):
            continue
        url = str(t.get("url") or "").strip().lower()
        if "flaschenpost.de" in url:
            return str(ws_url), True
        if url.startswith(("http://", "https://")) and fallback_http is None:
            fallback_http = str(ws_url)
    return fallback_http, False


def _get_browser_cdp_ws(port: int) -> str | None:
    """Fetch browser-level CDP WebSocket URL from /json/version (supports Storage.getCookies)."""
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=1.5
        ) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        ws_url = info.get("webSocketDebuggerUrl")
        return str(ws_url) if ws_url else None
    except Exception:
        return None


def _wait_for_cdp_ws(port: int, proc: subprocess.Popen[Any], timeout: float = 20.0) -> str:
    """Wait until the browser exposes the Flaschenpost page/webview target on its local CDP port."""
    deadline = time.monotonic() + timeout
    first_seen_at: float | None = None
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("Browser exited before remote debugging became ready")
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/list", timeout=1.5
            ) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            if isinstance(targets, list):
                if first_seen_at is None:
                    first_seen_at = time.monotonic()
                ws_url, is_exact = _pick_cdp_target(targets)
                if ws_url and (is_exact or (time.monotonic() - first_seen_at) >= 2.0):
                    return ws_url
                if (time.monotonic() - first_seen_at) >= 4.0:
                    browser_ws = _get_browser_cdp_ws(port)
                    if browser_ws:
                        return browser_ws
        except Exception as err:
            last_err = err
        time.sleep(0.25)
    browser_ws = _get_browser_cdp_ws(port)
    if browser_ws:
        return browser_ws
    raise RuntimeError(f"Could not connect to browser CDP endpoint: {last_err}")


def _extract_fp_cookies(cdp: _CdpClient) -> dict[str, str]:
    """Fetch all cookies (including HttpOnly) for flaschenpost.de via CDP."""
    cookies: dict[str, str] = {}
    raw_list: list[dict[str, Any]] = []
    try:
        res = cdp.call("Storage.getCookies", timeout=3.0)
        raw_list = res.get("cookies") or []
    except Exception:
        try:
            res = cdp.call("Network.getAllCookies", timeout=3.0)
            raw_list = res.get("cookies") or []
        except Exception:
            return cookies

    for item in raw_list:
        domain = str(item.get("domain") or "").lstrip(".").lower()
        if domain.endswith("flaschenpost.de"):
            name = item.get("name")
            value = item.get("value")
            if name and value is not None:
                cookies[str(name)] = str(value)
    return cookies


def _post_to_ha(
    callback_url: str, payload: dict[str, Any], *, insecure: bool = False
) -> tuple[int, dict[str, Any]]:
    """POST captured session JSON to Home Assistant's one-time callback endpoint."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        callback_url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ctx = ssl._create_unverified_context() if insecure else None
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body if isinstance(body, dict) else {"raw": body}
    except urllib.error.HTTPError as err:
        try:
            body = json.loads(err.read().decode("utf-8"))
        except Exception:
            body = {"error": str(err)}
        return err.code, body if isinstance(body, dict) else {"error": str(body)}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Log into Flaschenpost in a local browser and send the session to Home Assistant."
    )
    parser.add_argument("--browser", help="Path to Chrome/Chromium/Edge/Brave binary")
    parser.add_argument(
        "--callback-url",
        default=CALLBACK_URL,
        help="Home Assistant one-time auth callback URL",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Skip TLS certificate verification when posting to Home Assistant",
    )
    parser.add_argument(
        "--print-only",
        action="store_true",
        help="Print captured JSON instead of posting to Home Assistant",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Maximum seconds to wait for login completion (default: 300)",
    )
    args = parser.parse_args()

    browser = _find_browser(args.browser)
    if not browser:
        print(
            "Error: No Chrome, Chromium, Brave, or Edge browser found.\n"
            "Pass --browser /path/to/chrome or paste the session manually in Home Assistant.",
            file=sys.stderr,
        )
        return 1

    port = _pick_free_port()
    profile_dir = tempfile.mkdtemp(prefix="flaschenpost-ha-login-")
    proc: subprocess.Popen[Any] | None = None
    cdp: _CdpClient | None = None

    print(f"Opening {Path(browser).name} for Flaschenpost login...")
    if ACCOUNT_EMAIL:
        print(f"Please sign in as {ACCOUNT_EMAIL} and solve any Cloudflare check.")
    else:
        print("Please sign in to Flaschenpost and solve any Cloudflare check.")
    print("This window will close automatically once Home Assistant receives your session.")

    try:
        proc = subprocess.Popen(
            [
                browser,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--new-window",
                "--window-size=900,800",
                f"--app={LOGIN_URL}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ws_url = _wait_for_cdp_ws(port, proc)
        cdp = _CdpClient(ws_url)
        try:
            cdp.call("Network.enable", timeout=5.0)
        except Exception:
            # Non-fatal (e.g. browser-level fallback target); cookie polling still captures full session.
            pass
        try:
            cdp.call("Page.bringToFront", timeout=2.0)
        except Exception:
            pass

        login_request_ids: set[str] = set()
        captured: dict[str, Any] = {}
        login_detected = False
        last_cookie_poll = 0.0
        last_submitted_sig: str | None = None
        deadline = time.monotonic() + args.timeout

        while time.monotonic() < deadline:
            if proc.poll() is not None:
                print("Browser was closed before login completed.", file=sys.stderr)
                return 1

            try:
                events = cdp.pop_events()
            except ConnectionError:
                if proc.poll() is not None:
                    print("Browser was closed before login completed.", file=sys.stderr)
                    return 1
                # Target may have swapped on navigation/redirect; try re-attaching cleanly.
                cdp.close()
                try:
                    ws_url = _wait_for_cdp_ws(port, proc, timeout=5.0)
                    cdp = _CdpClient(ws_url)
                    try:
                        cdp.call("Network.enable", timeout=3.0)
                    except Exception:
                        pass
                    events = []
                except Exception:
                    print("Browser was closed before login completed.", file=sys.stderr)
                    return 1

            for evt in events:
                method = evt.get("method")
                params = evt.get("params") or {}
                if method == "Network.responseReceived":
                    resp = params.get("response") or {}
                    url = str(resp.get("url") or "")
                    status = int(resp.get("status") or 0)
                    mime = str(resp.get("mimeType") or "").lower()
                    req_id = str(params.get("requestId") or "")
                    if "/api/account/login" in url and status == 200 and req_id:
                        login_request_ids.add(req_id)
                    elif "/api/myaccount" in url and status == 200 and "json" in mime:
                        login_detected = True
                elif method == "Network.loadingFinished":
                    req_id = str(params.get("requestId") or "")
                    if req_id in login_request_ids:
                        login_request_ids.discard(req_id)
                        try:
                            body_res = cdp.call(
                                "Network.getResponseBody", {"requestId": req_id}
                            )
                            raw_body = body_res.get("body") or ""
                            if body_res.get("base64Encoded"):
                                raw_body = base64.b64decode(raw_body).decode("utf-8")
                            login_json = json.loads(raw_body)
                            if isinstance(login_json, dict) and (
                                login_json.get("bearerToken") or login_json.get("token")
                            ):
                                captured["bearer_token"] = (
                                    login_json.get("bearerToken")
                                    or login_json.get("token")
                                )
                                if login_json.get("refreshToken"):
                                    captured["refresh_token"] = login_json["refreshToken"]
                                if login_json.get("webUserExternalGuid"):
                                    captured["web_user_guid"] = login_json[
                                        "webUserExternalGuid"
                                    ]
                                if login_json.get("userId") is not None:
                                    captured["userId"] = login_json["userId"]
                                login_detected = True
                        except Exception:
                            login_detected = True

            now = time.monotonic()
            should_check = login_detected or (now - last_cookie_poll >= 1.5)
            if not should_check:
                time.sleep(0.15)
                continue

            last_cookie_poll = now
            if login_detected:
                time.sleep(0.8)

            cookies = _extract_fp_cookies(cdp)
            has_auth_cookie = bool(
                cookies.get(".AspNetCore.Cookies") or cookies.get(".Fp.Session")
            )
            if not login_detected and not has_auth_cookie:
                continue

            payload: dict[str, Any] = {**captured, "cookies": cookies}
            if not payload.get("bearer_token") and not has_auth_cookie:
                login_detected = False
                continue

            sig = json.dumps(payload, sort_keys=True)
            if sig == last_submitted_sig:
                login_detected = False
                continue
            last_submitted_sig = sig

            if args.print_only or not args.callback_url:
                print("\nCaptured Flaschenpost session JSON:\n")
                print(json.dumps(payload))
                return 0

            print("Login detected! Sending session to Home Assistant...")
            try:
                status_code, resp_body = _post_to_ha(
                    args.callback_url, payload, insecure=args.insecure
                )
            except ssl.SSLError as ssl_err:
                print(
                    f"TLS error connecting to Home Assistant: {ssl_err}\n"
                    "Re-run with --insecure or paste the JSON below into Home Assistant:\n",
                    file=sys.stderr,
                )
                print(json.dumps(payload))
                return 1
            except Exception as post_err:
                print(
                    f"Could not reach Home Assistant ({post_err}).\n"
                    "You can paste the JSON below into the Repair form in Home Assistant:\n",
                    file=sys.stderr,
                )
                print(json.dumps(payload))
                return 1

            if status_code == 200 and resp_body.get("ok"):
                print(
                    f"Success! {resp_body.get('message', 'Home Assistant session updated.')}"
                )
                return 0

            if status_code == 401:
                # Session cookies not complete yet; keep waiting for user to finish login
                login_detected = False
                continue

            print(
                f"Home Assistant returned HTTP {status_code}: {resp_body}\n"
                "You can paste the JSON below into the Repair form manually:\n",
                file=sys.stderr,
            )
            print(json.dumps(payload))
            return 1

        print("Timed out waiting for Flaschenpost login.", file=sys.stderr)
        return 1
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        shutil.rmtree(profile_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
'''


def render_login_helper_script(*, callback_url: str, email: str = "") -> str:
    """Render the self-contained Python 3 login helper with callback URL baked in."""
    return (
        _HELPER_SCRIPT_TEMPLATE.replace("__CALLBACK_URL__", json.dumps(callback_url))
        .replace("__LOGIN_URL__", json.dumps(FLASCHENPOST_LOGIN_URL))
        .replace("__ACCOUNT_EMAIL__", json.dumps(email))
    )
