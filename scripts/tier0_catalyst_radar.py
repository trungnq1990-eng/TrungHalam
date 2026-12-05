import asyncio
import hashlib
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import feedparser
import httpx
import redis.asyncio as redis
import yaml
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s - %(message)s")
logger = logging.getLogger("tier0.catalyst_radar")
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


@dataclass
class ScoredCatalyst:
    article_id: str
    title: str
    link: str
    feed_source: str
    published_utc: str
    score: int
    tier: str
    matched_tickers: list[str]
    matched_buckets: list[str]
    matched_tags: list[str]


def parse_opml_feeds(opml_path: str, allowed_folders: list[str] | None = None) -> list[dict[str, str]]:
    tree = ET.parse(opml_path)
    feeds: list[dict[str, str]] = []
    for folder in tree.getroot().findall("./body/outline"):
        folder_name = folder.attrib.get("text", "")
        if allowed_folders and folder_name not in allowed_folders:
            continue
        for item in folder.findall("./outline[@type='rss']"):
            xml_url = item.attrib.get("xmlUrl", "").strip()
            if xml_url:
                feeds.append(
                    {
                        "folder": folder_name,
                        "source": item.attrib.get("title") or item.attrib.get("text", "Unknown"),
                        "url": xml_url,
                    }
                )
    return feeds


