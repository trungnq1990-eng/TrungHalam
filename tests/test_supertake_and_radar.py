import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import fakeredis.aioredis
import pytest
import yaml

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "src"))
sys.path.insert(0, str(ROOT_DIR / "scripts"))

from market_mcp_server import ThesisHealthInput, evaluate_supertake_thesis_health  # noqa: E402
from secure_genkit_a2a_server import (  # noqa: E402
    CURRENT_CALLER,
    FIXED_MCP_TOOLS,
    LOCKED_SYSTEM_PREFIX,
    CallerPrincipal,
    McpToolRbacMiddleware,
    ScopePermissionError,
    build_dynamic_turn_payload,
)
from tier0_catalyst_radar import is_already_processed, parse_opml_feeds, run_radar_scan, score_article  # noqa: E402

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def test_supertake_health_score_strengthen_when_fresh():
    today_str = datetime.now(VN_TZ).date().isoformat()
    res = evaluate_supertake_thesis_health(
        ThesisHealthInput(
            ticker="scs",
            pillar_1_score=84,
            pillar_2_score=80,
            pillar_3_score=75,
            source_tier="Tier 1 Verified",
            last_verified_date=today_str,
            evidence_note="Sản lượng hàng quốc tế SCSC tăng 12% YoY.",
        )
    )
    assert res["ticker"] == "SCS"
    assert res["health_score"] == 81
    assert res["decay_status"] == "FRESH"
    assert res["thesis_state"] == "STRENGTHEN"


def test_supertake_time_decay_overrides_to_stale_review():
    stale_date = (datetime.now(VN_TZ).date() - timedelta(days=50)).isoformat()
    res = evaluate_supertake_thesis_health(
        ThesisHealthInput(
            ticker="SHP",
            pillar_1_score=80,
            pillar_2_score=80,
            pillar_3_score=80,
            source_tier="Tier 1 Verified",
            last_verified_date=stale_date,
            evidence_note="Lưu lượng nước về hồ Đa M'bri kỳ trước.",
        )
    )
    assert res["decay_status"] == "STALE_REVIEW"
    assert res["thesis_state"] == "STALE_REVIEW"


def test_supertake_blocks_falsify_without_tier1_verified():
    today_str = datetime.now(VN_TZ).date().isoformat()
    payload = ThesisHealthInput(
        ticker="SIP",
        pillar_1_score=30,
        pillar_2_score=35,
        pillar_3_score=30,
        source_tier="Tier 4 Media",
        last_verified_date=today_str,
        evidence_note="Tin đồn báo chí chưa xác minh.",
    )
    assert evaluate_supertake_thesis_health(payload)["thesis_state"] == "WEAKEN"
    tier1_res = evaluate_supertake_thesis_health(payload.model_copy(update={"source_tier": "Tier 1 Verified"}))
    assert tier1_res["thesis_state"] == "FALSIFY"


def test_locked_prefix_is_immutable_and_tools_sorted():
    assert len(LOCKED_SYSTEM_PREFIX) >= 2500
    assert not re.search(r"\b202\d-\d{2}-\d{2}\b", LOCKED_SYSTEM_PREFIX)
    assert FIXED_MCP_TOOLS == sorted(FIXED_MCP_TOOLS)
    tail = build_dynamic_turn_payload("morning_crypto_digest", "2026-12-05 09:00 ICT", "Chạy bản tin sáng")
    assert "2026-12-05 09:00 ICT" in tail


@pytest.mark.asyncio
async def test_mcp_rbac_blocks_viewer_and_live_trading():
    middleware = McpToolRbacMiddleware()

    class DummyReq:
        def __init__(self, name: str):
            self.input = type("Input", (), {"name": name})()

    async def dummy_next(req):
        return {"ok": True}

    tok = CURRENT_CALLER.set(CallerPrincipal("u1", "viewer", ["skill:public_summary"], "jwt"))
    try:
        with pytest.raises(ScopePermissionError):
            await middleware.wrap_tool(DummyReq("quantdinger_mcp/run_strategy_backtest"), dummy_next)
    finally:
        CURRENT_CALLER.reset(tok)

    tok_admin = CURRENT_CALLER.set(CallerPrincipal("admin1", "admin", ["skill:backtest_strategy"], "jwt"))
    try:
        with pytest.raises(ScopePermissionError):
            await middleware.wrap_tool(DummyReq("quantdinger_mcp/execute_order"), dummy_next)
    finally:
        CURRENT_CALLER.reset(tok_admin)


def test_tier0_scoring_and_passenger_noise_filter():
    rules = yaml.safe_load((ROOT_DIR / "config" / "watchlist_scoring_rules.yaml").read_text(encoding="utf-8"))
    now_utc = datetime.now(timezone.utc)

    score_aave, tickers_aave, _, _ = score_article(
        title="Aave DAO approves fee switch governance proposal",
        summary="Protocol revenue sharing activated.",
        published_dt=now_utc - timedelta(hours=1),
        rules=rules,
    )
    assert score_aave >= 80
    assert "AAVE" in tickers_aave

    score_noise, _, _, _ = score_article(
        title="SCSC thông báo vé máy bay 0 đồng khuyến mãi vé bay dịp lễ",
        summary="Ưu đãi hành khách nội địa.",
        published_dt=now_utc - timedelta(hours=1),
        rules=rules,
    )
    assert score_noise < 55


@pytest.mark.asyncio
async def test_tier0_redis_deduplication_and_zero_token_skip(tmp_path, monkeypatch):
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    assert await is_already_processed("hash-1", fake_redis, tmp_path / "none.json") is False
    assert await is_already_processed("hash-1", fake_redis, tmp_path / "none.json") is True
    await fake_redis.aclose()

    opml_file = tmp_path / "sources.opml"
    opml_file.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <opml version="2.0"><body>
          <outline text="Crypto_and_DeFi">
            <outline type="rss" text="MockFeed" xmlUrl="https://mock.local/rss"/>
          </outline>
        </body></opml>""",
        encoding="utf-8",
    )
    assert len(parse_opml_feeds(str(opml_file), allowed_folders=["Crypto_and_DeFi"])) == 1

    monkeypatch.setenv("RSS_OPML_PATH", str(opml_file))
    monkeypatch.setenv("WATCHLIST_RULES_PATH", str(ROOT_DIR / "config" / "watchlist_scoring_rules.yaml"))
    monkeypatch.setenv("TIER0_SEEN_FILE", str(tmp_path / "seen.json"))
    monkeypatch.delenv("REDIS_URL", raising=False)

    class DummyResp:
        status_code = 200
        text = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>M</title>
        <item><title>Bitcoin moves sideways</title><link>https://mock.local/1</link><description>Quiet</description></item>
        </channel></rss>"""

    with (
        patch("tier0_catalyst_radar.httpx.AsyncClient.get", new=AsyncMock(return_value=DummyResp())),
        patch("tier0_catalyst_radar.trigger_a2a_flash_alert", new=AsyncMock()) as mock_trigger,
    ):
        await run_radar_scan()
        mock_trigger.assert_not_awaited()