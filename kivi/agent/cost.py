"""Оценка стоимости задачи агента по тирам и истории usage."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from kivi.config import DATA_DIR

__all__ = ["DEFAULT_PRICES", "estimate", "estimate_cost", "requires_confirm"]

# Руб/1000 токенов (in, out) — разумные дефолты, если usage ещё пуст.
DEFAULT_PRICES: dict[str, tuple[float, float]] = {
    "cheap": (0.0, 0.0),
    "coder": (0.20, 0.80),
    "strong": (0.60, 2.40),
    "vision": (0.50, 1.50),
}
CONFIRM_TIERS = ("coder", "strong", "vision")


def _db_path(db_path: str | Path | None = None) -> Path:
    return Path(db_path) if db_path is not None else DATA_DIR / "kivi.db"


def _historical_rates(db_path: str | Path | None = None) -> dict[str, tuple[float, float]]:
    """Скользящее среднее из таблицы usage, если она есть."""
    rates: dict[str, tuple[float, float]] = {}
    path = _db_path(db_path)
    try:
        with sqlite3.connect(str(path)) as connection:
            rows = connection.execute(
                "SELECT task_type, "
                "SUM(cost_rub), SUM(tokens_in), SUM(tokens_out) "
                "FROM usage GROUP BY task_type"
            ).fetchall()
    except (sqlite3.Error, OSError):
        return rates
    for row in rows:
        try:
            task, cost, tin, tout = row
            tokens = (float(tin or 0.0) + float(tout or 0.0)) / 1000.0
            if tokens <= 0:
                continue
            rate = float(cost or 0.0) / tokens
            tier = str(task or "cheap")
            rates[tier] = (rate, rate)
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    return rates


def estimate(
    tier: str,
    *,
    prompt_chars: int = 4000,
    output_tokens: int = 900,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Оценка {tier, est_rub}; не завышает цену при наличии usage."""
    chosen = str(tier or "cheap").lower()
    if chosen not in DEFAULT_PRICES:
        chosen = "cheap"
    rates = _historical_rates(db_path)
    in_rate, out_rate = rates.get(chosen, DEFAULT_PRICES[chosen])
    # 3 символа ≈ 1 токен; вход + ожидаемый выход.
    tokens_in = max(1.0, float(max(0, prompt_chars)) / 3.0)
    tokens_out = max(1.0, float(max(1, output_tokens)))
    cost = (tokens_in * in_rate + tokens_out * out_rate) / 1000.0
    return {"tier": chosen, "est_rub": round(cost, 5)}


def estimate_cost(tier: str, **kwargs: Any) -> dict[str, Any]:
    """Совместимый алиас для API/тестов."""
    return estimate(tier, **kwargs)


def requires_confirm(
    tier: str,
    est_rub: float,
    *,
    confirm_above_rub: float = 0.3,
) -> bool:
    """Дорогой тир или оценка выше порога требует отдельного confirm."""
    return str(tier).lower() in CONFIRM_TIERS or float(est_rub) > float(confirm_above_rub)
