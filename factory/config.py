"""All knobs in one place. Everything is overridable by environment variable."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List


def _env(name: str, default: str) -> str:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


@dataclass
class Config:
    username: str = field(default_factory=lambda: _env("BRAIN_USERNAME", ""))
    password: str = field(default_factory=lambda: _env("BRAIN_PASSWORD", ""))
    db_path: str = field(default_factory=lambda: _env("FACTORY_DB", "state/factory.db"))

    region: str = field(default_factory=lambda: _env("FACTORY_REGION", "USA"))
    universe: str = field(default_factory=lambda: _env("FACTORY_UNIVERSE", "TOP3000"))
    # "auto" = every dataset BRAIN exposes for region/universe; or "fundamental6,analyst4,..."
    datasets: str = field(default_factory=lambda: _env("FACTORY_DATASETS", "auto"))
    min_coverage: float = field(default_factory=lambda: float(_env("FACTORY_MIN_COVERAGE", "0.3")))

    concurrency: int = field(default_factory=lambda: int(_env("FACTORY_CONCURRENCY", "3")))
    # Max simulations spent on one field before moving on (breadth > depth).
    field_budget: int = field(default_factory=lambda: int(_env("FACTORY_FIELD_BUDGET", "14")))
    # A first-order result is worth refining if min(|sharpe|/1.25, |fitness|) >= this.
    refine_threshold: float = field(default_factory=lambda: float(_env("FACTORY_REFINE_THRESHOLD", "0.6")))

    submits_per_day: int = field(default_factory=lambda: int(_env("FACTORY_SUBMITS_PER_DAY", "5")))

    telegram_token: str = field(default_factory=lambda: _env("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat: str = field(default_factory=lambda: _env("TELEGRAM_CHAT_ID", ""))

    def dataset_allowlist(self) -> List[str]:
        if self.datasets.strip().lower() == "auto":
            return []
        return [d.strip() for d in self.datasets.split(",") if d.strip()]


# BRAIN submission thresholds (delay-1). Used for scoring only: the
# authoritative gate is BRAIN's own check list.
MIN_SHARPE = 1.25
MIN_FITNESS = 1.0
