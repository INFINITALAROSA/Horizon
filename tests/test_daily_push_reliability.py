"""Regression tests for daily digest timeout isolation, timezone date alignment, and Telegram sentinel."""

import asyncio
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from google.genai import types
from google.genai.errors import ClientError as GeminiClientError

from src.ai.client import GeminiClient
from src.ai.enricher import ContentEnricher
from src.models import (
    AIConfig,
    ClassificationResult,
    ContentAnalysis,
    ContentItem,
    ProcessingResult,
    SourceType,
)
from src.orchestrator import _current_digest_date
from src.processing import ProfileRegistry, tools as tools_module


ROOT_DIR = Path(__file__).resolve().parents[1]
PROFILES = ProfileRegistry.load(ROOT_DIR / "profiles", "tech-news")


def _load_notify_module():
    spec = importlib.util.spec_from_file_location(
        "notify_telegram", ROOT_DIR / "scripts" / "notify_telegram.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _make_item(item_id: str) -> ContentItem:
    return ContentItem(
        id=item_id,
        source_type=SourceType.RSS,
        title=f"Story {item_id}",
        url=f"https://example.com/{item_id}",
        content="Detailed hardware architecture release notes.",
        published_at=datetime.now(timezone.utc),
        profile="tech-news",
        processing=ProcessingResult(
            classification=ClassificationResult(profile="tech-news", method="source_override"),
            analysis=ContentAnalysis(score=8.5, reason="Key release", summary="Summary text."),
        ),
    )


def test_web_search_circuit_breaker_opens_after_consecutive_timeouts(monkeypatch):
    calls = []

    class HangingSearch:
        def __init__(self, **kwargs):
            pass

        def text(self, query, max_results):
            calls.append(query)
            import time
            time.sleep(0.3)
            return []

    monkeypatch.setattr(tools_module, "DDGS", HangingSearch)
    monkeypatch.setenv("HORIZON_WEB_SEARCH_TIMEOUT", "0.05")
    monkeypatch.setenv("HORIZON_WEB_SEARCH_MAX_TIMEOUTS", "2")

    tool = tools_module.WebSearchTool()

    async def run():
        assert await tool.execute({"query": "q1"}) == []
        assert await tool.execute({"query": "q2"}) == []
        # 3rd call must be short-circuited without invoking DDGS
        assert await tool.execute({"query": "q3"}) == []

    asyncio.run(run())
    assert calls == ["q1", "q2"]


def test_enrich_batch_per_item_timeout_isolates_single_hung_item(monkeypatch):
    monkeypatch.setenv("HORIZON_ENRICH_ITEM_TIMEOUT", "0.05")
    fast_item = _make_item("fast")
    hung_item = _make_item("hung")

    enricher = ContentEnricher(SimpleNamespace(complete=AsyncMock()), PROFILES, ["zh"], concurrency=2)

    async def fake_enrich(item: ContentItem) -> None:
        if item.id == "hung":
            await asyncio.sleep(5.0)

    monkeypatch.setattr(enricher, "_enrich_item", fake_enrich)
    batch_result = asyncio.run(enricher.enrich_batch([fast_item, hung_item]))

    assert batch_result.succeeded_ids == ["fast"]
    assert "hung" in batch_result.failures
    assert batch_result.status == "partial_failure"


def test_gemini_client_applies_thinking_level_and_temperature_fallback(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "fake-key")
    monkeypatch.setenv("HORIZON_GEMINI_THINKING_LEVEL", "low")
    client = GeminiClient(
        AIConfig(provider="gemini", model="gemini-4-hydrogen", api_key_env="TEST_GEMINI_KEY", max_tokens=32768)
    )
    seen_configs = []

    async def fake_generate_content(*, model, contents, config):
        seen_configs.append(config)
        if len(seen_configs) == 1:
            raise GeminiClientError(400, {"error": {"code": 400, "message": "temperature is not supported"}})
        return SimpleNamespace(text='{"ok": true}', candidates=[], usage_metadata=None)

    monkeypatch.setattr(client.client.aio.models, "generate_content", fake_generate_content)
    out = asyncio.run(client.complete("sys", "usr", temperature=0.3))

    assert out == '{"ok": true}'
    assert len(seen_configs) == 2
    assert seen_configs[0].thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert seen_configs[0].temperature == 0.3
    assert seen_configs[1].temperature is None
    assert seen_configs[1].thinking_config.thinking_level == types.ThinkingLevel.LOW


def test_current_digest_date_respects_horizon_timezone(monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            # 2026-12-31 22:17 UTC == 2027-01-01 06:17 Asia/Shanghai
            base = datetime(2026, 12, 31, 22, 17, 0, tzinfo=timezone.utc)
            return base.astimezone(tz) if tz else base

    monkeypatch.setattr("src.orchestrator.datetime", FixedDateTime)
    monkeypatch.delenv("HORIZON_TIMEZONE", raising=False)
    assert _current_digest_date() == "2026-12-31"

    monkeypatch.setenv("HORIZON_TIMEZONE", "Asia/Shanghai")
    assert _current_digest_date() == "2027-01-01"


def test_notify_telegram_rejects_stale_summary_and_writes_sentinel(tmp_path, monkeypatch):
    notify = _load_notify_module()
    posts = tmp_path / "docs" / "_posts"
    posts.mkdir(parents=True)
    (posts / "2026-12-30-summary-zh.md").write_text(
        "## 硬件与数码产品\n### [新显卡发布](https://example.com/gpu) 9.0/10\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_TOKEN", "dummy-token")
    monkeypatch.setenv("TG_CHAT_ID", "12345")
    monkeypatch.setenv("TG_PAGES_WAIT_SEC", "0")

    sent_payloads = []
    monkeypatch.setattr(notify, "send_telegram_json", lambda token, body: (sent_payloads.append(body), 200)[1])

    # Missing today's 2027-01-01 summary must fail instead of re-sending 2026-12-30
    monkeypatch.setenv("DATE", "2027-01-01")
    assert notify.main(["--sentinel-out", str(tmp_path / "sent.json")]) == 1
    assert sent_payloads == []
    assert not (tmp_path / "sent.json").exists()

    # Present today's summary sends and writes sentinel (including pre-escaped HTML entities from DailySummarizer)
    (posts / "2027-01-01-summary-zh.md").write_text(
        "## 财经 &amp; 科技\n### [AT&amp;T 芯片合作](https://example.com/chip?a=1&amp;b=2) 9.2/10\n",
        encoding="utf-8",
    )
    sentinel_file = tmp_path / "docs" / "sent" / "2027-01-01.json"
    assert notify.main(["--sentinel-out", str(sentinel_file)]) == 0
    assert len(sent_payloads) == 1
    assert "2027-01-01" in sent_payloads[0]["text"]
    assert isinstance(sent_payloads[0]["disable_notification"], bool)
    assert "财经 &amp; 科技" in sent_payloads[0]["text"]
    assert "&amp;amp;" not in sent_payloads[0]["text"]
    assert 'href="https://example.com/chip?a=1&amp;b=2"' in sent_payloads[0]["text"]
    sentinel_data = json.loads(sentinel_file.read_text(encoding="utf-8"))
    assert sentinel_data["date"] == "2027-01-01"
    assert sentinel_data["items"] == 1


def test_gemini_client_minimal_thinking_kept_on_helium_and_clamped_on_hydrogen(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "fake-key")
    monkeypatch.setenv("HORIZON_GEMINI_THINKING_LEVEL", "minimal")

    for model_name, expected_level in (
        ("gemini-helium", types.ThinkingLevel.MINIMAL),
        ("gemini-3.5-flash-lite", types.ThinkingLevel.MINIMAL),
        ("gemini-4-hydrogen", types.ThinkingLevel.LOW),
        ("gemini-3.8-flash", types.ThinkingLevel.LOW),
    ):
        client = GeminiClient(
            AIConfig(provider="gemini", model=model_name, api_key_env="TEST_GEMINI_KEY", max_tokens=32768)
        )
        captured = []

        async def fake_gen(*, model, contents, config, _cap=captured):
            _cap.append(config)
            return SimpleNamespace(text='{"ok": true}', candidates=[], usage_metadata=None)

        monkeypatch.setattr(client.client.aio.models, "generate_content", fake_gen)
        assert asyncio.run(client.complete("sys", "usr")) == '{"ok": true}'
        assert captured[0].thinking_config.thinking_level == expected_level
