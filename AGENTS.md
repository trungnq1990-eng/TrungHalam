# AGENTS.md — Secure A2A & Remote MCP Multi-Asset Market Intelligence

> **LOCKED PREFIX FOR ALL CODING & RUNTIME AGENTS**
> Mọi coding agent (Coordinator, Worker, Verifier) và runtime sub-agent phải tuân thủ nghiêm ngặt các bất biến kiến trúc, bảo mật, SOP dữ liệu và cổng kiểm thử dưới đây trước khi sửa đổi mã nguồn hoặc đề xuất merge.

---

## 1. Bản đồ Hệ thống & Phân chia Phạm vi (Worktree Boundaries)

- `src/secure_genkit_a2a_server.py`: A2A v1.0 Gateway (`Starlette` + `a2a-sdk` + `genkit`), Dual-JWKS Auth Middleware, Redis Token-Bucket Rate Limiter và `McpToolRbacMiddleware`.
- `src/market_mcp_server.py`: FastMCP Server (`vn_market_mcp`) xử lý RSS scoring, chỉ số tài chính/vận hành chuẩn SOP và Google Sheets `Thesis_Tracker` / `Broker_Reports`.
- `src/model_armor_guard.py`: Lớp kiểm duyệt bất đồng bộ Google Cloud Model Armor (`SanitizeUserPrompt` & `SanitizeModelResponse`).
- `src/notification_dispatcher.py`: Bộ phân phối bản tin đa kênh sang Telegram Bot API (`< 4,000` chars/chunk) và Gmail SMTP.
- `scripts/tier0_catalyst_radar.py`: Radar Tầng 0 chạy 0-token mỗi 30 phút, chỉ đánh thức A2A Server khi phát hiện sự kiện `P0 >= 80`.
- `config/user_sources.opml` & `config/watchlist_scoring_rules.yaml`: Cấu hình nguồn tin RSS và luật chấm điểm ưu tiên cho **17 mã CK VN cốt lõi**, **9 nhóm ngành mở rộng (~98 mã)** và **5 tài sản Crypto (`BTC, AAVE, OKB, OKSOL, 2Z`)**.
- `terraform/*.tf` & `.github/workflows/deploy-a2a.yml`: Hạ tầng Cloud Run v2, Memorystore Redis, Model Armor, Cloud Scheduler và CI/CD qua Workload Identity Federation (WIF).
- `tests/test_*.py`: Bộ kiểm thử tự động bắt buộc chạy qua trước mọi thay đổi.

---

## 2. Bất biến Bảo mật & Phân quyền RBAC (Hard Security Guardrails)

1. **Chống Leo thang Đặc quyền qua Gateway (`Dual-JWKS Precedence`):**
   - Trong `JWTAuthMiddleware`, luôn kiểm tra `X-A2A-Auth: Bearer <APP_JWT>` **trước** `Authorization: Bearer <GOOGLE_ID_TOKEN>`. Không bao giờ để token định danh Service Account ở tầng Cloud Run IAM tự động nâng quyền của người dùng cuối lên `admin`.
   - Mọi `CallerPrincipal` lưu trong `contextvars.ContextVar` bắt buộc phải gọi `.reset()` trong khối `finally`.
2. **Kiểm soát RBAC theo `skill_id` (`Zero-Trust Tool Execution`):**
   - Mọi tool nội bộ phải bọc `@require_scope("skill:<id>")`; mọi tool gọi qua Remote MCP (`vn_market_mcp/*`, `quantdinger_mcp/*`) phải đi qua `McpToolRbacMiddleware.wrap_tool()` **trước khi** phát sinh network call rời khỏi container.
   - **Khóa cứng Giao dịch Thật (`No Live Execution`):** Bất kỳ tên tool nào chứa từ khóa `execute_order`, `place_order`, `submit_trade`, `withdraw`, `transfer` phải bị ném `ScopePermissionError` ngay lập tức, kể cả với vai trò `admin`.
3. **Bảo vệ Chống Prompt Injection (`Model Armor`):**
   - Mọi input từ người dùng/webhook phải qua `ModelArmorGuard.sanitize_user_prompt()` trước khi gửi tới Vertex AI; nội dung thô từ RSS/bên thứ ba phải qua `sanitize_model_response()` để chặn Indirect Prompt Injection.
