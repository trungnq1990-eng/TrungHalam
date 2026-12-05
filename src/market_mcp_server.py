import json
import logging
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import feedparser
import httpx
import yaml
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

# Ghi toàn bộ log ra stderr để giữ sạch stdout cho stdio transport
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("vn_market_mcp")

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
mcp = FastMCP("vn_market_mcp")


class NewsFetchInput(BaseModel):
    folder_filter: Literal["ALL", "Vietnam_Equities_and_Macro", "Crypto_and_DeFi", "Global_Macro_and_Trade"] = "ALL"
    min_score: int = Field(default=55, ge=0, le=150)
    max_items: int = Field(default=30, ge=1, le=100)


class SopRatioInput(BaseModel):
    sector: Literal["CARGO", "INDUSTRIAL_PARK", "HYDROPOWER"]
    ticker: str
    current_value: float
    prior_year_value: float
    revenue_vnd_bn: float | None = None
    pat_vnd_bn: float | None = None
    confirmed_leased_ha: float | None = None
    remaining_commercial_ha: float | None = None
    source_name: str
    cut_off_date: str


class ThesisHealthInput(BaseModel):
    ticker: str = Field(..., description="Mã cổ phiếu hoặc tài sản Crypto (VD: SCS, SIP, SHP, BTC)")
    pillar_1_score: int = Field(..., ge=0, le=100, description="Trụ cột vận hành cốt lõi (50%)")
    pillar_2_score: int = Field(..., ge=0, le=100, description="Trụ cột biên lợi nhuận / dòng tiền (30%)")
    pillar_3_score: int = Field(..., ge=0, le=100, description="Trụ cột xúc tác / định giá (20%)")
    source_tier: Literal["Tier 1 Verified", "Actual - Single", "Proxy", "Tier 4 Media"]
    last_verified_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    evidence_note: str = Field(..., min_length=5)


def evaluate_supertake_thesis_health(payload: ThesisHealthInput) -> dict[str, Any]:
    """Tính điểm Health_Score (50/30/20), kiểm tra Time-Decay 45/60 ngày và khóa FALSIFY nếu thiếu Tier 1."""
    today_vn = datetime.now(VN_TZ).date()
    verified_dt = date.fromisoformat(payload.last_verified_date)
    days_since_verify = max(0, (today_vn - verified_dt).days)

    health_score = round(
        payload.pillar_1_score * 0.50
        + payload.pillar_2_score * 0.30
        + payload.pillar_3_score * 0.20
    )

    if days_since_verify > 60:
        decay_status = "CRITICAL_STALE"
    elif days_since_verify > 45:
        decay_status = "STALE_REVIEW"
    else:
        decay_status = "FRESH"

    if health_score >= 75 and decay_status == "FRESH":
        thesis_state = "STRENGTHEN"
    elif health_score < 40:
        thesis_state = "FALSIFY" if payload.source_tier == "Tier 1 Verified" else "WEAKEN"
    elif decay_status in ("STALE_REVIEW", "CRITICAL_STALE"):
        thesis_state = "STALE_REVIEW"
    else:
        thesis_state = "HOLD_NEUTRAL"

    return {
        "ticker": payload.ticker.upper(),
        "thesis_state": thesis_state,
        "health_score": health_score,
        "pillars": {
            "p1_50pct": payload.pillar_1_score,
            "p2_30pct": payload.pillar_2_score,
            "p3_20pct": payload.pillar_3_score,
        },
        "last_verified_date": payload.last_verified_date,
        "days_since_verify": days_since_verify,
        "decay_status": decay_status,
        "source_tier": payload.source_tier,
        "evidence_note": payload.evidence_note,
        "evaluated_at_ict": datetime.now(VN_TZ).isoformat(),
    }


def _load_opml_urls(opml_path: str, folder_filter: str) -> list[dict[str, str]]:
    tree = ET.parse(opml_path)
    feeds: list[dict[str, str]] = []
    for folder in tree.getroot().findall("./body/outline"):
        fname = folder.attrib.get("text", "")
        if folder_filter != "ALL" and fname != folder_filter:
            continue
        for item in folder.findall("./outline[@type='rss']"):
            url = item.attrib.get("xmlUrl", "").strip()
            if url:
                feeds.append({"folder": fname, "source": item.attrib.get("title", fname), "url": url})
    return feeds


def _score_text(title: str, summary: str, rules: dict[str, Any]) -> tuple[int, list[str], list[str]]:
    haystack = f"{title} {summary}".lower()
    matched_tickers: list[str] = []
    matched_buckets: list[str] = []
    max_score = 0

    for bname, bcfg in rules.get("watchlist_buckets", {}).items():
        b_tickers: list[str] = []
        base = int(bcfg.get("base_weight", 40))
        for ent in bcfg.get("entities", []):
            t = ent["ticker"]
            for alias in ent.get("aliases", [t]):
                ac = alias.strip().lower()
                hit = bool(re.search(rf"\b{re.escape(ac)}\b", haystack)) if len(ac) <= 4 else (ac in haystack)
                if hit:
                    b_tickers.append(t)
                    base = max(base, int(ent.get("weight_override", base)))
                    break
        if not b_tickers:
            continue
        score = base
        matched_buckets.append(bname)
        matched_tickers.extend(b_tickers)
        for boost in bcfg.get("catalyst_boosts", []):
            if any(kw.lower() in haystack for kw in boost.get("keywords", [])):
                score += int(boost.get("bonus", 0))
        for noise in bcfg.get("noise_penalties", []):
            if any(kw.lower() in haystack for kw in noise.get("keywords", [])):
                score += int(noise.get("penalty", 0))
        max_score = max(max_score, score)

    return max_score, list(dict.fromkeys(matched_tickers)), list(dict.fromkeys(matched_buckets))


