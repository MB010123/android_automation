"""VPS internet-facing backend: /health, VoidFix inbound webhook, farm status proxy.

Does not use ADB. SMS send remains on the physical PC agent.

  python tools/vps_backend_server.py
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from application.vps_api_contract import error_body
from domain.farm import MAX_FARM_SLOT_ID
from infrastructure.inbound_message_store import InboundMessageStore
from infrastructure.voidfix_api import SmsGatewayError, parse_inbound_payload
from infrastructure.voidfix_devices import VoidFixDeviceMapError, load_voidfix_device_map

from application.inbound_sms_normalize import (
    normalize_inbound_for_lovable,
    provider_message_id_from_payload,
)
from application.farm_heartbeat_poller import FarmHeartbeatPoller
from application.vps_farm_inventory import configured_static_slots
from application.vps_farm_management_service import VpsFarmManagementService
from application.vps_job_worker import VpsJobWorker
from application.auth_middleware import resolve_auth_context
from application.auth_service import AuthContext, AuthService
from application.admin_live_access_service import AdminLiveAccessService
from application.whmcs_billing_service import LovableCreditWallet, WhmcsBillingService
from application.whmcs_webhook import IDENTIFIER_HEADER, SIGNATURE_HEADER
from application.admin_identity import is_admin_user
from application.slot_identity import overlay_farm_slot_identity
from application.vps_lovable_routes import (
    ADMIN_LIVE_ACCESS_KINDS,
    FARM_OR_ADMIN_KINDS,
    FARM_SERVICE_ONLY,
    PUBLIC_AUTH_POST,
    REMOTE_ACCESS_KINDS,
    USER_OWNED_KINDS,
    parse_route,
)
from application.esim_qr_upload import (
    MAX_UPLOAD_BODY_BYTES,
    parse_qr_image_multipart,
    qr_upload_error_body,
)
from application.remote_access_service import RemoteAccessService
from infrastructure.auth_rate_limiter import AuthRateLimiter
from infrastructure.supabase_gateway import gotrue_from_env
from infrastructure.credit_wallet_store import CreditWalletStore
from infrastructure.lovable_server_client import lovable_client_from_env
from infrastructure.lovable_tenant_store import tenant_store_from_env
from application.vps_slot_sms_service import VpsSlotSmsService
from application.webhook_outbound_dispatcher import WebhookOutboundDispatcher
from infrastructure.farm_sms_client import FarmSmsClient
from infrastructure.farm_task_client import FarmTaskClient
from infrastructure.lovable_inbound_webhook import deliver_inbound_to_lovable
from infrastructure.slot_assignment_store import SlotAssignmentStore
from infrastructure.slot_event_store import SlotEventStore
from infrastructure.slot_reservation_store import SlotReservationStore
from infrastructure.device_cleanup_store import DeviceCleanupStore
from infrastructure.slot_status_store import SlotStatusStore
from infrastructure.slot_public_id import public_id_for_farm_slot
from infrastructure.vps_job_store import VpsJobStore
from infrastructure.outbound_job_store import OutboundJobStore
from infrastructure.outbound_message_store import OutboundMessageStore
from infrastructure.slot_public_id import load_slot_public_id_overrides
from infrastructure.farm_status_snapshot import DEFAULT_REFRESH_SECONDS, FarmStatusSnapshot
from infrastructure.vps_rate_limiter import VpsRateLimiter
from infrastructure.vps_openapi_spec import build_vps_openapi_document
from infrastructure.vps_api_docs import (
    OPENAPI_JSON_PATH,
    REDOC_PATH,
    SWAGGER_UI_PATH,
    redoc_html,
    swagger_ui_html,
)
from infrastructure.voidfix_webhook_http import (
    WebhookBodyError,
    parse_inbound_http_body,
    slot_for_voidfix_device,
)

HEALTH_PATH = "/health"
FARM_STATUS_PATH = "/farm/status"
_SESSION_QUERY_RE = re.compile(r"([?&]session=)[0-9a-fA-F-]{8,36}", re.IGNORECASE)
# Upper bound per background thread when shutting down (never indefinite).
SHUTDOWN_JOIN_TIMEOUT_SECONDS = 5.0
# Background-refreshed snapshot of Farm `/agent/health`. List APIs serve
# from memory; the daemon refreshes every 3–5s so `/farm/status` and
# `/admin/devices` stay under 100ms instead of blocking on `adb devices`.
FARM_STATUS_CACHE_SECONDS = DEFAULT_REFRESH_SECONDS
FARM_STATUS_REFRESH_SECONDS = DEFAULT_REFRESH_SECONDS
DEFAULT_WEBHOOK_PATH = "/voidfix/inbound"

logger = logging.getLogger("vps_backend")


def _env_webhook_path() -> str:
    raw = os.getenv("VOIDFIX_WEBHOOK_PATH", DEFAULT_WEBHOOK_PATH).strip()
    return raw if raw.startswith("/") else f"/{raw}"


def _parse_allowed_origins(raw: str) -> frozenset[str]:
    extras = {part.strip() for part in raw.split(",") if part.strip()}
    defaults = {
        "http://localhost",
        "https://localhost",
        "http://127.0.0.1",
        "https://127.0.0.1",
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8080",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:8080",
    }
    return frozenset(defaults | extras)


def _auth_and_tenant_from_env() -> tuple[Any, Any]:
    gateway = gotrue_from_env()
    tenant = tenant_store_from_env(default_box=os.getenv("FARM_DEFAULT_BOX", "POD_01"))
    if gateway is None:
        logger.error("SUPABASE_URL and SUPABASE_ANON_KEY required; user token validation disabled")
    if not getattr(tenant, "privileged", False):
        logger.error(
            "LOVABLE_API_URL and VPS_TO_LOVABLE_API_TOKEN required; tenant reads/writes disabled"
        )
    return gateway, tenant


def _origin_is_localhost(origin: str) -> bool:
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"}:
        return False
    return parsed.hostname in {"localhost", "127.0.0.1"}


def sniff_mjpeg_boundary(chunk: bytes) -> str | None:
    """Read `--boundary` from the first MJPEG bytes when GADS omits it."""
    if not chunk:
        return None
    start = chunk.find(b"--")
    if start < 0:
        return None
    line = chunk[start + 2 : start + 96]
    end = len(line)
    for sep in (b"\r", b"\n", b" ", b";"):
        idx = line.find(sep)
        if idx >= 0:
            end = min(end, idx)
    name = line[:end].decode("ascii", errors="ignore").strip()
    if name and all(ch.isalnum() or ch in "-_" for ch in name):
        return name
    return None


def mjpeg_content_type(declared: str | None, first_chunk: bytes | None) -> str:
    """Keep GADS Content-Type when it has a boundary; otherwise sniff the body."""
    text = str(declared or "").strip()
    lower = text.lower()
    if "boundary=" in lower:
        return text
    sniffed = sniff_mjpeg_boundary(first_chunk or b"")
    if sniffed:
        return f"multipart/x-mixed-replace; boundary={sniffed}"
    if first_chunk and first_chunk[:2] == b"\xff\xd8":
        return "multipart/x-mixed-replace; boundary=frame"
    if "multipart/x-mixed-replace" in lower:
        return "multipart/x-mixed-replace; boundary=frame"
    return text or "multipart/x-mixed-replace; boundary=frame"


def mjpeg_prefixed_chunk(declared: str | None, first_chunk: bytes) -> tuple[str, bytes]:
    """Keep a real GADS boundary; wrap a raw JPEG so parsers can emit a frame."""
    content_type = mjpeg_content_type(declared, first_chunk)
    if first_chunk[:2] == b"\xff\xd8" and not first_chunk.lstrip().startswith(b"--"):
        return (
            "multipart/x-mixed-replace; boundary=frame",
            b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + first_chunk,
        )
    return content_type, first_chunk


MJPEG_CHUNK_SIZE = 4096
MJPEG_CACHE_CONTROL = "no-cache, no-store, must-revalidate"


def mjpeg_proxy_headers(content_type: str) -> list[tuple[str, str]]:
    return [
        ("Content-Type", content_type),
        ("Cache-Control", MJPEG_CACHE_CONTROL),
        ("Pragma", "no-cache"),
        ("Expires", "0"),
        ("X-Accel-Buffering", "no"),
    ]


def _check_webhook_secret(provided: str | None, expected: str | None) -> None:
    if not expected:
        return
    if not authorize_farm_request(provided, expected):
        raise ValueError("inbound webhook secret mismatch")


_FARM_STATUS_SESSION = None


def call_farm_status_fetcher(handler: Any) -> Any:
    """Call ``farm_status_fetcher`` without binding the HTTP request as ``self``.

    ``main()`` assigns a nested ``_farm_status()`` onto ``Handler`` as a class
    attribute. ``self.farm_status_fetcher()`` would otherwise become
    ``_farm_status(request_handler)`` and raise TypeError.
    """
    instance_map = getattr(handler, "__dict__", None)
    if isinstance(instance_map, dict) and "farm_status_fetcher" in instance_map:
        fetcher = instance_map["farm_status_fetcher"]
    else:
        fetcher = vars(type(handler)).get("farm_status_fetcher")
        if isinstance(fetcher, staticmethod):
            fetcher = fetcher.__func__
    if not callable(fetcher):
        return None
    return fetcher()


def _farm_status_session():
    global _FARM_STATUS_SESSION
    if _FARM_STATUS_SESSION is None:
        from infrastructure.http_pool import pooled_session

        _FARM_STATUS_SESSION = pooled_session()
    return _FARM_STATUS_SESSION


def fetch_farm_status(farm_agent_url: str, api_token: str, timeout: float) -> dict[str, Any]:
    base = farm_agent_url.rstrip("/")
    url = f"{base}/agent/health"
    response = _farm_status_session().get(
        url,
        headers={"Authorization": f"Bearer {api_token}"},
        timeout=timeout,
    )
    if response.status_code == 401:
        return {"ok": False, "error": "farm_auth_failed"}
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        return {"ok": False, "error": "invalid_farm_response"}
    return body


class Handler(BaseHTTPRequestHandler):
    app_name: str = "mobi-rent-agent"
    webhook_path: str = DEFAULT_WEBHOOK_PATH
    webhook_secret: str | None = None
    device_map: dict[int, str] = {}
    inbound_store: InboundMessageStore | None = None
    outbound_dispatcher: WebhookOutboundDispatcher | None = None
    farm_agent_url: str | None = None
    farm_agent_token: str | None = None
    farm_service_token: str | None = None
    slot_sms_service: VpsSlotSmsService | None = None
    farm_management_service: VpsFarmManagementService | None = None
    farm_status_fetcher: Any = None
    slot_serial_map: dict[int, str] = {}
    auth_service: AuthService | None = None
    auth_rate_limiter: AuthRateLimiter | None = None
    allowed_origins: frozenset[str] = frozenset()
    auth_cookie_name: str | None = None
    auth_cookie_secure: bool = False
    lovable_inbound_url: str | None = None
    lovable_inbound_secret: str | None = None
    request_timeout: float = 10.0
    tenant_store: Any = None
    remote_access_service: RemoteAccessService | None = None
    admin_live_access_service: AdminLiveAccessService | None = None
    admin_live_access_rate_limiter: VpsRateLimiter | None = None
    whmcs_billing_service: WhmcsBillingService | None = None
    whmcs_sso_service: Any = None

    def log_message(self, fmt: str, *args) -> None:
        rendered = fmt % args if args else str(fmt)
        rendered = _SESSION_QUERY_RE.sub(r"\1[redacted]", rendered)
        logger.info("%s - %s", self.address_string(), rendered)

    def _auth_context(self) -> AuthContext | None:
        return resolve_auth_context(
            authorization_header=self.headers.get("Authorization"),
            cookie_header=self.headers.get("Cookie"),
            cookie_name=self.auth_cookie_name,
            farm_service_token=self.farm_service_token,
            auth_service=self.auth_service,
        )

    def _cors_origin(self) -> str | None:
        origin = self.headers.get("Origin")
        if not origin:
            return None
        if origin in self.allowed_origins or _origin_is_localhost(origin):
            return origin
        return None

    def _apply_cors(self) -> None:
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, X-Admin-Live-Access-Session, "
                "X-WHMCS-Identifier, X-WHMCS-Signature",
            )
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _read_json_body(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 65536:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            return None
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def _send_json(self, code: int, body: dict[str, Any], *, set_auth_cookie: str | None = None) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self._apply_cors()
        if set_auth_cookie is not None and self.auth_cookie_name:
            flags = "HttpOnly; Path=/; SameSite=Lax"
            if self.auth_cookie_secure:
                flags += "; Secure"
            if set_auth_cookie == "":
                self.send_header(
                    "Set-Cookie",
                    f"{self.auth_cookie_name}=; {flags}; Max-Age=0",
                )
            else:
                ttl = self.auth_service.access_ttl_seconds if self.auth_service else 3600
                self.send_header(
                    "Set-Cookie",
                    f"{self.auth_cookie_name}={set_auth_cookie}; {flags}; Max-Age={ttl}",
                )
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, code: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._apply_cors()
        self.end_headers()
        self.wfile.write(raw)

    def _user_owns(self, ctx: AuthContext, slot_public_id: str | None) -> bool:
        if ctx.kind != "user" or ctx.user is None or not slot_public_id:
            return False
        if self.farm_management_service is None:
            return False
        return self.farm_management_service.user_owns_public_slot(ctx.user.user_id, slot_public_id)

    def _rate_limit_auth(self, action: str, email: str | None) -> bool:
        if self.auth_rate_limiter is None:
            return True
        ip = self.client_address[0] if self.client_address else "unknown"
        allowed, retry = self.auth_rate_limiter.check(f"{action}:ip:{ip}")
        if not allowed:
            body = error_body("rate_limited")
            body["retry_after"] = retry
            self._send_json(429, body)
            return False
        if email:
            allowed, retry = self.auth_rate_limiter.check(f"{action}:email:{email.strip().lower()}")
            if not allowed:
                body = error_body("rate_limited")
                body["retry_after"] = retry
                self._send_json(429, body)
                return False
        return True

    def _authorize_route(self, route) -> AuthContext | None:
        ctx = self._auth_context()
        kind = route.kind
        if kind in PUBLIC_AUTH_POST:
            return ctx or AuthContext(kind="none")
        if kind in {"auth_logout", "auth_me", "auth_resend"}:
            if ctx is None or ctx.kind != "user":
                self._send_json(401, {"error": "unauthorized"})
                return None
            return ctx
        if kind == "auth_session":
            if ctx is None or ctx.kind not in {"user", "farm_service"}:
                self._send_json(401, {"error": "unauthorized"})
                return None
            return ctx
        if kind in FARM_SERVICE_ONLY:
            if ctx is None or ctx.kind != "farm_service":
                self._send_json(401, {"error": "unauthorized"})
                return None
            return ctx
        if kind in FARM_OR_ADMIN_KINDS:
            if ctx is None:
                self._send_json(401, {"error": "unauthorized"})
                return None
            if ctx.kind == "farm_service":
                return ctx
            if ctx.kind == "user" and is_admin_user(ctx.user):
                return ctx
            self._send_json(403, error_body("admin_forbidden"))
            return None
        if kind == "rental_cancel":
            if ctx is None or ctx.kind != "user":
                self._send_json(401, {"error": "unauthorized"})
                return None
            return ctx
        if kind in REMOTE_ACCESS_KINDS:
            # Customer routes need an authenticated user; only `release`
            # (end of rental) may also come from the Lovable farm-service credential.
            allowed_kinds = {"user"}
            if kind == "remote_access_action" and route.action == "release":
                allowed_kinds.add("farm_service")
            if ctx is None or ctx.kind not in allowed_kinds:
                self._send_json(401, {"error": "unauthorized"})
                return None
            return ctx
        if kind == "esim_qr_upload":
            if ctx is None or ctx.kind != "user":
                self._send_json(401, {"error": "unauthorized"})
                return None
            return ctx
        if kind in ADMIN_LIVE_ACCESS_KINDS:
            if ctx is None or ctx.kind != "user" or ctx.user is None:
                self._send_json(401, {"error": "unauthorized"})
                return None
            if str(ctx.user.role or "").strip().lower() != "admin":
                self._send_json(403, error_body("admin_forbidden"))
                return None
            return ctx
        if ctx is None or ctx.kind not in {"user", "farm_service"}:
            self._send_json(401, {"error": "unauthorized"})
            return None
        if (
            ctx.kind == "user"
            and kind in USER_OWNED_KINDS
            and route.slot_public_id
            and not self._user_owns(ctx, route.slot_public_id)
        ):
            self._send_json(404, error_body("slot_not_found"))
            return None
        return ctx

    def _handle_api_docs(self, path: str) -> bool:
        if path == OPENAPI_JSON_PATH:
            spec = build_vps_openapi_document(voidfix_webhook_path=self.webhook_path)
            self._send_json(200, spec)
            return True
        if path == SWAGGER_UI_PATH:
            self._send_html(200, swagger_ui_html())
            return True
        if path == REDOC_PATH:
            self._send_html(200, redoc_html())
            return True
        return False

    def _handle_whmcs_webhook(self) -> None:
        service = self.whmcs_billing_service
        if service is None:
            self._send_json(503, error_body("webhook_not_configured"))
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > 65536:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            self._send_json(400, error_body("invalid_json"))
            return
        raw = self.rfile.read(length) if length else b""
        result = service.handle(
            raw,
            identifier=self.headers.get(IDENTIFIER_HEADER),
            signature=self.headers.get(SIGNATURE_HEADER),
        )
        self._send_json(result.http_status, result.body)

    def _handle_whmcs_sso(self, payload: dict[str, Any] | None) -> None:
        service = self.whmcs_sso_service
        if service is None:
            self._send_json(503, error_body("auth_not_configured"))
            return
        query = parse_qs(urlparse(self.path).query)
        body = payload if isinstance(payload, dict) else {}
        payload_b64 = (
            body.get("payload")
            or (query.get("payload") or [None])[0]
        )
        signature = (
            body.get("sig")
            or body.get("signature")
            or (query.get("sig") or [None])[0]
            or (query.get("signature") or [None])[0]
        )
        ip = self.client_address[0] if self.client_address else None
        result = service.redeem(
            payload_b64=str(payload_b64) if payload_b64 is not None else None,
            signature=str(signature) if signature is not None else None,
            ip=ip,
            user_agent=self.headers.get("User-Agent"),
        )
        self._send_json(result.http_status, result.body)

    def _handle_remote_access(self, route, ctx: AuthContext, payload: dict[str, Any] | None) -> bool:
        """Remote-access session. Slot/device are derived server-side from the rental."""
        service = self.remote_access_service
        if service is None or not service.enabled:
            self._send_json(503, error_body("phone_unavailable"))
            return True
        rental_id = route.rental_id or ""
        method = self.command
        customer_id = ctx.user.user_id if (ctx.kind == "user" and ctx.user is not None) else None
        # Customer routes accept `?admin=` / `{"admin": ...}` but always clamp to
        # client lockdown. Only /admin/ live-access routes may request admin=true.
        if self._raw_admin_requested(payload) is True:
            logger.info("remote_access_admin_clamped rental=%s", rental_id)
        if route.kind == "rental_release_stream":
            if method != "POST":
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return True
            result = service.release_stream(customer_id or "", rental_id)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "rental_screen_guidance":
            if method != "GET":
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return True
            result = service.screen_guidance_for_customer(customer_id or "", rental_id)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "remote_access":
            if method == "GET":
                result = service.get_remote_access(customer_id or "", None, rental_id)
            elif method == "POST":
                result = service.create_remote_access(customer_id or "", None, rental_id)
            else:
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return True
            self._send_json(result.http_status, result.body)
            return True
        action = route.action
        if action == "stream":
            if method != "GET":
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return True
            opened = service.open_stream(customer_id or "", rental_id)
            if hasattr(opened, "http_status") and hasattr(opened, "body"):
                self._send_json(int(opened.http_status), dict(opened.body))
                return True
            self._proxy_device_stream(opened)
            return True
        if action == "device-status":
            if method not in {"GET", "POST"}:
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return True
            result = service.device_status_for_customer(customer_id or "", rental_id)
            self._send_json(result.http_status, result.body)
            return True
        if method != "POST":
            self._send_json(405, {"ok": False, "error": "method_not_allowed"})
            return True
        if action == "revoke":
            result = service.revoke_remote_access(customer_id or "", None, rental_id)
        elif action == "release":
            if ctx.kind == "farm_service":
                slot_id = self._release_slot_for_rental(service, rental_id)
                if slot_id is None:
                    self._send_json(403, error_body("forbidden"))
                    return True
                result = service.release_device(slot_id, rental_id)
            else:
                result = service.revoke_remote_access(customer_id or "", None, rental_id)
                if result.http_status == 200:
                    slot = result.body.get("slot_id")
                    if isinstance(slot, int):
                        result = service.release_device(slot, rental_id)
        elif action == "reboot":
            result = service.reboot_for_customer(customer_id or "", rental_id)
        elif action == "reconnect-cellular":
            result = service.reconnect_cellular_for_customer(
                customer_id or "", rental_id, payload or {}
            )
        elif action == "troubleshoot":
            result = service.troubleshoot_for_customer(
                customer_id or "", rental_id, payload or {}
            )
        elif action == "prepare-esim":
            result = service.prepare_esim(customer_id or "", rental_id)
        elif action == "activation-status":
            result = service.activation_status_for_customer(customer_id or "", rental_id)
        elif action == "control":
            result = service.control_session(customer_id or "", rental_id, payload or {})
        elif action == "complete":
            result = service.complete_setup(customer_id or "", rental_id)
        else:
            self._send_json(404, {"error": "not_found"})
            return True
        self._send_json(result.http_status, result.body)
        return True

    def _admin_session_id(self, payload: dict[str, Any] | None) -> str | None:
        header = (self.headers.get("X-Admin-Live-Access-Session") or "").strip()
        query = parse_qs(urlparse(self.path).query)
        from_query = (query.get("session") or [""])[0].strip()
        from_body = ""
        if isinstance(payload, dict):
            from_body = str(payload.get("session_id") or "").strip()
        return from_body or from_query or header or None

    def _admin_flag(
        self,
        payload: dict[str, Any] | None,
        *,
        default: bool | None,
        allow_true: bool,
    ) -> bool | None:
        from application.device_hardware_lockdown import resolve_admin_mode

        query = parse_qs(urlparse(self.path).query)
        admin = resolve_admin_mode(query=query, body=payload, default=default)
        if admin is None:
            return None
        if not allow_true:
            return False
        return bool(admin)

    def _raw_admin_requested(self, payload: dict[str, Any] | None) -> bool | None:
        """Unclamped `admin` from query/body (for logging clamps on customer routes)."""
        from application.device_hardware_lockdown import resolve_admin_mode

        query = parse_qs(urlparse(self.path).query)
        return resolve_admin_mode(query=query, body=payload, default=None)

    def _slot_from_query_or_body(self, payload: dict[str, Any] | None) -> int | None:
        query = parse_qs(urlparse(self.path).query)
        raw: Any = None
        for key in ("slot", "farm_slot_id", "slot_id"):
            listed = query.get(key)
            if listed:
                raw = listed[0]
                break
        if raw is None and isinstance(payload, dict):
            for key in ("slot", "farm_slot_id", "slot_id"):
                if payload.get(key) is not None:
                    raw = payload.get(key)
                    break
        try:
            bay = int(raw)
        except (TypeError, ValueError):
            return None
        if not 1 <= bay <= MAX_FARM_SLOT_ID:
            return None
        return bay

    def _handle_farm_access_mode(self, route, payload: dict[str, Any] | None) -> bool:
        farm = self.farm_management_service
        if farm is None:
            return False
        bay = route.farm_bay if route.farm_bay is not None else self._slot_from_query_or_body(payload)
        if bay is None and getattr(route, "device_ref", None):
            bay = self._resolve_admin_bay(route)
        if bay is None:
            self._send_json(400, error_body("invalid_slot"))
            return True
        admin = self._admin_flag(payload, default=None, allow_true=True)
        if admin is None:
            self._send_json(400, error_body("invalid_admin"))
            return True
        result = farm.set_access_mode(bay, admin)
        self._send_json(result.http_status, result.body)
        return True

    def _rate_limit_admin_live_access(self, slot_id: int) -> bool:
        limiter = self.admin_live_access_rate_limiter
        if limiter is None:
            return True
        allowed, retry = limiter.check(int(slot_id))
        if allowed:
            return True
        body = error_body("rate_limited")
        body["retry_after"] = retry
        self._send_json(429, body)
        return False

    def _handle_admin_live_access(
        self, route, ctx: AuthContext, payload: dict[str, Any] | None
    ) -> bool:
        """Admin live view by farm bay. Does not create or mutate a rental."""
        service = self.admin_live_access_service
        if service is None or not service.enabled:
            self._send_json(503, error_body("admin_live_access_not_configured"))
            return True
        if ctx.user is None:
            self._send_json(401, {"error": "unauthorized"})
            return True
        slot_id = route.farm_bay
        device_ref = getattr(route, "device_ref", None)
        if slot_id is None and device_ref:
            # Dashboard may address a phone by slot UUID or serial, not bay.
            slot_id = service.resolve_slot_reference(device_ref)
            if slot_id is None:
                self._send_json(404, error_body("slot_not_found"))
                return True
        if slot_id is None:
            self._send_json(400, error_body("invalid_slot"))
            return True
        if not self._rate_limit_admin_live_access(slot_id):
            return True
        method = self.command
        admin_mode = self._admin_flag(payload, default=True, allow_true=True)
        if admin_mode is None:
            admin_mode = True
        if route.kind == "admin_live_access":
            if method != "POST":
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return True
            result = service.create_session(ctx.user, slot_id, admin_mode=bool(admin_mode))
            self._send_json(result.http_status, result.body)
            return True
        action = route.action
        if action == "stream":
            if method != "GET":
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return True
            opened = service.open_stream(
                ctx.user,
                slot_id,
                self._admin_session_id(payload),
                admin_mode=bool(admin_mode),
            )
            if hasattr(opened, "http_status") and hasattr(opened, "body"):
                self._send_json(int(opened.http_status), dict(opened.body))
                return True
            self._proxy_device_stream(opened)
            return True
        if method != "POST":
            self._send_json(405, {"ok": False, "error": "method_not_allowed"})
            return True
        body = payload if isinstance(payload, dict) else {}
        if action == "control":
            result = service.control_session(ctx.user, slot_id, body)
        elif action == "close":
            result = service.close_session(ctx.user, slot_id, body)
        else:
            self._send_json(404, {"error": "not_found"})
            return True
        self._send_json(result.http_status, result.body)
        return True

    def _proxy_device_stream(self, upstream: Any) -> None:
        """Copy GADS MJPEG through the VPS. Never expose the hub URL."""
        status = int(getattr(upstream, "status_code", 502) or 502)
        headers = getattr(upstream, "headers", {}) or {}
        try:
            if status != 200:
                self._send_json(502, error_body("gads_unavailable"))
                return
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            iterator = getattr(upstream, "iter_content", None)
            raw = iterator(MJPEG_CHUNK_SIZE) if callable(iterator) else []
            stream = iter(raw)
            first = b""
            for piece in stream:
                if piece:
                    first = bytes(piece)
                    break
            if not first:
                self._send_json(502, error_body("gads_unavailable"))
                return
            declared = ""
            if hasattr(headers, "get"):
                declared = str(headers.get("Content-Type") or "")
            content_type, first = mjpeg_prefixed_chunk(declared, first)
            self.send_response(200)
            for name, value in mjpeg_proxy_headers(content_type):
                self.send_header(name, value)
            self._apply_cors()
            self.end_headers()
            if first:
                self.wfile.write(first)
                self.wfile.flush()
            for chunk in stream:
                if not chunk:
                    continue
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            closer = getattr(upstream, "close", None)
            if callable(closer):
                closer()

    def _handle_esim_qr_upload(self, route, ctx: AuthContext) -> None:
        """Customer QR bytes → Farm Agent Camera push. No GADS, no assign."""
        service = self.remote_access_service
        if service is None or not service.enabled:
            self._send_json(403, qr_upload_error_body("forbidden"))
            return
        customer_id = ctx.user.user_id if (ctx.kind == "user" and ctx.user is not None) else ""
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD_BODY_BYTES:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            self._send_json(413, qr_upload_error_body("qr_image_too_large"))
            return
        raw = self.rfile.read(length) if length else b""
        image = parse_qr_image_multipart(self.headers.get("Content-Type"), raw)
        if image is None:
            self._send_json(400, qr_upload_error_body("qr_upload_missing"))
            return
        result = service.upload_esim_qr(customer_id, route.rental_id or "", image)
        self._send_json(result.http_status, result.body)

    def _release_slot_for_rental(self, service: RemoteAccessService, rental_id: str) -> int | None:
        """Farm-service release: slot comes from the tenant rental row, never the request."""
        getter = getattr(self.tenant_store, "get_slot_by_id", None)
        if not callable(getter):
            return None
        try:
            row = getter(rental_id)
        except (TypeError, ValueError, OSError, requests.RequestException):
            return None
        if not isinstance(row, dict):
            return None
        for key in ("motherboard_slot_num", "bay"):
            try:
                if row.get(key) is not None:
                    slot = int(row.get(key))
                    return slot if 1 <= slot <= MAX_FARM_SLOT_ID else None
            except (TypeError, ValueError):
                continue
        return None

    def _integer_slot_list(self, body: dict[str, Any]) -> dict[str, Any]:
        """GET /farm/slots uses integer bay as slot_id; UUID stays as public_slot_id."""
        out = dict(body)
        slots = []
        for item in body.get("slots") or []:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            try:
                bay = int(row.get("bay") or row.get("slot_id") or 0)
            except (TypeError, ValueError):
                continue
            if not 1 <= bay <= MAX_FARM_SLOT_ID:
                continue
            public_id = row.get("slot_id")
            row["public_slot_id"] = public_id
            row["slot_id"] = bay
            if not row.get("serial"):
                row["serial"] = (self.slot_serial_map or {}).get(bay)
            slots.append(row)
        out["slots"] = slots
        out["count"] = len(slots)
        return out

    def _list_slots_for_request(self):
        """Admin / farm-service: full inventory snapshot. Customer: owned slots only."""
        assert self.farm_management_service is not None
        ctx = self._auth_context()
        if (
            ctx is not None
            and ctx.kind == "user"
            and ctx.user is not None
            and not is_admin_user(ctx.user)
        ):
            return self.farm_management_service.list_slots_for_user(ctx.user.user_id)
        return self.farm_management_service.list_all_slots()

    def _handle_service_get(self, route) -> bool:
        query = parse_qs(urlparse(self.path).query)
        if route.kind == "farm_about_phone" or route.kind == "admin_device_about_phone":
            return self._handle_farm_admin_device_op(route, {})
        if route.kind == "farm_screen_guidance" and route.farm_bay is not None:
            assert self.farm_management_service is not None
            result = self.farm_management_service.get_screen_guidance(int(route.farm_bay))
            self._send_json(result.http_status, result.body)
            return True
        if route.kind in {"farm_access_mode", "farm_access_mode_slot", "admin_device_access_mode"}:
            return self._handle_farm_access_mode(route, None)
        if route.kind == "farm_available":
            assert self.farm_management_service is not None
            result = self.farm_management_service.list_available_slots()
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "farm_slots":
            result = self._list_slots_for_request()
            body = result.body if result.http_status != 200 else self._integer_slot_list(result.body)
            self._send_json(result.http_status, body)
            return True
        if route.kind in {"admin_devices_list", "admin_phones", "admin_overview", "devices_list"}:
            result = self._list_slots_for_request()
            body = result.body if result.http_status != 200 else self._integer_slot_list(result.body)
            self._send_json(result.http_status, body)
            return True
        if route.kind == "job" and route.job_id:
            assert self.farm_management_service is not None
            result = self.farm_management_service.get_job(route.job_id)
            ctx = self._auth_context()
            if (
                ctx is not None
                and ctx.kind == "user"
                and result.http_status == 200
                and not self._user_owns(ctx, result.body.get("slot_id"))
            ):
                self._send_json(404, error_body("job_not_found"))
                return True
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "message" and route.message_id:
            assert self.slot_sms_service is not None
            ctx = self._auth_context()
            if ctx is not None and ctx.kind == "user" and ctx.user is not None:
                result = self.slot_sms_service.get_tenant_message(
                    route.message_id,
                    user_id=ctx.user.user_id,
                )
            else:
                result = self.slot_sms_service.get_message(route.message_id)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "slot_messages" and route.slot_public_id:
            assert self.slot_sms_service is not None
            limit_raw = (query.get("limit") or ["50"])[0]
            try:
                limit = int(limit_raw)
            except ValueError:
                self._send_json(400, {"error": "invalid_limit"})
                return True
            cursor = (query.get("cursor") or [None])[0]
            direction = (query.get("direction") or [None])[0]
            result = self.slot_sms_service.list_messages(
                route.slot_public_id,
                limit=limit,
                cursor=cursor,
                direction=direction,
            )
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "slot_events" and route.slot_public_id:
            assert self.farm_management_service is not None
            result = self.farm_management_service.list_events(
                route.slot_public_id,
                since_raw=(query.get("since") or [None])[0],
                limit_raw=(query.get("limit") or [None])[0],
            )
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "slot_status" and route.slot_public_id:
            assert self.farm_management_service is not None
            result = self.farm_management_service.get_slot_status(
                route.slot_public_id,
                include_screen_guidance=True,
            )
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "slots_list":
            result = self._list_slots_for_request()
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "slot_detail" and route.slot_public_id:
            assert self.farm_management_service is not None
            result = self.farm_management_service.get_slot_record(route.slot_public_id)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "auth_session":
            ctx = self._auth_context() or AuthContext(kind="none")
            if ctx.kind == "farm_service":
                if self.auth_service is not None:
                    result = self.auth_service.session_body(ctx)
                    self._send_json(result.http_status, result.body)
                    return True
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "authenticated": True,
                        "audience": "farm_service",
                        "token_type": "FARM_SERVICE_TOKEN",
                        "message": "Machine-to-machine farm service credential. Not a user session.",
                    },
                )
                return True
            if self.auth_service is None:
                self._send_json(503, {"ok": False, "error": "auth_not_configured"})
                return True
            result = self.auth_service.session_body(ctx)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "billing_config":
            service = self.whmcs_billing_service
            if service is None:
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "upgrade_url": None,
                        "store_url": None,
                        "credits_table": "user_credits",
                    },
                )
                return True
            result = service.billing_config()
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "billing_credits":
            ctx = self._auth_context()
            if ctx is None or ctx.kind != "user" or ctx.user is None:
                self._send_json(401, {"error": "unauthorized"})
                return True
            service = self.whmcs_billing_service
            if service is None:
                self._send_json(503, error_body("webhook_not_configured"))
                return True
            result = service.get_user_credits(ctx.user.user_id)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "auth_me":
            if self.auth_service is None:
                self._send_json(503, {"ok": False, "error": "auth_not_configured"})
                return True
            result = self.auth_service.me(self._auth_context() or AuthContext(kind="none"))
            self._send_json(result.http_status, result.body)
            return True
        return False

    def _resolve_admin_bay(self, route) -> int | None:
        if route.farm_bay is not None:
            return int(route.farm_bay)
        ref = getattr(route, "device_ref", None)
        service = self.admin_live_access_service
        if ref and service is not None:
            return service.resolve_slot_reference(ref)
        if ref and str(ref).isdigit():
            return int(ref)
        return None

    def _handle_farm_admin_device_op(self, route, payload: dict[str, Any] | None) -> bool:
        farm = self.farm_management_service
        if farm is None:
            return False
        kind = route.kind
        bay = self._resolve_admin_bay(route)
        body = payload if isinstance(payload, dict) else {}
        if kind in {"farm_force_available", "admin_device_force_available"} and bay is not None:
            result = farm.force_available(bay)
        elif kind in {"farm_disable_rental", "admin_device_disable"} and bay is not None:
            result = farm.disable_rental(bay, body)
        elif kind in {"farm_enable_rental", "admin_device_enable"} and bay is not None:
            result = farm.enable_rental(bay)
        elif kind == "admin_device_cleanup_verified" and bay is not None:
            result = farm.verify_cleanup(bay, body)
        elif kind in {"farm_clean", "admin_device_clean", "admin_slot_clean"} and bay is not None:
            result = farm.run_device_data_cleanup(bay, body, require_farm=True)
        elif kind in {"farm_reboot", "admin_device_reboot"} and bay is not None:
            result = farm.reboot_slot(bay)
        elif kind in {
            "farm_airplane_mode",
            "admin_device_airplane",
            "devices_airplane_mode",
            "admin_live_airplane",
        } and bay is not None:
            result = farm.run_airplane_mode(bay, body)
        elif kind in {"farm_about_phone", "admin_device_about_phone"} and bay is not None:
            result = farm.about_phone_screenshot(bay)
        elif kind in {
            "farm_access_mode",
            "farm_access_mode_slot",
            "admin_device_access_mode",
        }:
            return self._handle_farm_access_mode(route, body)
        else:
            return False
        self._send_json(result.http_status, result.body)
        return True

    def _handle_service_post(self, route, payload: dict[str, Any]) -> bool:
        if route.kind == "farm_assign" and route.farm_bay is not None:
            assert self.farm_management_service is not None
            result = self.farm_management_service.assign_slot(route.farm_bay, payload)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "cleanup_verified" and route.farm_bay is not None:
            assert self.farm_management_service is not None
            result = self.farm_management_service.verify_cleanup(route.farm_bay, payload)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "farm_auto_cleanup" and route.farm_bay is not None:
            assert self.farm_management_service is not None
            result = self.farm_management_service.run_device_data_cleanup(
                route.farm_bay, payload, require_farm=True
            )
            self._send_json(result.http_status, result.body)
            return True
        if self._handle_farm_admin_device_op(route, payload):
            return True
        if route.kind == "rental_cancel" and route.rental_id:
            assert self.farm_management_service is not None
            ctx = self._auth_context()
            customer_id = ctx.user.user_id if ctx is not None and ctx.user is not None else ""
            result = self.farm_management_service.cancel_rental_for_customer(customer_id, route.rental_id)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "rental_end" and route.rental_id:
            assert self.farm_management_service is not None
            result = self.farm_management_service.end_rental(route.rental_id, explicit=True)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "slot_action" and route.slot_public_id and route.action:
            assert self.farm_management_service is not None
            result = self.farm_management_service.enqueue_action(
                route.slot_public_id,
                route.action,
                payload,
            )
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "slot_sms_send" and route.slot_public_id:
            assert self.slot_sms_service is not None
            result = self.slot_sms_service.enqueue_send(route.slot_public_id, payload)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "slot_esim" and route.slot_public_id:
            assert self.farm_management_service is not None
            ctx = self._auth_context()
            if ctx is not None and ctx.kind == "user" and ctx.user is not None:
                result = self.farm_management_service.assign_esim_for_user(
                    route.slot_public_id,
                    payload,
                    ctx.user.user_id,
                )
            else:
                result = self.farm_management_service.assign_slot_by_public_id(
                    route.slot_public_id,
                    payload,
                )
            self._send_json(result.http_status, result.body)
            return True
        return False

    def _handle_auth_post(self, route, payload: dict[str, Any]) -> bool:
        auth_kinds = PUBLIC_AUTH_POST | {"auth_logout", "auth_resend"}
        if route.kind not in auth_kinds:
            return False
        if self.auth_service is None:
            self._send_json(503, {"ok": False, "error": "auth_not_configured"})
            return True
        ip = self.client_address[0] if self.client_address else None
        user_agent = self.headers.get("User-Agent")
        email = payload.get("email") if isinstance(payload.get("email"), str) else None
        if route.kind == "auth_signup":
            if not self._rate_limit_auth("signup", email):
                return True
            result = self.auth_service.signup(payload, ip=ip, user_agent=user_agent)
            self._send_json(result.http_status, result.body, set_auth_cookie=result.access_token)
            return True
        if route.kind == "auth_login":
            if not self._rate_limit_auth("login", email):
                return True
            result = self.auth_service.login(payload, ip=ip, user_agent=user_agent)
            self._send_json(result.http_status, result.body, set_auth_cookie=result.access_token)
            return True
        if route.kind == "auth_logout":
            if not self._rate_limit_auth("logout", None):
                return True
            ctx = self._auth_context() or AuthContext(kind="none")
            result = self.auth_service.logout(ctx)
            self._send_json(result.http_status, result.body, set_auth_cookie="")
            return True
        if route.kind == "auth_forgot":
            if not self._rate_limit_auth("forgot", email):
                return True
            result = self.auth_service.forgot_password(payload)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "auth_reset":
            if not self._rate_limit_auth("reset", None):
                return True
            result = self.auth_service.reset_password(payload)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "auth_verify":
            result = self.auth_service.verify_email(payload)
            self._send_json(result.http_status, result.body)
            return True
        if route.kind == "auth_resend":
            ctx = self._auth_context() or AuthContext(kind="none")
            result = self.auth_service.resend_verification(ctx)
            self._send_json(result.http_status, result.body)
            return True
        return False

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._apply_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if self._handle_api_docs(path):
            return
        route = parse_route(path)
        if route is not None:
            if route.kind == "whmcs_sso":
                self._handle_whmcs_sso(payload=None)
                return
            if route.kind in PUBLIC_AUTH_POST or route.kind in {"auth_logout", "auth_resend"}:
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return
            if route.kind == "whmcs_webhook":
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return
            if route.kind == "billing_config":
                if self._handle_service_get(route):
                    return
                self._send_json(404, {"error": "not_found"})
                return
            if route.kind == "billing_credits":
                if self._handle_service_get(route):
                    return
                self._send_json(404, {"error": "not_found"})
                return
            ctx = self._authorize_route(route)
            if ctx is None:
                return
            if route.kind == "esim_qr_upload":
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return
            if route.kind in REMOTE_ACCESS_KINDS:
                self._handle_remote_access(route, ctx, None)
                return
            if route.kind in ADMIN_LIVE_ACCESS_KINDS:
                self._handle_admin_live_access(route, ctx, None)
                return
            if self._handle_service_get(route):
                return
            self._send_json(404, {"error": "not_found"})
            return
        if path == HEALTH_PATH:
            self._send_json(
                200,
                {
                    "ok": True,
                    "role": "vps",
                    "service": self.app_name,
                    "webhook_path": self.webhook_path,
                    "inbound_stored": self.inbound_store.count() if self.inbound_store else 0,
                },
            )
            return
        if path == FARM_STATUS_PATH:
            if not self.farm_agent_url or not self.farm_agent_token:
                self._send_json(
                    503,
                    {"ok": False, "error": "farm_agent_not_configured"},
                )
                return
            try:
                farm = call_farm_status_fetcher(self)
                if farm is None:
                    farm = fetch_farm_status(
                        self.farm_agent_url,
                        self.farm_agent_token,
                        self.request_timeout,
                    )
                if not isinstance(farm, dict):
                    farm = {"ok": False, "error": "farm_unreachable"}
                farm = overlay_farm_slot_identity(farm, self.slot_serial_map)
            except requests.RequestException as exc:
                # Live Tailscale failure with no snapshot. JSON 503 (not 502)
                # so nginx error_page 502 / Bad Gateway HTML is not used.
                self._send_json(
                    503,
                    {"ok": False, "error": "farm_unreachable", "detail": str(exc), "role": "vps"},
                )
                return
            except Exception as exc:
                logger.exception("farm_status_handler_failed")
                self._send_json(
                    503,
                    {"ok": False, "error": "farm_status_unavailable", "detail": str(exc), "role": "vps"},
                )
                return
            farm_ok = farm.get("ok") is True
            self._send_json(
                200,
                {"ok": farm_ok, "role": "vps", "farm": farm},
            )
            return
        if path == self.webhook_path:
            self._send_json(
                200,
                {"ok": True, "method": "GET", "hint": "POST VoidFix webhook to this path"},
            )
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        route = parse_route(path)
        if route is not None:
            if route.kind in {"auth_me", "auth_session", "billing_config", "billing_credits"}:
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return
            if route.kind == "whmcs_webhook":
                self._handle_whmcs_webhook()
                return
            if route.kind == "whmcs_sso":
                payload = self._read_json_body()
                if payload is None:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                self._handle_whmcs_sso(payload=payload)
                return
            ctx: AuthContext | None = None
            if route.kind not in PUBLIC_AUTH_POST:
                ctx = self._authorize_route(route)
                if ctx is None:
                    return
            if route.kind == "esim_qr_upload" and ctx is not None:
                self._handle_esim_qr_upload(route, ctx)
                return
            payload = self._read_json_body()
            if payload is None:
                self._send_json(400, {"error": "invalid_json"})
                return
            if route.kind in REMOTE_ACCESS_KINDS and ctx is not None:
                self._handle_remote_access(route, ctx, payload)
                return
            if route.kind in ADMIN_LIVE_ACCESS_KINDS and ctx is not None:
                self._handle_admin_live_access(route, ctx, payload)
                return
            if self._handle_auth_post(route, payload):
                return
            if self._handle_service_post(route, payload):
                return
            self._send_json(404, {"error": "not_found"})
            return
        if path != self.webhook_path:
            self._send_json(404, {"ok": False, "error": "not found"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        query = parse_qs(urlparse(self.path).query)
        provided_secret = (
            (query.get("secret") or [None])[0]
            or self.headers.get("X-Webhook-Secret")
            or self.headers.get("X-Voidfix-Webhook-Secret")
        )

        try:
            _check_webhook_secret(provided_secret, self.webhook_secret)
            payload = parse_inbound_http_body(raw, self.headers.get("Content-Type"))
            messages = parse_inbound_payload(payload)
        except WebhookBodyError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(401, {"ok": False, "error": str(exc)})
            return
        except SmsGatewayError as exc:
            self._send_json(422, {"ok": False, "error": str(exc)})
            return

        logger.info("webhook_received parsed_count=%s", len(messages))
        stored_ids: list[int] = []
        mapped_slots: list[int | None] = []
        dispatch_results: list[dict[str, Any]] = []
        for index, msg in enumerate(messages):
            slot_id = slot_for_voidfix_device(msg.device_id, self.device_map)
            mapped_slots.append(slot_id)
            row_id: int | None = None
            if self.inbound_store is not None:
                provider_id = provider_message_id_from_payload(payload, index)
                slot_public = (
                    public_id_for_farm_slot(int(slot_id)) if slot_id is not None else None
                )
                row_id, created = self.inbound_store.insert(
                    device_id=msg.device_id,
                    slot_id=slot_id,
                    from_number=msg.from_number,
                    body=msg.message,
                    payload=payload,
                    provider_message_id=provider_id,
                    slot_public_id=slot_public,
                )
                stored_ids.append(row_id)
                logger.info("inbound_stored row_id=%s slot=%s created=%s", row_id, slot_id, created)
                if created and slot_id is not None and self.tenant_store is not None:
                    inbound_id = provider_id or f"inbound-{row_id}"
                    self.tenant_store.record_message(
                        farm_slot_id=int(slot_id),
                        message_id=str(inbound_id),
                        direction="inbound",
                        phone_number=msg.from_number,
                        message_body=msg.message,
                        status="received",
                    )
                if created and slot_id is not None:
                    normalized = normalize_inbound_for_lovable(
                        msg,
                        farm_slot=slot_id,
                        provider_message_id=provider_id,
                    )
                    if self.lovable_inbound_url and self.lovable_inbound_secret:
                        threading.Thread(
                            target=deliver_inbound_to_lovable,
                            args=(
                                self.lovable_inbound_url,
                                self.lovable_inbound_secret,
                                normalized,
                            ),
                            kwargs={"timeout": self.request_timeout},
                            daemon=True,
                        ).start()
                    if self.farm_management_service is not None:
                        self.farm_management_service.record_event(
                            int(slot_id),
                            "inbound_sms_received",
                            "provider_message_id=" + (provider_id or "unknown"),
                        )
            if self.outbound_dispatcher is not None:
                dispatch_results.append(
                    self.outbound_dispatcher.process_inbound(
                        msg,
                        inbound_row_id=row_id,
                        inbound_slot=slot_id,
                        payload=payload,
                        index=index,
                    )
                )

        blocked = [
            row for row in dispatch_results if str(row.get("error") or row.get("reason") or "") == "rental_disabled"
        ]
        if blocked and len(blocked) == len(dispatch_results):
            body = error_body("rental_disabled")
            body.update(
                {
                    "parsed_count": len(messages),
                    "device_ids": [m.device_id for m in messages],
                    "mapped_slots": mapped_slots,
                    "stored_ids": stored_ids,
                    "dispatch": dispatch_results,
                }
            )
            self._send_json(403, body)
            return

        self._send_json(
            200,
            {
                "ok": True,
                "parsed_count": len(messages),
                "device_ids": [m.device_id for m in messages],
                "mapped_slots": mapped_slots,
                "stored_ids": stored_ids,
                "dispatch": dispatch_results,
            },
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--host",
        default=os.getenv("VPS_BACKEND_LISTEN_HOST", "127.0.0.1"),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("VPS_BACKEND_LISTEN_PORT", "8080")),
    )
    parser.add_argument(
        "--env-file",
        default=os.getenv("MOBI_RENT_ENV_FILE", str(ROOT / ".env")),
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from infrastructure.config import ConfigError, load_config

    env_path = Path(args.env_file)
    try:
        config = load_config(env_file=str(env_path) if env_path.exists() else None)
    except ConfigError as exc:
        logger.error("config: %s", exc)
        return 1

    device_map: dict[int, str] = {}
    map_path = config.voidfix_device_map_path
    if map_path:
        try:
            device_map = load_voidfix_device_map(
                Path(map_path) if not Path(map_path).is_absolute() else map_path
            )
        except VoidFixDeviceMapError as exc:
            logger.error("voidfix device map: %s", exc)
            return 1
    else:
        logger.warning("VOIDFIX_DEVICE_MAP_PATH unset; inbound slot mapping will be null")

    inbound_db = os.getenv(
        "INBOUND_MESSAGES_DB_PATH",
        str(ROOT / "logs" / "inbound_messages.sqlite"),
    )
    store = InboundMessageStore(Path(inbound_db))

    outbound_db = os.getenv(
        "OUTBOUND_JOBS_DB_PATH",
        str(ROOT / "logs" / "outbound_jobs.sqlite"),
    )
    job_store = OutboundJobStore(Path(outbound_db))
    farm_url = os.getenv("FARM_AGENT_URL") or None
    farm_token = os.getenv("FARM_AGENT_API_TOKEN") or None
    farm_client: FarmSmsClient | None = None
    if farm_url and farm_token:
        farm_client = FarmSmsClient(
            farm_url,
            farm_token,
            timeout_seconds=config.webhook_farm_dispatch_timeout_seconds,
        )
    dispatcher = WebhookOutboundDispatcher(
        job_store=job_store,
        farm_client=farm_client,
        max_dispatch_attempts=config.webhook_farm_dispatch_max_attempts,
        cleanup_store=None,
    )

    api_messages_db = os.getenv(
        "OUTBOUND_MESSAGES_DB_PATH",
        str(ROOT / "logs" / "outbound_api_messages.sqlite"),
    )
    message_store = OutboundMessageStore(Path(api_messages_db))
    # Optional local overlays only. Live inventory is Farm GET /agent/health
    # mapped_slots (see list_all_slots). VoidFix JSON is the SMS catalog;
    # VPS slot_map.json is a fallback if Farm omits serials — not required
    # to surface a newly onboarded box.
    slot_map_slots: set[int] = set()
    slot_serial_map: dict[int, str] = {}
    slot_map_path = Path(config.slot_map_path) if getattr(config, "slot_map_path", None) else ROOT / "slot_map.json"
    if slot_map_path.exists():
        from infrastructure.adb_slot_status import SlotMapError, load_slot_map

        try:
            slot_serial_map = dict(load_slot_map(slot_map_path))
            slot_map_slots = set(slot_serial_map)
        except SlotMapError as exc:
            logger.warning("known_slots: farm slot map unavailable (%s)", exc)
    known_slots = configured_static_slots(
        voidfix_slots=device_map.keys(),
        slot_map_slots=slot_map_slots,
    )
    logger.info("farm_known_slots_overlay=%s", sorted(known_slots))
    overrides = load_slot_public_id_overrides(os.getenv("SLOT_PUBLIC_ID_MAP_PATH"))

    def _fetch_farm_status_safe() -> dict[str, Any]:
        if not farm_url or not farm_token:
            return {"ok": False, "error": "farm_agent_not_configured"}
        # Raise on Tailscale/HTTP failure so FarmStatusSnapshot keeps last-good.
        return fetch_farm_status(farm_url, farm_token, config.request_timeout_seconds)

    farm_status_snapshot = FarmStatusSnapshot(
        _fetch_farm_status_safe,
        interval_seconds=float(os.getenv("FARM_STATUS_REFRESH_SECONDS") or FARM_STATUS_REFRESH_SECONDS),
        log=logger,
    )
    if farm_url and farm_token:
        farm_status_snapshot.start()

    def _farm_status() -> dict[str, Any]:
        return farm_status_snapshot.get()

    vps_jobs_db = os.getenv(
        "VPS_JOBS_DB_PATH",
        str(ROOT / "logs" / "vps_jobs.sqlite"),
    )
    vps_job_store = VpsJobStore(Path(vps_jobs_db))
    assignment_store = SlotAssignmentStore(Path(vps_jobs_db).with_name("slot_assignments.sqlite"))
    reservation_store = SlotReservationStore(Path(vps_jobs_db).with_name("slot_reservations.sqlite"))
    cleanup_store = DeviceCleanupStore(Path(vps_jobs_db).with_name("device_cleanup.sqlite"))
    event_store = SlotEventStore(Path(vps_jobs_db).with_name("slot_events.sqlite"))
    farm_task_client: FarmTaskClient | None = None
    if farm_url and farm_token:
        farm_task_client = FarmTaskClient(
            farm_url,
            farm_token,
            timeout_seconds=config.webhook_farm_dispatch_timeout_seconds,
        )
    gateway, tenant_store = _auth_and_tenant_from_env()
    job_worker = VpsJobWorker(
        job_store=vps_job_store,
        assignment_store=assignment_store,
        event_store=event_store,
        farm_task_client=farm_task_client,
        auth_store=tenant_store,
        running_stale_seconds=config.webhook_farm_dispatch_timeout_seconds,
    )
    job_worker.start()
    mgmt_rate = VpsRateLimiter(
        per_slot_limit=int(os.getenv("VPS_MGMT_RATE_LIMIT_PER_SLOT", "20")),
        global_limit=int(os.getenv("VPS_MGMT_RATE_LIMIT_GLOBAL", "200")),
    )
    heartbeat_interval = float(os.getenv("VPS_FARM_HEARTBEAT_INTERVAL_SECONDS", "30"))
    status_store = SlotStatusStore(Path(vps_jobs_db).with_name("slot_status.sqlite"))
    heartbeat_poller = FarmHeartbeatPoller(
        farm_status_fetcher=_farm_status,
        status_store=status_store,
        event_store=event_store,
        known_farm_slots=known_slots,
        interval_seconds=heartbeat_interval,
    )
    heartbeat_poller.start()
    auth_prefixes = tuple(
        p.strip()
        for p in (os.getenv("VPS_ESIM_ALLOWED_URL_PREFIXES") or "").split(",")
        if p.strip()
    )
    auth_service: AuthService | None = None
    if gateway is not None:
        storage_prefix = f"{gateway.project_url}/storage/v1/object/"
        if storage_prefix not in auth_prefixes:
            auth_prefixes = auth_prefixes + (storage_prefix,)
        auth_service = AuthService(
            supabase=gateway,
            tenant=tenant_store,
            jwt_secret=(os.getenv("SUPABASE_JWT_SECRET") or "").strip(),
            access_ttl_seconds=int(os.getenv("VPS_AUTH_ACCESS_TOKEN_TTL_SECONDS", "3600")),
            admin_user_ids=frozenset(getattr(config, "vps_admin_user_ids", ()) or ()),
        )
    farm_management_service = VpsFarmManagementService(
        job_store=vps_job_store,
        assignment_store=assignment_store,
        reservation_store=reservation_store,
        event_store=event_store,
        job_worker=job_worker,
        farm_status_fetcher=_farm_status,
        known_farm_slots=known_slots,
        slot_id_overrides=overrides,
        default_box=os.getenv("FARM_DEFAULT_BOX", "POD_01"),
        rate_limiter=mgmt_rate,
        status_store=status_store,
        heartbeat_interval_seconds=heartbeat_interval,
        auth_store=tenant_store,
        esim_url_prefixes=auth_prefixes,
        cleanup_store=cleanup_store,
        farm_task_client=farm_task_client,
        slot_serial_map=slot_serial_map,
        preferred_next_slot_ids=getattr(config, "preferred_next_slot_ids", (21,)),
    )

    sms_rate_limiter = VpsRateLimiter(
        per_slot_limit=int(os.getenv("VPS_SMS_RATE_LIMIT_PER_SLOT", "10")),
        global_limit=int(os.getenv("VPS_SMS_RATE_LIMIT_GLOBAL", "120")),
    )
    slot_sms_service = VpsSlotSmsService(
        message_store=message_store,
        farm_client=farm_client,
        farm_status_fetcher=_farm_status,
        known_farm_slots=known_slots,
        slot_id_overrides=overrides,
        rate_limiter=sms_rate_limiter,
        max_dispatch_attempts=config.webhook_farm_dispatch_max_attempts,
        event_recorder=event_store.append,
        tenant_store=tenant_store,
        cleanup_store=cleanup_store,
    )

    remote_access_service, remote_access_store = _build_remote_access_service(
        config,
        tenant_store=tenant_store,
        farm_task_client=farm_task_client,
        farm_status_fetcher=_farm_status,
        event_store=event_store,
        esim_url_prefixes=auth_prefixes,
        db_path=Path(vps_jobs_db).with_name("remote_access_sessions.sqlite"),
        cleanup_store=cleanup_store,
    )
    if remote_access_service is not None:
        farm_management_service.set_remote_access(remote_access_service)
    admin_live_access_service, admin_live_access_store = _build_admin_live_access_service(
        config,
        farm_task_client=farm_task_client,
        farm_status_fetcher=_farm_status,
        event_store=event_store,
        assignment_store=assignment_store,
        cleanup_store=cleanup_store,
        db_path=Path(vps_jobs_db).with_name("admin_live_access_sessions.sqlite"),
        remote_platform=getattr(remote_access_service, "_platform", None)
        if remote_access_service is not None
        else None,
        slot_public_id_overrides=overrides,
    )
    if remote_access_service is not None and admin_live_access_service is not None:
        admin_live_access_service._stream_queue = remote_access_service._stream_queue

    def _after_heartbeat_poll() -> None:
        if remote_access_service is not None:
            remote_access_service.sweep_stale_sessions()
        if admin_live_access_service is not None:
            admin_live_access_service.sweep_stale_sessions()
        farm_management_service.sweep_ended_rentals()

    heartbeat_poller.set_after_poll(_after_heartbeat_poll)

    Handler.app_name = config.app_name
    Handler.webhook_path = _env_webhook_path()
    Handler.webhook_secret = config.voidfix_webhook_secret
    Handler.device_map = device_map
    Handler.inbound_store = store
    dispatcher._cleanup = cleanup_store
    Handler.outbound_dispatcher = dispatcher
    Handler.farm_agent_url = farm_url
    Handler.farm_agent_token = farm_token
    Handler.farm_status_fetcher = _farm_status
    Handler.farm_service_token = os.getenv("FARM_SERVICE_TOKEN") or None
    Handler.slot_sms_service = slot_sms_service
    farm_management_service.start_inventory_snapshot(
        interval_seconds=float(os.getenv("FARM_STATUS_REFRESH_SECONDS") or FARM_STATUS_REFRESH_SECONDS),
    )
    from application.stream_bandwidth import register_snapshot

    register_snapshot(farm_status_snapshot)
    register_snapshot(getattr(farm_management_service, "_inventory_snapshot", None))
    Handler.farm_management_service = farm_management_service
    Handler.slot_serial_map = slot_serial_map
    Handler.auth_service = auth_service
    Handler.tenant_store = tenant_store
    Handler.remote_access_service = remote_access_service
    Handler.admin_live_access_service = admin_live_access_service
    Handler.admin_live_access_rate_limiter = VpsRateLimiter(
        per_slot_limit=int(os.getenv("VPS_ADMIN_LIVE_ACCESS_RATE_LIMIT_PER_SLOT", "30")),
        global_limit=int(os.getenv("VPS_ADMIN_LIVE_ACCESS_RATE_LIMIT_GLOBAL", "200")),
    )
    Handler.auth_rate_limiter = AuthRateLimiter(
        limit=int(os.getenv("VPS_AUTH_RATE_LIMIT", "10")),
        window_seconds=float(os.getenv("VPS_AUTH_RATE_WINDOW_SECONDS", "60")),
        max_keys=int(os.getenv("VPS_AUTH_RATE_MAX_KEYS", "4096")),
    )
    Handler.allowed_origins = _parse_allowed_origins(os.getenv("VPS_ALLOWED_ORIGINS", ""))
    Handler.auth_cookie_name = os.getenv("VPS_AUTH_COOKIE_NAME") or None
    Handler.auth_cookie_secure = os.getenv("VPS_AUTH_COOKIE_SECURE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    Handler.lovable_inbound_url = os.getenv("LOVABLE_INBOUND_WEBHOOK_URL") or None
    Handler.lovable_inbound_secret = os.getenv("LOVABLE_INBOUND_WEBHOOK_HMAC_SECRET") or None
    Handler.request_timeout = config.request_timeout_seconds
    lovable_billing_client = lovable_client_from_env()
    credit_wallet_store: CreditWalletStore | None = None
    if lovable_billing_client is not None:
        billing_wallet: Any = LovableCreditWallet(lovable_billing_client)
    else:
        credit_wallet_store = CreditWalletStore(Path(vps_jobs_db).with_name("credit_wallets.sqlite"))
        billing_wallet = credit_wallet_store
    Handler.whmcs_billing_service = WhmcsBillingService(
        identifier=config.whmcs_webhook_identifier,
        secret=config.whmcs_webhook_secret,
        wallet=billing_wallet,
        store_url=config.whmcs_store_url,
        cart_url=config.whmcs_store_cart_url,
    )
    from application.whmcs_sso import WhmcsSsoService

    Handler.whmcs_sso_service = WhmcsSsoService(
        secret=getattr(config, "mobi_rent_sso_secret", None),
        tenant_store=tenant_store,
    )
    # Phone activate/terminate mutate live Supabase user_credits via Lovable only.
    if lovable_billing_client is not None:
        farm_management_service.set_credit_billing(Handler.whmcs_billing_service)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    logger.info(
        "VPS backend http://%s:%s (health %s, farm proxy %s, webhook %s, docs %s, openapi %s)",
        args.host,
        args.port,
        HEALTH_PATH,
        FARM_STATUS_PATH,
        Handler.webhook_path,
        SWAGGER_UI_PATH,
        OPENAPI_JSON_PATH,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("shutting down")
    finally:
        # Stop background workers (bounded join) before closing the stores they write to.
        heartbeat_poller.stop(join_timeout=SHUTDOWN_JOIN_TIMEOUT_SECONDS)
        job_worker.stop(join_timeout=SHUTDOWN_JOIN_TIMEOUT_SECONDS)
        farm_status_snapshot.stop(join_timeout=SHUTDOWN_JOIN_TIMEOUT_SECONDS)
        farm_management_service.stop_inventory_snapshot(join_timeout=SHUTDOWN_JOIN_TIMEOUT_SECONDS)
        store.close()
        job_store.close()
        message_store.close()
        vps_job_store.close()
        assignment_store.close()
        reservation_store.close()
        cleanup_store.close()
        event_store.close()
        status_store.close()
        if remote_access_store is not None:
            remote_access_store.close()
        if admin_live_access_store is not None:
            admin_live_access_store.close()
        if credit_wallet_store is not None:
            credit_wallet_store.close()
        if tenant_store is not None:
            tenant_store.close()
    return 0


def _build_remote_access_service(
    config: Any,
    *,
    tenant_store: Any,
    farm_task_client: FarmTaskClient | None,
    farm_status_fetcher: Any,
    event_store: SlotEventStore,
    esim_url_prefixes: tuple[str, ...],
    db_path: Path,
    cleanup_store: Any = None,
) -> tuple[RemoteAccessService | None, Any]:
    """GADS remote access. Serials come from SLOT_MAP_PATH; isolation is one workspace per bay."""
    if not getattr(config, "remote_access_poc_enabled", False):
        return None, None
    from infrastructure.adb_slot_status import SlotMapError, load_slot_map
    from infrastructure.gads_remote_access import gads_platform_from_config
    from infrastructure.gads_workspaces import merge_workspace_map, resolve_gads_workspace_map
    from infrastructure.remote_access_store import RemoteAccessSessionStore

    allowed = tuple(getattr(config, "remote_access_poc_slot_ids", ()) or ())
    map_path = Path(config.slot_map_path) if config.slot_map_path else ROOT / "slot_map.json"
    try:
        full_map = load_slot_map(map_path)
    except SlotMapError as exc:
        logger.error("remote_access: slot map unavailable (%s); POC routes will return 403", exc)
        full_map = {}
    file_map = resolve_gads_workspace_map(getattr(config, "remote_access_workspace_map_path", None))
    workspaces = merge_workspace_map(
        file_map,
        fallback_slot1=getattr(config, "remote_access_workspace_id", None),
    )
    platform = gads_platform_from_config(config)
    if platform is None:
        logger.error(
            "remote_access: REMOTE_ACCESS_PLATFORM_URL / ADMIN_USERNAME / ADMIN_PASSWORD / WORKSPACE_ID "
            "incomplete; POC routes will return 503"
        )
    store = RemoteAccessSessionStore(db_path)
    interrupted = store.reconcile_interrupted_prepares()
    if interrupted:
        logger.info("remote_access_prepare_reconciled count=%s", interrupted)
    service = RemoteAccessService(
        enabled=True,
        allowed_slot_ids=allowed,
        slot_device_map=full_map,
        platform=platform,
        store=store,
        tenant_store=tenant_store,
        farm_task_client=farm_task_client,
        farm_status_fetcher=farm_status_fetcher,
        workspace_map=workspaces,
        gads_slot_ids=getattr(config, "remote_access_slot_ids", None),
        prepare_slot_ids=getattr(config, "remote_access_prepare_slot_ids", None),
        observe_slot_ids=getattr(config, "remote_access_observe_slot_ids", None),
        event_recorder=event_store.append,
        esim_url_prefixes=esim_url_prefixes,
        session_ttl_minutes=int(getattr(config, "remote_access_session_ttl_minutes", 60)),
        reboot_timeout_seconds=float(getattr(config, "remote_access_reboot_timeout_seconds", 180.0)),
        voidfix_android_package=getattr(config, "voidfix_android_package", None),
        session_restrictions=bool(getattr(config, "customer_session_restrictions", True)),
        slot_msisdn_map_path=getattr(config, "slot_msisdn_map_path", None),
        cleanup_store=cleanup_store,
    )
    prepare_ids = getattr(config, "remote_access_prepare_slot_ids", None)
    observe_ids = getattr(config, "remote_access_observe_slot_ids", None)
    logger.warning(
        "remote_access ENABLED workspaces=%s prepare=%s observe=%s mapped=%s",
        sorted(workspaces),
        "gads-enabled" if prepare_ids is None else sorted(prepare_ids),
        "gads-enabled" if observe_ids is None else sorted(observe_ids),
        sorted(full_map),
    )
    return service, store


def _build_admin_live_access_service(
    config: Any,
    *,
    farm_task_client: FarmTaskClient | None,
    farm_status_fetcher: Any = None,
    event_store: SlotEventStore,
    assignment_store: SlotAssignmentStore,
    cleanup_store: DeviceCleanupStore,
    db_path: Path,
    remote_platform: Any = None,
    slot_public_id_overrides: dict[str, int] | None = None,
) -> tuple[AdminLiveAccessService | None, Any]:
    """Admin live view. Reuses GADS hub credentials; never grants a rental user."""
    admin_ids = tuple(getattr(config, "vps_admin_user_ids", ()) or ())
    flag = bool(getattr(config, "admin_live_access_enabled", False))
    # Explicit flag or configured admin UUIDs. Customer POC alone does not enable this.
    if not flag and not admin_ids:
        return None, None
    from infrastructure.adb_slot_status import SlotMapError, load_slot_map
    from infrastructure.admin_live_access_store import AdminLiveAccessStore
    from infrastructure.gads_remote_access import gads_platform_from_config
    from infrastructure.gads_workspaces import merge_workspace_map, resolve_gads_workspace_map

    map_path = Path(config.slot_map_path) if config.slot_map_path else ROOT / "slot_map.json"
    try:
        full_map = load_slot_map(map_path)
    except SlotMapError as exc:
        logger.error("admin_live_access: slot map unavailable (%s)", exc)
        full_map = {}
    file_map = resolve_gads_workspace_map(getattr(config, "remote_access_workspace_map_path", None))
    workspaces = merge_workspace_map(
        file_map,
        fallback_slot1=getattr(config, "remote_access_workspace_id", None),
    )
    platform = remote_platform if remote_platform is not None else gads_platform_from_config(config)
    if platform is None:
        logger.error("admin_live_access: GADS platform is not configured; routes will return 503")
    store = AdminLiveAccessStore(db_path)
    service = AdminLiveAccessService(
        enabled=True,
        slot_device_map=full_map,
        platform=platform,
        store=store,
        farm_task_client=farm_task_client,
        farm_status_fetcher=farm_status_fetcher,
        event_recorder=event_store.append if event_store is not None else None,
        assignment_store=assignment_store,
        cleanup_store=cleanup_store,
        session_ttl_minutes=int(getattr(config, "admin_live_access_ttl_minutes", 15)),
        gads_slot_ids=None,
        workspace_map=workspaces,
        slot_public_id_overrides=slot_public_id_overrides,
    )
    logger.info(
        "admin_live_access ENABLED mapped=%s workspaces=%s",
        sorted(full_map),
        sorted(workspaces),
    )
    return service, store


if __name__ == "__main__":
    raise SystemExit(main())
