"""Rate limit por (project, hostname) com janela deslizante no Redis (task_10 / ADR-006).

Substitui o limite global do Traefik por limites granulares na borda da API,
conforme §1 da arquitetura: busca 30/min, escrita 60/min, burst 10/10s. Reaproveita
o Redis já presente. Falha do Redis => fail-open (não derruba requisições).

Consultas de memória (MCP search/list e APIs de leitura) são isentas — processo crítico.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Callable, Optional, Tuple

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from app.utils.identity import resolve_hostname

logger = logging.getLogger(__name__)

_SKIP_PREFIXES = ("/health", "/live", "/metrics", "/docs", "/openapi", "/redoc", "/admin")
_AUTH_PREFIX = "/api/v1/auth/"
_MCP_PREFIX = "/mcp/"
_UI_CLIENT = "openmemory-ui"
# POST bodies that only read state — never throttled.
_READ_POST_SUFFIXES = (
    "/api/v1/memories/shared-filter",
    "/api/v1/memories/filter",
    "/v3/memories/search/",
    "/v3/memories/list/",
)
_MCP_READ_TOOLS = frozenset(
    {
        "search_memory",
        "list_memories",
        "get_memory",
        "get_memories",
        "search_memories",
        "peek",
        "list_entities",
    }
)
_MCP_WRITE_TOOLS = frozenset(
    {
        "add_memories",
        "add_memory",
        "update_memory",
        "delete_memories",
        "delete_memory",
        "delete_all_memories",
        "delete_entities",
        "remember",
        "mark_obsolete",
    }
)
_MCP_SKIP_LIMIT_METHODS = frozenset({"initialize", "notifications/initialized", "tools/list", "ping"})


class RedisSlidingWindowLimiter:
    """Janela deslizante via sorted set: membros são timestamps dentro da janela."""

    def __init__(self, redis_url: Optional[str] = None, *, client=None, clock: Callable[[], float] = time.time):
        self._redis_url = redis_url if redis_url is not None else os.getenv("REDIS_URL")
        self._client = client
        self._clock = clock
        self._disabled = client is None and not self._redis_url

    def _redis(self):
        if self._disabled:
            return None
        if self._client is None:
            try:
                import redis

                self._client = redis.from_url(self._redis_url, decode_responses=True)
                self._client.ping()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis indisponível; rate limit em fail-open: %s", exc)
                self._disabled = True
                return None
        return self._client

    def allow(self, key: str, limit: int, window: int) -> Tuple[bool, int]:
        """Retorna ``(permitido, retry_after_segundos)``. Fail-open em erro/sem Redis."""
        r = self._redis()
        if r is None:
            return True, 0
        now = self._clock()
        zkey = f"rl:{key}"
        try:
            r.zremrangebyscore(zkey, 0, now - window)
            count = r.zcard(zkey)
            if count >= limit:
                oldest = r.zrange(zkey, 0, 0, withscores=True)
                retry = window
                if oldest:
                    retry = int(window - (now - oldest[0][1])) + 1
                return False, max(retry, 1)
            r.zadd(zkey, {f"{now}:{uuid.uuid4().hex}": now})
            r.expire(zkey, window)
            return True, 0
        except Exception as exc:  # noqa: BLE001
            logger.warning("rate limit erro (fail-open): %s", exc)
            return True, 0


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _restore_request_body(request: Request, body: bytes) -> None:
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request._receive = receive  # noqa: SLF001


def _path_is_read_post(path: str) -> bool:
    norm = path.rstrip("/") or "/"
    return any(norm.endswith(suffix.rstrip("/")) for suffix in _READ_POST_SUFFIXES)


def _is_critical_memory_read(request: Request, mcp_category: Optional[str]) -> bool:
    """Consultas de memória não passam por rate limit (crítico para agentes)."""
    path = request.url.path
    if path.startswith(_MCP_PREFIX):
        if mcp_category is None:
            return True
        if mcp_category == "search":
            return True
    if _path_is_read_post(path):
        return True
    if request.method in ("GET", "HEAD") and "/memories" in path:
        return True
    return False


def _mcp_rpc_category(body: bytes) -> Optional[str]:
    """``search`` = leitura MCP, ``write`` = escrita MCP, ``None`` = handshake."""
    if not body:
        return "search"
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "search"
    method = payload.get("method")
    if method in _MCP_SKIP_LIMIT_METHODS:
        return None
    if method != "tools/call":
        return "search"
    tool = (payload.get("params") or {}).get("name")
    if tool in _MCP_READ_TOOLS:
        return "search"
    if tool in _MCP_WRITE_TOOLS:
        return "write"
    return "search"


def _is_trusted_ui_rest(request: Request) -> bool:
    """Painel web interno — não aplicar cota de agentes MCP."""
    if request.headers.get("x-client-name", "").strip() != _UI_CLIENT:
        return False
    return not request.url.path.startswith(_MCP_PREFIX)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Aplica limites por (project, hostname) + burst por hostname."""

    def __init__(self, app, *, limiter: Optional[RedisSlidingWindowLimiter] = None):
        super().__init__(app)
        self._limiter = limiter or RedisSlidingWindowLimiter()
        self._search_per_min = _env_int("RL_SEARCH_PER_MIN", 30)
        self._write_per_min = _env_int("RL_WRITE_PER_MIN", 60)
        self._burst = _env_int("RL_BURST", 10)
        self._burst_window = _env_int("RL_BURST_WINDOW", 10)
        self._auth_per_min = _env_int("RL_AUTH_PER_MIN", 10)
        self._auth_poll_per_min = _env_int("RL_AUTH_POLL_PER_MIN", 60)

    @staticmethod
    def _scope(request: Request) -> Tuple[str, str]:
        client_name = request.headers.get("x-client-name", "").strip()
        if client_name == _UI_CLIENT:
            return "default", f"ui:{client_name}"

        hostname = request.headers.get("x-hostname")
        if not hostname:
            parts = [p for p in request.url.path.split("/") if p]
            hostname = parts[-1] if "mcp" in parts else None
        hostname = resolve_hostname(hostname)
        project = request.headers.get("x-project") or request.query_params.get("project") or "default"
        return project, hostname

    def _limit_for(self, request: Request, *, mcp_category: Optional[str] = None) -> Tuple[str, int]:
        path = request.url.path.rstrip("/") or "/"
        # Endpoints de login (Google, device flow, onboarding): limite per-IP
        # conservador para dificultar brute-force sem quebrar o polling do device
        # flow (a UI consulta a cada ``interval`` — default 5s ⇒ 12 req/min).
        if path.startswith(_AUTH_PREFIX) and request.method == "POST":
            if path.endswith("/google/device/poll"):
                return "auth", self._auth_poll_per_min
            return "auth", self._auth_per_min
        if request.method in ("GET", "HEAD"):
            return "search", self._search_per_min
        if mcp_category == "write":
            return "write", self._write_per_min
        if mcp_category == "search" or _path_is_read_post(path):
            return "search", self._search_per_min
        return "write", self._write_per_min

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if any(path.startswith(p) for p in _SKIP_PREFIXES):
            return await call_next(request)

        if _is_trusted_ui_rest(request) and not (
            path.startswith(_AUTH_PREFIX) and request.method == "POST"
        ):
            return await call_next(request)

        mcp_category: Optional[str] = None
        if path.startswith(_MCP_PREFIX) and request.method == "POST":
            body = await request.body()
            _restore_request_body(request, body)
            mcp_category = _mcp_rpc_category(body)

        if _is_critical_memory_read(request, mcp_category):
            return await call_next(request)

        project, hostname = self._scope(request)
        category, limit = self._limit_for(request, mcp_category=mcp_category)
        if category == "auth":
            client = request.client
            ip = client.host if client is not None else "unknown"
            forwarded = request.headers.get("x-forwarded-for", "")
            if forwarded:
                ip = forwarded.split(",")[0].strip() or ip
            hostname = f"ip:{ip}"
            project = "auth"
            burst_limit = limit
            ok, retry = self._limiter.allow(f"auth:{hostname}", limit, 60)
            if not ok:
                return _too_many(retry)
            return await call_next(request)

        burst_limit = (
            _env_int("RL_UI_BURST", 120)
            if hostname.startswith("ui:")
            else self._burst
        )
        ok_burst, retry_b = self._limiter.allow(f"burst:{hostname}", burst_limit, self._burst_window)
        if not ok_burst:
            return _too_many(retry_b)

        ok, retry = self._limiter.allow(f"{category}:{project}:{hostname}", limit, 60)
        if not ok:
            return _too_many(retry)
        return await call_next(request)


def _too_many(retry_after: int) -> JSONResponse:
    """429 with actionable body so MCP/agents can wait and retry the write."""
    retry = max(int(retry_after), 1)
    return JSONResponse(
        status_code=429,
        content={
            "detail": "rate limit exceeded",
            "retry_after_sec": retry,
            "error": "rate_limit_exceeded",
        },
        headers={"Retry-After": str(retry)},
    )