@mcp.tool()
async def fetch_and_score_market_news(params: NewsFetchInput) -> str:
    """Quét RSS từ user_sources.opml và chấm điểm ưu tiên P0/P1 theo watchlist_scoring_rules.yaml."""
    opml_path = os.getenv("RSS_OPML_PATH", "config/user_sources.opml")
    rules_path = os.getenv("WATCHLIST_RULES_PATH", "config/watchlist_scoring_rules.yaml")
    rules = yaml.safe_load(Path(rules_path).read_text(encoding="utf-8"))
    feeds = _load_opml_urls(opml_path, params.folder_filter)

    items: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for feed in feeds:
            try:
                resp = await client.get(feed["url"])
                if resp.status_code != 200:
                    continue
                parsed = feedparser.parse(resp.text)
                for entry in parsed.entries[:20]:
                    title = getattr(entry, "title", "").strip()
                    summary = re.sub(r"<[^>]+>", " ", getattr(entry, "summary", ""))
                    score, tickers, buckets = _score_text(title, summary, rules)
                    if score >= params.min_score and tickers:
                        items.append(
                            {
                                "score": score,
                                "priority": "P0" if score >= 80 else "P1",
                                "tickers": tickers,
                                "buckets": buckets,
                                "title": title,
                                "link": getattr(entry, "link", ""),
                                "source": feed["source"],
                                "verification_status": "Tier 4 Media - Pending Tier 1 Cross-Check",
                            }
                        )
            except Exception as exc:
                logger.warning("Lỗi đọc feed %s: %s", feed["source"], exc)

    items.sort(key=lambda x: x["score"], reverse=True)
    return json.dumps(
        {
            "cut_off_ict": datetime.now(VN_TZ).isoformat(),
            "total_matched": len(items),
            "items": items[: params.max_items],
        },
        ensure_ascii=False,
    )


@mcp.tool()
def compute_sop_financial_ratios(params: SopRatioInput) -> str:
    """Tính chỉ số YoY, PAT/ton (Cargo) hoặc Lease Conversion (KCN) kèm nhãn nguồn chuẩn SOP."""
    yoy_pct = round(((params.current_value / params.prior_year_value) - 1.0) * 100, 2) if params.prior_year_value else None
    result: dict[str, Any] = {
        "ticker": params.ticker.upper(),
        "sector": params.sector,
        "yoy_pct": yoy_pct,
        "source_name": params.source_name,
        "cut_off_date": params.cut_off_date,
        "data_label": "Calculated (from Actual)",
    }

    if params.sector == "CARGO" and params.pat_vnd_bn is not None and params.current_value > 0:
        result["pat_per_ton_mn_vnd"] = round((params.pat_vnd_bn * 1000) / params.current_value, 2)
    if params.sector == "INDUSTRIAL_PARK" and params.confirmed_leased_ha and params.remaining_commercial_ha:
        result["lease_conversion_pct"] = round((params.confirmed_leased_ha / params.remaining_commercial_ha) * 100, 2)

    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def evaluate_investment_thesis_signal(params: ThesisHealthInput) -> str:
    """Chấm điểm Supertake Health_Score (50/30/20) và kiểm tra Time-Decay 45/60 ngày."""
    return json.dumps(evaluate_supertake_thesis_health(params), ensure_ascii=False)


@mcp.tool()
def read_investment_tracker_sheet(tab_name: Literal["Thesis_Tracker", "Broker_Reports"] = "Thesis_Tracker") -> str:
    """Đọc dữ liệu từ Google Sheets Thesis_Tracker hoặc Broker_Reports (fallback JSON nếu chưa cấu hình Sheet ID)."""
    sheet_id = os.getenv("INVESTMENT_SHEET_ID", "").strip()
    if not sheet_id:
        return json.dumps(
            {
                "status": "unconfigured_sheet_id",
                "tab": tab_name,
                "note": "Thiết lập biến môi trường INVESTMENT_SHEET_ID để đọc trực tiếp từ Google Sheets.",
                "rows": [],
            },
            ensure_ascii=False,
        )

    import gspread
    from google.auth import default as google_auth_default

    creds, _ = google_auth_default(scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    gc = gspread.authorize(creds)
    worksheet = gc.open_by_key(sheet_id).worksheet(tab_name)
    records = worksheet.get_all_records()
    return json.dumps(
        {
            "status": "ok",
            "tab": tab_name,
            "read_at_ict": datetime.now(VN_TZ).isoformat(),
            "rows": records,
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    transport = os.getenv("MCP_TRANSPORT", "stdio")
    if transport == "streamable-http":
        mcp.settings.host = "0.0.0.0"
        mcp.settings.port = int(os.getenv("PORT", "8080"))
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")