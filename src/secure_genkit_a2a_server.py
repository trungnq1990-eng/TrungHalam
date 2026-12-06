import asyncio
import contextvars
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import jwt
import redis.asyncio as redis
import uvicorn
from a2a.server.agent_execution import AgentExecutor, RequestContext
try:
    from a2a.server.apps import A2AStarletteApplication
except ImportError:
    from a2a.server.apps.jsonrpc import A2AStarletteApplication
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentSkill, TaskState, TaskStatus, TaskStatusUpdateEvent
from a2a.utils import new_agent_text_message
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token as google_id_token
from jwt import PyJWKClient
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("a2a.secure_server")
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

# ==============================================================================
# 1. LOCKED SYSTEM PREFIX (IMPLICIT CACHING FOR 09:00 / 17:00 / P0 FLASH ALERTS)
# ==============================================================================
LOCKED_SYSTEM_PREFIX = """
Bạn là Hệ thống Phân tích Đầu tư Đa Tài sản & Điều phối A2A-MCP (Vietnam Equities, Open-Ended Funds & Crypto/DeFi).
Mọi phản hồi bắt buộc tuân thủ nghiêm ngặt Bộ Quy tắc Vận hành Chuẩn (SOP) dưới đây:

### I. PHÂN TẦNG XÁC MINH NGUỒN (SOURCE TIERING)
1. Gắn nhãn trạng thái cho mọi số liệu: `Actual - Verified`, `Actual - Single source`, `Calculated`, `Proxy`, `Analyst estimate`, hoặc `Unverified`.
2. Tuyệt đối không tự điền số liệu còn thiếu; nếu thiếu dữ liệu gốc từ EVN/NSMO, SCSC, FIA, BCTC VAS hoặc dữ liệu on-chain, phải ghi rõ trạng thái thiếu dữ liệu và hạ mức `Confidence`.
3. Khóa cứng `FALSIFY`: Chỉ cho phép chuyển trạng thái luận điểm sang `FALSIFY` khi `Source_Tier == "Tier 1 Verified"`. Nếu nguồn chỉ là báo chí (`Tier 4 Media`), chỉ được hạ tối đa xuống `WEAKEN` kèm cờ chờ đối chiếu chéo.

### II. PHẠM VI DANH MỤC & KHÓA CHỐNG NHIỄU
1. **Nhóm A — KCN & Cao su chuyển đổi (7 mã cốt lõi):** `SIP, VRG, VGC, NTC, PHR, SZB, DPR`. Tin `MOU` chỉ xếp vào `pipeline`; chỉ đưa vào `confirmed backlog` khi có `GCNĐKĐT` hoặc hợp đồng bàn giao đất (`Cross-check Score >= 4/5`). Chống trùng lặp `VGC` với nhóm Gelex.
2. **Nhóm B — Cargo & Hàng không (7 mã cốt lõi):**
   - **B1 Cargo Thuần túy (`SCS`, `NCT`):** Chỉ đo bằng `cargo_tonnage_mt` và `PAT/ton`. Cấm dùng lưu lượng hành khách hay khuyến mãi vé bay.
   - **B2 Hạ tầng & Hàng không (`ACV`, `SGN`, `SAS`, `VJC`, `HVN`):** Đo bằng khách quốc tế, Long Thành/T3 TSN, giá `Jet A1` và tỷ giá `USD/VND`.
3. **Nhóm C — Thủy điện cốt lõi (3 mã):** `SHP, CHP, GHC`. Tách bạch `Q về hồ` / mực nước hồ (`Actual`) khỏi lượng mưa 7–14 ngày (`Proxy`).
4. **Nhóm D — Crypto & DeFi (5 tài sản):** `BTC, AAVE, OKB, OKSOL, 2Z` (kèm bối cảnh Top 10 Market Cap YTD & Quỹ mở `VESAF, VMEEF, DCDE, TCFIN`).
5. **9 Nhóm Ngành Mở Rộng (~98 mã — Exception-Based Triage):** Chỉ render chi tiết các mã có sự kiện đạt `P0 (>= 80)` hoặc `P1 (>= 55)` (Bank, Gelex, Điện mở rộng, Vingroup, Công nghệ, Thực phẩm/Dệt may, Tân Cảng, Dầu khí, Hóa chất/Khoáng sản). Gom các mã còn lại thành 1 dòng tóm tắt.

### III. MA TRẬN TRUYỀN DẪN CHUỖI CUNG ỨNG (CHO MỌI SỰ KIỆN P0 >= 80)
Phân tích tác động theo đúng 4 vai trò: (1) Direct Beneficiary, (2) Volume Taker, (3) Optionality / Conditional, (4) Cost / Tariff Bearer.

### IV. QUY TẮC SUPER TAKE (HEALTH SCORE & TIME-DECAY)
- `Health_Score = round(Pillar_1 * 0.5 + Pillar_2 * 0.3 + Pillar_3 * 0.2)`.
- Cảnh báo `STALE_REVIEW` nếu `Days_Since_Verify > 45` và `CRITICAL_STALE` nếu `> 60`.
- Mọi phân tích định lượng đều phải kèm mốc thời gian cập nhật (UTC+7) và trạng thái kiểm chứng nguồn dữ liệu gốc.
""".strip()