def _parse_entry_time(entry: Any) -> datetime:
    if getattr(entry, "published_parsed", None):
        return datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
    if getattr(entry, "updated_parsed", None):
        return datetime(*entry.updated_parsed[:6], tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def score_article(
    title: str,
    summary: str,
    published_dt: datetime,
    rules: dict[str, Any],
) -> tuple[int, list[str], list[str], list[str]]:
    haystack = f"{title} {summary}".lower()
    age_hours = (datetime.now(timezone.utc) - published_dt).total_seconds() / 3600.0
    if age_hours > 24:
        return 0, [], [], []

    matched_tickers: list[str] = []
    matched_buckets: list[str] = []
    matched_tags: list[str] = []
    max_score = 0

    for bucket_name, bucket_cfg in rules.get("watchlist_buckets", {}).items():
        bucket_tickers: list[str] = []
        base_weight = int(bucket_cfg.get("base_weight", 40))

        for entity in bucket_cfg.get("entities", []):
            ticker = entity["ticker"]
            hit = False
            for alias in entity.get("aliases", [ticker]):
                alias_clean = alias.strip().lower()
                if len(alias_clean) <= 4:
                    if re.search(rf"\b{re.escape(alias_clean)}\b", haystack):
                        hit = True
                        break
                elif alias_clean in haystack:
                    hit = True
                    break
            if hit:
                bucket_tickers.append(ticker)
                base_weight = max(base_weight, int(entity.get("weight_override", base_weight)))

        if not bucket_tickers:
            continue

        score = base_weight
        matched_buckets.append(bucket_name)
        matched_tickers.extend(bucket_tickers)

        for boost in bucket_cfg.get("catalyst_boosts", []):
            if any(kw.lower() in haystack for kw in boost.get("keywords", [])):
                score += int(boost.get("bonus", 0))
                if boost.get("tag"):
                    matched_tags.append(boost["tag"])

        for noise in bucket_cfg.get("noise_penalties", []):
            if any(kw.lower() in haystack for kw in noise.get("keywords", [])):
                score += int(noise.get("penalty", 0))

        max_score = max(max_score, score)

    if not matched_tickers:
        return 0, [], [], []

    freshness = rules.get("freshness_decay", {})
    if age_hours <= 6:
        max_score += int(freshness.get("within_6h_bonus", 10))
    elif age_hours <= 12:
        max_score += int(freshness.get("within_12h_bonus", 5))

    return (
        max_score,
        list(dict.fromkeys(matched_tickers)),
        list(dict.fromkeys(matched_buckets)),
        list(dict.fromkeys(matched_tags)),
    )


async def is_already_processed(article_id: str, redis_client: redis.Redis | None, fallback_file: Path) -> bool:
    key = f"tier0:seen:{article_id}"
    if redis_client is not None:
        was_set = await redis_client.set(key, "1", ex=7 * 86400, nx=True)
        return was_set is None

    seen: dict[str, str] = {}
    if fallback_file.exists():
        seen = json.loads(fallback_file.read_text(encoding="utf-8"))
    if article_id in seen:
        return True
    seen[article_id] = datetime.now(timezone.utc).isoformat()
    fallback_file.write_text(json.dumps(dict(list(seen.items())[-2000:]), ensure_ascii=False, indent=2), encoding="utf-8")
    return False


async def trigger_a2a_flash_alert(catalysts: list[ScoredCatalyst]) -> None:
    a2a_url = os.environ["A2A_SERVER_URL"].rstrip("/")
    app_jwt = os.getenv("APP_ADMIN_JWT", "").strip()
    vn_now = datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M ICT")

    google_token = id_token.fetch_id_token(GoogleAuthRequest(), a2a_url)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {google_token}"}
    if app_jwt:
        headers["X-A2A-Auth"] = f"Bearer {app_jwt}"

    serialized_items = json.dumps([asdict(c) for c in catalysts], ensure_ascii=False, indent=2)
    prompt = (
        f"[FLASH CATALYST ALERT P0 >= 80 — {vn_now}]\n"
        f"{serialized_items}\n\n"
        "Đối chiếu vn_market_mcp/read_investment_tracker_sheet, lập Ma trận 4 vai trò truyền dẫn chuỗi cung ứng "
        "và xuất cảnh báo ngắn gửi ngay sang Telegram."
    )

    payload = {
        "jsonrpc": "2.0",
        "id": f"flash-p0-{int(datetime.now(timezone.utc).timestamp())}",
        "method": "message/send",
        "params": {
            "message": {
                "messageId": f"msg-flash-{int(datetime.now(timezone.utc).timestamp())}",
                "contextId": "ctx-tier0-flash-catalyst",
                "role": "user",
                "parts": [{"kind": "text", "text": prompt}],
            },
            "metadata": {
                "schedule_job": "tier0_flash_catalyst_p0",
                "timezone": "Asia/Ho_Chi_Minh",
                "delivery_channels": ["telegram"],
            },
        },
    }

    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(f"{a2a_url}/", headers=headers, json=payload)
        resp.raise_for_status()
        logger.info("Đã kích hoạt A2A Flash Alert cho %d sự kiện P0.", len(catalysts))


async def run_radar_scan() -> None:
    opml_path = os.getenv("RSS_OPML_PATH", "config/user_sources.opml")
    rules_path = os.getenv("WATCHLIST_RULES_PATH", "config/watchlist_scoring_rules.yaml")
    redis_url = os.getenv("REDIS_URL", "").strip()
    fallback_seen_file = Path(os.getenv("TIER0_SEEN_FILE", "/tmp/tier0_seen_articles.json"))

    rules = yaml.safe_load(Path(rules_path).read_text(encoding="utf-8"))
    p0_threshold = int(rules.get("priority_tiers", {}).get("P0_CRITICAL_PASS_THROUGH", 80))

    now_vn = datetime.now(VN_TZ)
    is_weekday = now_vn.weekday() < 5
    is_hose_hours = is_weekday and (9 <= now_vn.hour <= 15)

    allowed_folders = ["Crypto_and_DeFi", "Global_Macro_and_Trade"]
    if is_hose_hours:
        allowed_folders.append("Vietnam_Equities_and_Macro")

    feeds = parse_opml_feeds(opml_path, allowed_folders=allowed_folders)
    redis_client = redis.from_url(redis_url, decode_responses=True) if redis_url else None
    p0_hits: list[ScoredCatalyst] = []
    scanned_count = 0

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            responses = await asyncio.gather(*(client.get(f["url"]) for f in feeds), return_exceptions=True)

        for feed_meta, resp in zip(feeds, responses):
            if isinstance(resp, Exception) or resp.status_code != 200:
                continue
            parsed = feedparser.parse(resp.text)
            for entry in parsed.entries[:25]:
                scanned_count += 1
                title = getattr(entry, "title", "").strip()
                link = getattr(entry, "link", "").strip()
                summary = re.sub(r"<[^>]+>", " ", getattr(entry, "summary", ""))
                published_dt = _parse_entry_time(entry)

                score, tickers, buckets, tags = score_article(title, summary, published_dt, rules)
                if score < p0_threshold:
                    continue

                article_id = hashlib.sha256(f"{link}|{title}".encode("utf-8")).hexdigest()[:16]
                if await is_already_processed(article_id, redis_client, fallback_seen_file):
                    continue

                p0_hits.append(
                    ScoredCatalyst(
                        article_id=article_id,
                        title=title,
                        link=link,
                        feed_source=feed_meta["source"],
                        published_utc=published_dt.isoformat(),
                        score=score,
                        tier="P0_CRITICAL_PASS_THROUGH",
                        matched_tickers=tickers,
                        matched_buckets=buckets,
                        matched_tags=tags,
                    )
                )

        logger.info("Radar Tầng 0: quét %d bài từ %d feeds | Phát hiện %d sự kiện P0.", scanned_count, len(feeds), len(p0_hits))
        if p0_hits:
            await trigger_a2a_flash_alert(p0_hits)
    finally:
        if redis_client is not None:
            await redis_client.aclose()


if __name__ == "__main__":
    asyncio.run(run_radar_scan())