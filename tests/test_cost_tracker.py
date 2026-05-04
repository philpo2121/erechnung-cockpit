"""Tests for cost_tracker."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from src.cost_tracker import MODEL_PRICING, CostTracker


class TestPricingMath:
    def test_sonnet_46_cost_per_call(self, tmp_path: Path) -> None:
        tracker = CostTracker(tmp_path / "costs.jsonl", usd_eur_rate=0.92)
        cost = tracker.track(
            model="claude-sonnet-4-6",
            input_tokens=1_000_000,
            output_tokens=500_000,
            image_count=2,
        )
        # 1M input * $3 + 0.5M output * $15 = $3 + $7.5 = $10.50
        assert cost == Decimal("10.500000")

    def test_unknown_model_zero_cost(self, tmp_path: Path) -> None:
        tracker = CostTracker(tmp_path / "costs.jsonl")
        cost = tracker.track(model="not-a-model", input_tokens=1000, output_tokens=500)
        assert cost == Decimal("0E-6") or cost == Decimal("0")


class TestLogPersistence:
    def test_appends_jsonl_entry(self, tmp_path: Path) -> None:
        log = tmp_path / "costs.jsonl"
        tracker = CostTracker(log)
        tracker.track("claude-sonnet-4-6", 100, 50)
        tracker.track("claude-haiku-4-5", 200, 100, operation="other")
        lines = log.read_text().strip().splitlines()
        assert len(lines) == 2
        first = json.loads(lines[0])
        assert first["model"] == "claude-sonnet-4-6"
        assert first["input_tokens"] == 100


class TestReports:
    def test_report_aggregates_today(self, tmp_path: Path) -> None:
        tracker = CostTracker(tmp_path / "costs.jsonl", usd_eur_rate=0.92)
        tracker.track("claude-sonnet-4-6", 1000, 500)
        tracker.track("claude-haiku-4-5", 2000, 1000)
        report = tracker.report("today")
        assert report.total_calls == 2
        assert report.total_input_tokens == 3000
        assert report.total_output_tokens == 1500
        assert "claude-sonnet-4-6" in report.by_model
        assert "claude-haiku-4-5" in report.by_model
        assert report.total_cost_eur == (report.total_cost_usd * Decimal("0.92")).quantize(
            Decimal("0.000001")
        )

    def test_report_all_period_includes_old_entries(self, tmp_path: Path) -> None:
        log = tmp_path / "costs.jsonl"
        old = (
            '{"timestamp":"2020-01-01T00:00:00+00:00","model":"claude-sonnet-4-6",'
            '"operation":"vision_extract","input_tokens":100,"output_tokens":50,'
            '"image_count":1,"cost_usd":"0.001050"}\n'
        )
        log.write_text(old)
        tracker = CostTracker(log)
        all_report = tracker.report("all")
        today_report = tracker.report("today")
        assert all_report.total_calls == 1
        assert today_report.total_calls == 0


class TestPricingTable:
    def test_all_documented_models_present(self) -> None:
        for model in (
            "claude-opus-4-7",
            "claude-opus-4-6",
            "claude-sonnet-4-6",
            "claude-haiku-4-5",
        ):
            assert model in MODEL_PRICING, f"missing pricing for {model}"