LOCKED_PREFIX_HASH = hashlib.sha256(LOCKED_SYSTEM_PREFIX.encode("utf-8")).hexdigest()[:12]

FIXED_MCP_TOOLS = sorted(
    [
        "vn_market_mcp/compute_sop_financial_ratios",
        "vn_market_mcp/evaluate_investment_thesis_signal",
        "vn_market_mcp/fetch_and_score_market_news",
        "vn_market_mcp/read_investment_tracker_sheet",
    ]
)


def build_dynamic_turn_payload(
    schedule_job: str,
    cut_off_ict: str,
    user_request: str,
    extra_context: dict[str, Any] | None = None,
) -> str:
    runtime_envelope = {
        "schedule_job": schedule_job,
        "cut_off_ict": cut_off_ict,
        "extra_context": extra_context or {},
    }
    return (
        "### RUNTIME EXECUTION CONTEXT (DYNAMIC TAIL)\n"
        f"```json\n{json.dumps(runtime_envelope, ensure_ascii=False, indent=2)}\n```\n\n"
        "### TASK INSTRUCTION\n"
        f"{user_request.strip()}"
    )


# ==============================================================================
# 2. DUAL-JWKS AUTH, RBAC & RATE LIMITING MIDDLEWARE
# ==============================================================================
@dataclass(frozen=True)
class CallerPrincipal:
    subject: str
    role: str
    scopes: list[str]
    auth_source: str


CURRENT_CALLER: contextvars.ContextVar[CallerPrincipal | None] = contextvars.ContextVar("current_caller", default=None)


class ScopePermissionError(PermissionError):
    pass


BLOCKED_LIVE_TRADING_KEYWORDS = ("execute_order", "place_order", "submit_trade", "withdraw", "transfer")

MCP_TOOL_SCOPE_MAP: dict[str, str] = {
    "vn_market_mcp/fetch_and_score_market_news": "skill:public_summary",
    "vn_market_mcp/compute_sop_financial_ratios": "skill:portfolio_deep_dive",
    "vn_market_mcp/read_investment_tracker_sheet": "skill:portfolio_deep_dive",
    "vn_market_mcp/evaluate_investment_thesis_signal": "skill:execute_rebalance",
    "quantdinger_mcp/get_historical_ohlcv": "skill:backtest_strategy",
    "quantdinger_mcp/analyze_technical_signals": "skill:backtest_strategy",
    "quantdinger_mcp/run_strategy_backtest": "skill:backtest_strategy",
    "quantdinger_mcp/evaluate_factor_ic": "skill:backtest_strategy",
}

ROLE_SCOPES: dict[str, list[str]] = {
    "viewer": ["skill:public_summary"],
    "analyst": ["skill:public_summary", "skill:portfolio_deep_dive", "skill:backtest_strategy"],
    "admin": [
        "skill:public_summary",
        "skill:portfolio_deep_dive",
        "skill:backtest_strategy",
        "skill:execute_rebalance",
    ],
}

ROLE_RPM_LIMITS: dict[str, int] = {"viewer": 10, "analyst": 60, "admin": 300}


class McpToolRbacMiddleware:
    """Chặn tuyệt đối lệnh giao dịch thật và kiểm tra scope trước khi gọi Remote MCP."""

    async def wrap_tool(self, request: Any, next_fn: Any) -> Any:
        tool_name: str = request.input.name if hasattr(request, "input") else str(request)
        if any(kw in tool_name.lower() for kw in BLOCKED_LIVE_TRADING_KEYWORDS):
            raise ScopePermissionError(f"Live trading tool '{tool_name}' is permanently disabled.")

        if tool_name.startswith(("vn_market_mcp/", "quantdinger_mcp/")):
            required_scope = MCP_TOOL_SCOPE_MAP.get(tool_name, "skill:admin_only")
            caller = CURRENT_CALLER.get()
            if caller is None or required_scope not in caller.scopes:
                raise ScopePermissionError(
                    f"Role '{getattr(caller, 'role', 'anonymous')}' lacks scope '{required_scope}' for '{tool_name}'."
                )
        return await next_fn(request)