4. **An toàn Container & Bí mật:**
   - Dockerfile bắt buộc chạy dưới user non-root (`UID 10001`). Tuyệt đối không hardcode API key, App Password, private key `.pem` hay token vào mã nguồn; mọi secret phải đọc từ Google Secret Manager.

---

## 3. Luật Nghiệp vụ Đầu tư & Data SOP (`investment-data-sop`)

1. **Phân tầng Xác minh Nguồn (`Source Tiering`):**
   - Gắn nhãn trạng thái cho mọi số liệu: `Actual - Verified`, `Actual - Single source`, `Calculated`, `Proxy`, `Analyst estimate`, hoặc `Unverified`.
   - Tuyệt đối không tự điền số còn thiếu; nếu thiếu dữ liệu gốc từ EVN/NSMO, SCSC, FIA hoặc BCTC VAS, phải ghi rõ trạng thái thiếu dữ liệu và hạ mức `Confidence`.
2. **Khóa Chống Nhiễu & Tách Bạch Tiểu Ngành:**
   - **Cargo (`SCS`, `NCT`) vs. Hàng không (`ACV`, `SGN`, `SAS`, `VJC`, `HVN`):** Nghiêm cấm dùng lưu lượng hành khách hoặc tin khuyến mãi vé bay để chấm điểm hay thay thế cho sản lượng tấn hàng hóa (`cargo_tonnage_mt`).
   - **KCN & Cao su chuyển đổi (`SIP`, `VRG`, `VGC`, `NTC`, `PHR`, `SZB`, `DPR`):** Tin `MOU` / khảo sát chỉ xếp vào `pipeline`; chỉ đưa vào `confirmed backlog` khi có `GCNĐKĐT` hoặc hợp đồng bàn giao đất (`Cross-check Score >= 4/5`). Mã `VGC` phải được chống trùng lặp (`deduplicate`) giữa nhóm KCN và nhóm Gelex.
   - **Thủy điện (`SHP`, `CHP`, `GHC`, ...):** Tách bạch `Q về hồ` / mực nước hồ (`Actual`) khỏi lượng mưa dự báo 7–14 ngày (`Proxy`).
   - **9 Nhóm Ngành Mở Rộng (~98 mã):** Áp dụng nghiêm ngặt **Exception-Based Triage** — chỉ xuất dòng chi tiết trong bản tin 17:00 cho các mã có tin đạt `P0 (>= 80)` hoặc `P1 (>= 55)`; gom các mã còn lại thành 1 dòng tóm tắt.
3. **Quy tắc Supertake (`Health_Score` & `Time-Decay`):**
   - `Health_Score = round(Pillar_1 * 0.5 + Pillar_2 * 0.3 + Pillar_3 * 0.2)`.
   - Nếu `Days_Since_Verify > 45` (`STALE_REVIEW`) hoặc `> 60` (`CRITICAL_STALE`), tự động hạ trạng thái luận điểm sang `STALE_REVIEW`.
   - **Khóa cứng `FALSIFY`:** Chỉ cho phép chuyển trạng thái sang `FALSIFY` khi `Source_Tier == "Tier 1 Verified"`. Nếu chỉ có tin báo chí (`Tier 4 Media`), chỉ được hạ tối đa xuống `WEAKEN`.
4. **Chiến lược Tiết kiệm Token (`Tầng 0 -> Tầng 1 -> Tầng 2`):**
   - `scripts/tier0_catalyst_radar.py` chạy 100% bằng Python thuần (**0 token LLM**), chỉ gọi A2A Server khi có sự kiện `P0 >= 80` chưa nằm trong Redis dedupe cache.
   - Đặt toàn bộ quy tắc SOP và schema cố định lên đầu prompt (**Locked Prefix**) để tận dụng *Implicit Context Caching*.

---

## 4. Cổng Kiểm thử & Quy chuẩn Bàn giao

- **Python Lint & Unit Tests:**
  ```bash
  ruff check src scripts tests
  MODEL_ARMOR_TEMPLATE_NAME="" JWT_ISSUER="[https://auth.example.com](https://auth.example.com)" JWT_AUDIENCE="a2a-secure-analyst" pytest -v --tb=short