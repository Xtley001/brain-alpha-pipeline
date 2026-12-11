"""Discover datasets and fields from the BRAIN API and rank them for exploration."""
from __future__ import annotations

import logging
import math
from typing import Any

from .brain import Brain
from .config import Config
from .store import Store

log = logging.getLogger("factory.catalog")


def _name(x: Any) -> str:
    if isinstance(x, dict):
        return str(x.get("name") or x.get("id") or "")
    return str(x or "")


def field_priority(coverage: float, alpha_count: int) -> float:
    """Well-covered, rarely-used fields first: crowded fields fail PROD_CORRELATION."""
    crowd_penalty = 1.0 + math.log1p(max(alpha_count, 0)) / 3.0
    return round(max(coverage, 0.0) / crowd_penalty, 5)


def refresh(brain: Brain, store: Store, cfg: Config) -> int:
    allow = set(cfg.dataset_allowlist())
    datasets = brain.datasets(cfg.region, cfg.universe)
    log.info("BRAIN exposes %d datasets for %s/%s", len(datasets), cfg.region, cfg.universe)
    added = 0
    for d in datasets:
        did = d.get("id")
        if not did or (allow and did not in allow):
            continue
        category = _name(d.get("category")) or did
        store.upsert_dataset({"id": did, "name": d.get("name"), "category": category,
                              "value_score": d.get("valueScore")})
        n = 0
        for f in brain.fields(did, cfg.region, cfg.universe):
            ftype = str(f.get("type") or "").upper()
            if ftype not in ("MATRIX", "VECTOR"):
                continue
            coverage = float(f.get("coverage") or 0.0)
            if coverage and coverage < cfg.min_coverage:
                continue
            alpha_count = int(f.get("alphaCount") or 0)
            store.upsert_field({
                "id": f["id"], "dataset": did, "category": _name(f.get("category")) or category,
                "type": ftype, "coverage": coverage, "alpha_count": alpha_count,
                "user_count": int(f.get("userCount") or 0),
                "priority": field_priority(coverage or 0.5, alpha_count),
            })
            n += 1
        store.commit()
        added += n
        log.info("  %-28s %-22s %4d usable fields", did, category[:22], n)
    log.info("Catalog: %d usable fields", added)
    return added