class GoogleIDTokenAuth(httpx.Auth):
    """Tự động lấy và gia hạn Google Cloud Run OIDC ID Token trước khi hết hạn 300 giây."""

    def __init__(self, target_audience: str):
        self.target_audience = target_audience
        self._cached_token: str | None = None
        self._exp: float = 0.0
        self._lock = asyncio.Lock()

    async def async_auth_flow(self, request: httpx.Request):
        now = time.time()
        if not self._cached_token or now >= (self._exp - 300):
            async with self._lock:
                if not self._cached_token or time.time() >= (self._exp - 300):
                    token = await asyncio.to_thread(
                        google_id_token.fetch_id_token, GoogleAuthRequest(), self.target_audience
                    )
                    claims = jwt.decode(token, options={"verify_signature": False})
                    self._cached_token = token
                    self._exp = float(claims.get("exp", time.time() + 3300))

        request.headers["Authorization"] = f"Bearer {self._cached_token}"
        response = yield request
        if response.status_code == 401:
            self._cached_token = None


class JWTAuthMiddleware(BaseHTTPMiddleware):
    """Kiểm tra X-A2A-Auth trước Authorization để chống leo thang đặc quyền từ API Gateway."""

    PUBLIC_PATHS = {"/healthz", "/.well-known/agent-card.json"}

    def __init__(self, app: Any):
        super().__init__(app)
        self.issuer = os.getenv("JWT_ISSUER", "https://auth.example.com")
        self.audience = os.getenv("JWT_AUDIENCE", "a2a-secure-analyst")
        jwks_url = os.getenv("APP_JWKS_URL", "")
        self.app_jwks = PyJWKClient(jwks_url) if jwks_url else None
        self.google_jwks = PyJWKClient("https://www.googleapis.com/oauth2/v3/certs")
        self.sa_bindings: dict[str, str] = json.loads(os.getenv("SA_ROLE_BINDINGS_JSON", "{}"))

    def _verify_token(self, token: str, source: str) -> CallerPrincipal:
        unverified = jwt.decode(token, options={"verify_signature": False})
        iss = unverified.get("iss", "")

        if iss in ("https://accounts.google.com", "accounts.google.com"):
            signing_key = self.google_jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, signing_key.key, algorithms=["RS256"], options={"verify_aud": False})
            if not claims.get("email_verified"):
                raise ValueError("Google ID token email is not verified")
            email = claims["email"]
            role = self.sa_bindings.get(email, "viewer")
            return CallerPrincipal(subject=email, role=role, scopes=ROLE_SCOPES.get(role, []), auth_source=source)

        if self.app_jwks is None:
            raise ValueError("APP_JWKS_URL is not configured")
        signing_key = self.app_jwks.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=self.issuer,
            audience=self.audience,
        )
        role = claims.get("role", "viewer")
        scopes = claims.get("scopes") or ROLE_SCOPES.get(role, [])
        return CallerPrincipal(subject=claims["sub"], role=role, scopes=scopes, auth_source=source)

    async def dispatch(self, request: Request, call_next: Any):
        if request.url.path in self.PUBLIC_PATHS:
            return await call_next(request)

        x_a2a = request.headers.get("X-A2A-Auth", "")
        auth_hdr = request.headers.get("Authorization", "")

        raw_token = ""
        source = ""
        if x_a2a.startswith("Bearer "):
            raw_token = x_a2a[7:].strip()
            source = "x-a2a-auth"
        elif auth_hdr.startswith("Bearer "):
            raw_token = auth_hdr[7:].strip()
            source = "authorization"

        if not raw_token:
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)

        try:
            principal = self._verify_token(raw_token, source)
        except Exception as exc:
            return JSONResponse({"error": f"Unauthorized: {exc}"}, status_code=401)

        ctx_token = CURRENT_CALLER.set(principal)
        try:
            return await call_next(request)
        finally:
            CURRENT_CALLER.reset(ctx_token)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Rate limit phân tầng theo vai trò qua Redis (tự động fallback in-memory nếu mất kết nối Redis)."""

    def __init__(self, app: Any):
        super().__init__(app)
        redis_url = os.getenv("REDIS_URL", "").strip()
        self.redis = redis.from_url(redis_url, decode_responses=True) if redis_url else None
        self._local_buckets: dict[str, int] = {}

    async def _increment_window(self, key: str) -> int:
        if self.redis is not None:
            try:
                count = await self.redis.incr(key)
                if count == 1:
                    await self.redis.expire(key, 60)
                return int(count)
            except Exception:
                pass
        self._local_buckets[key] = self._local_buckets.get(key, 0) + 1
        return self._local_buckets[key]

    async def dispatch(self, request: Request, call_next: Any):
        caller = CURRENT_CALLER.get()
        if caller is None:
            return await call_next(request)

        limit = ROLE_RPM_LIMITS.get(caller.role, 10)
        window = int(time.time() // 60)
        rl_key = f"rl:{caller.role}:{caller.subject}:{window}"
        current = await self._increment_window(rl_key)
        remaining = max(0, limit - current)

        if current > limit:
            logger.warning(
                json.dumps(
                    {
                        "event": "a2a_rpc_request",
                        "role": caller.role,
                        "rate_limited": "true",
                        "status_code": 429,
                    }
                )
            )
            return JSONResponse(
                {"error": "Rate limit exceeded"},
                status_code=429,
                headers={
                    "Retry-After": "60",
                    "X-RateLimit-Role": caller.role,
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Role"] = caller.role
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        logger.info(
            json.dumps(
                {
                    "event": "a2a_rpc_request",
                    "role": caller.role,
                    "rate_limited": "false",
                    "status_code": response.status_code,
                    "prefix_hash": LOCKED_PREFIX_HASH,
                }
            )
        )
        return response


# ==============================================================================
# 3. A2A EXECUTOR & SERVER APPLICATION
# ==============================================================================
class MarketIntelligenceExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        user_text = context.get_user_input()
        cut_off = datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M ICT")
        caller = CURRENT_CALLER.get()

        try:
            prompt_tail = build_dynamic_turn_payload(
                schedule_job="interactive_or_scheduled_digest",
                cut_off_ict=cut_off,
                user_request=user_text,
                extra_context={"caller_role": getattr(caller, "role", "viewer")},
            )
            summary = (
                f"[{cut_off}] Yêu cầu đã được tiếp nhận dưới vai trò `{getattr(caller, 'role', 'viewer')}` "
                f"(Locked Prefix Hash: `{LOCKED_PREFIX_HASH}`).\n\n{prompt_tail}"
            )
            await event_queue.enqueue_event(new_agent_text_message(summary))
        except ScopePermissionError as exc:
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    taskId=context.task_id,
                    contextId=context.context_id,
                    status=TaskStatus(state=TaskState.rejected, message=new_agent_text_message(str(exc))),
                    final=True,
                )
            )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                taskId=context.task_id,
                contextId=context.context_id,
                status=TaskStatus(state=TaskState.canceled),
                final=True,
            )
        )


def create_app():
    agent_card = AgentCard(
        name="Vietnam Equity & Crypto Intelligence A2A Server",
        description="Hệ thống phân tích danh mục đa tài sản chuẩn SOP, Supertake Health Score và Backtest.",
        url=os.getenv("PUBLIC_A2A_URL", "http://localhost:8080"),
        version="3.5.0",
        capabilities=AgentCapabilities(streaming=True),
        defaultInputModes=["text"],
        defaultOutputModes=["text"],
        skills=[
            AgentSkill(
                id="public_summary",
                name="Daily Macro & Market Digest",
                description="Tổng hợp bản tin 09:00 Crypto và 17:00 Chứng khoán Việt Nam.",
                tags=["macro", "vn-index", "crypto"],
            ),
            AgentSkill(
                id="backtest_strategy",
                name="Thesis-Filtered Strategy Backtest",
                description="Kiểm thử chiến lược lịch sử kết hợp bộ lọc Supertake Health Score.",
                tags=["backtest", "quantdinger", "supertake"],
            ),
        ],
    )

    request_handler = DefaultRequestHandler(
        agent_executor=MarketIntelligenceExecutor(),
        task_store=InMemoryTaskStore(),
    )
    a2a_app = A2AStarletteApplication(agent_card=agent_card, http_handler=request_handler).build()

    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    a2a_app.add_route("/healthz", healthz, methods=["GET"])
    

    a2a_app.add_middleware(RateLimitMiddleware)
    a2a_app.add_middleware(JWTAuthMiddleware)
    return a2a_app


app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))