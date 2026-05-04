"""Track Anthropic API token usage and cost.

Persists one JSONL line per call to ``logs/api_costs.jsonl``.
Supports ``today`` / ``week`` / ``all`` aggregations for reporting.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final, Literal

import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)


# ─── Pricing (USD / 1M tokens) ─────────────────────────────────────────────────
# Source: docs.claude.com — keep in sync when models / prices change.
MODEL_PRICING: Final[dict[str, tuple[Decimal, Decimal]]] = {
    "claude-opus-4-7": (Decimal("5.00"), Decimal("25.00")),
    "claude-opus-4-6": (Decimal("5.00"), Decimal("25.00")),
    "claude-sonnet-4-6": (Decimal("3.00"), Decimal("15.00")),
    "claude-haiku-4-5": (Decimal("1.00"), Decimal("5.00")),
}

ONE_MILLION: Final[Decimal] = Decimal("1000000")
ReportPeriod = Literal["today", "week", "all"]


class CostEntry(BaseModel):
    """Single billable API call recorded to the cost log."""

    timestamp: str
    model: str
    operation: str
    input_tokens: int
    output_tokens: int
    image_count: int = 0
    cost_usd: Decimal


class CostReport(BaseModel):
    """Aggregated cost report across one or more entries."""

    period: ReportPeriod
    total_calls: int
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: Decimal
    total_cost_eur: Decimal
    by_model: dict[str, Decimal] = Field(default_factory=dict)


class CostTracker:
    """File-backed tracker for Anthropic API costs."""

    def __init__(self, log_path: Path, usd_eur_rate: float = 0.92) -> None:
        """Initialize the tracker.

        Args:
            log_path: Path to the JSONL log (created on first write).
            usd_eur_rate: Fixed USD→EUR conversion rate.
        """
        self.log_path = log_path
        self.usd_eur_rate = Decimal(str(usd_eur_rate))

    def track(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        image_count: int = 0,
        operation: str = "vision_extract",
    ) -> Decimal:
        """Record a single API call and return its cost in USD.

        Args:
            model: Model ID (must be in :data:`MODEL_PRICING`).
            input_tokens: Prompt tokens billed.
            output_tokens: Completion tokens billed.
            image_count: Number of images sent (informational).
            operation: Free-form label for filtering reports.

        Returns:
            Cost of this single call in USD.
        """
        pricing = MODEL_PRICING.get(model)
        if pricing is None:
            logger.warning("cost_unknown_model", model=model)
            input_price, output_price = Decimal("0"), Decimal("0")
        else:
            input_price, output_price = pricing

        cost_usd = (
            Decimal(input_tokens) * input_price / ONE_MILLION
            + Decimal(output_tokens) * output_price / ONE_MILLION
        )

        entry = CostEntry(
            timestamp=datetime.now(UTC).isoformat(),
            model=model,
            operation=operation,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            image_count=image_count,
            cost_usd=cost_usd.quantize(Decimal("0.000001")),
        )

        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(entry.model_dump_json() + "\n")

        logger.debug(
            "cost_tracked",
            model=model,
            operation=operation,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=str(entry.cost_usd),
        )
        return entry.cost_usd

    def report(self, period: ReportPeriod = "today") -> CostReport:
        """Aggregate all entries within *period* into a :class:`CostReport`.

        Args:
            period: ``"today"`` (UTC midnight cutoff), ``"week"`` (last 7 days),
                or ``"all"``.
        """
        cutoff = self._cutoff_for(period)
        entries = self._read_entries(cutoff)

        total_in = sum(e.input_tokens for e in entries)
        total_out = sum(e.output_tokens for e in entries)
        total_usd = sum((e.cost_usd for e in entries), Decimal("0"))

        by_model: dict[str, Decimal] = {}
        for entry in entries:
            by_model[entry.model] = by_model.get(entry.model, Decimal("0")) + entry.cost_usd

        return CostReport(
            period=period,
            total_calls=len(entries),
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            total_cost_usd=total_usd.quantize(Decimal("0.000001")),
            total_cost_eur=(total_usd * self.usd_eur_rate).quantize(Decimal("0.000001")),
            by_model={k: v.quantize(Decimal("0.000001")) for k, v in by_model.items()},
        )

    def _read_entries(self, cutoff: datetime | None) -> list[CostEntry]:
        if not self.log_path.exists():
            return []
        out: list[CostEntry] = []
        with self.log_path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                    entry = CostEntry.model_validate(raw)
                except (json.JSONDecodeError, ValueError) as exc:
                    logger.warning("cost_log_skipping_bad_line", error=str(exc))
                    continue
                if cutoff is not None:
                    try:
                        ts = datetime.fromisoformat(entry.timestamp)
                    except ValueError:
                        continue
                    if ts < cutoff:
                        continue
                out.append(entry)
        return out

    @staticmethod
    def _cutoff_for(period: ReportPeriod) -> datetime | None:
        now = datetime.now(UTC)
        if period == "today":
            return now.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "week":
            return now - timedelta(days=7)
        return None


__all__ = ["MODEL_PRICING", "CostEntry", "CostReport", "CostTracker"]
