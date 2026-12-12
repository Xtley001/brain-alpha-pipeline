"""Single-file SQLite state. Persisted between CI runs via actions/cache."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
    id TEXT PRIMARY KEY, name TEXT, category TEXT, value_score REAL,
    sims INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, disabled INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fields (
    id TEXT PRIMARY KEY, dataset TEXT, category TEXT, type TEXT,
    coverage REAL, alpha_count INTEGER, user_count INTEGER, priority REAL,
    state TEXT DEFAULT 'new',          -- new | exploring | done | won | correlated
    sims INTEGER DEFAULT 0, best_score REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sims (
    key TEXT PRIMARY KEY, field TEXT, expr TEXT, settings TEXT, recipe TEXT,
    alpha_id TEXT, sharpe REAL, fitness REAL, turnover REAL, returns REAL,
    margin REAL, score REAL, failed_checks TEXT, error TEXT, created REAL
);
CREATE TABLE IF NOT EXISTS alphas (
    alpha_id TEXT PRIMARY KEY, field TEXT, dataset TEXT, expr TEXT, settings TEXT,
    sharpe REAL, fitness REAL, turnover REAL,
    state TEXT,                         -- ready | submitted | rejected
    detail TEXT, created REAL, updated REAL
);
CREATE TABLE IF NOT EXISTS pnl (alpha_id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS queue (
    alpha_id TEXT PRIMARY KEY, pos INTEGER,
    status TEXT,                        -- queued | dup | submitted | rejected
    quality REAL, sharpe REAL, fitness REAL, turnover REAL, drawdown REAL,
    category TEXT, max_corr REAL, corr_with TEXT, expr TEXT, settings TEXT,
    detail TEXT, updated REAL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS ix_fields_state ON fields(state, priority);
CREATE INDEX IF NOT EXISTS ix_alphas_state ON alphas(state);
"""


DRY_SIMS, DRY_SCORE = 150, 0.5


def sim_key(expr: str, settings: Dict[str, Any]) -> str:
    raw = expr.replace(" ", "") + "|" + json.dumps(settings, sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()


class Store:
    """Not thread-safe by design: only the miner's main thread writes."""

    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, timeout=120)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    def q(self, sql: str, args: Iterable[Any] = ()) -> List[sqlite3.Row]:
        return self.db.execute(sql, tuple(args)).fetchall()

    def x(self, sql: str, args: Iterable[Any] = ()) -> None:
        self.db.execute(sql, tuple(args))
        self.db.commit()

    # ------------------------------------------------------------- catalog
    def upsert_dataset(self, d: Dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO datasets(id,name,category,value_score) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, category=excluded.category, "
            "value_score=excluded.value_score",
            (d["id"], d.get("name"), d.get("category"), d.get("value_score")),
        )

    def upsert_field(self, f: Dict[str, Any]) -> None:
        # Never resets exploration state of a field we already know.
        self.db.execute(
            "INSERT INTO fields(id,dataset,category,type,coverage,alpha_count,user_count,priority) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET coverage=excluded.coverage, "
            "alpha_count=excluded.alpha_count, user_count=excluded.user_count, priority=excluded.priority",
            (f["id"], f["dataset"], f.get("category"), f.get("type"), f.get("coverage"),
             f.get("alpha_count"), f.get("user_count"), f.get("priority", 0.0)),
        )

    def commit(self) -> None:
        self.db.commit()

    def field_count(self) -> int:
        return self.q("SELECT COUNT(*) c FROM fields")[0]["c"]

    def next_fields(self, limit: int) -> List[sqlite3.Row]:
        """Unexplored fields, interleaved across datasets, best priority first."""
        return self.q(
            """
            SELECT f.* FROM (
                SELECT fields.*, ROW_NUMBER() OVER (PARTITION BY dataset ORDER BY priority DESC) rn
                FROM fields WHERE state='new'
            ) f JOIN datasets d ON d.id = f.dataset
            WHERE d.disabled = 0
              -- 150+ sims and not one field even half-way to the bar: dry dataset.
              AND NOT (d.sims >= ? AND COALESCE(
                  (SELECT MAX(best_score) FROM fields g WHERE g.dataset = d.id), 0) < ?)
            ORDER BY f.rn, COALESCE(d.value_score, 0) DESC, f.priority DESC
            LIMIT ?
            """,
            (DRY_SIMS, DRY_SCORE, limit),
        )

    def set_field(self, field_id: str, **cols: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in cols)
        self.x(f"UPDATE fields SET {sets} WHERE id=?", [*cols.values(), field_id])

    def field(self, field_id: str) -> Optional[sqlite3.Row]:
        rows = self.q("SELECT * FROM fields WHERE id=?", (field_id,))
        return rows[0] if rows else None

    def dataset_result(self, dataset_id: str, error: bool) -> None:
        self.db.execute(
            "UPDATE datasets SET sims=sims+1, errors=errors+? WHERE id=?", (1 if error else 0, dataset_id)
        )
        # Datasets we can't use (no access, broken fields): stop wasting slots.
        self.db.execute(
            "UPDATE datasets SET disabled=1 WHERE id=? AND errors>=6 AND errors*2 > sims", (dataset_id,)
        )
        self.db.commit()

    # ---------------------------------------------------------------- sims
    def seen(self, key: str) -> bool:
        return bool(self.q("SELECT 1 FROM sims WHERE key=?", (key,)))

    def record_sim(self, key: str, field_id: str, expr: str, settings: Dict[str, Any],
                   recipe: Dict[str, Any], res: Any, score: float) -> None:
        self.x(
            "INSERT OR REPLACE INTO sims VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, field_id, expr, json.dumps(settings), json.dumps(recipe), res.alpha_id,
             res.sharpe, res.fitness, res.turnover, res.returns, res.margin, score,
             json.dumps(res.failed_checks), res.error, time.time()),
        )

    # -------------------------------------------------------------- alphas
    def add_alpha(self, alpha_id: str, state: str, field_id: str = "", dataset: str = "",
                  expr: str = "", settings: Optional[Dict[str, Any]] = None,
                  sharpe: float = 0, fitness: float = 0, turnover: float = 0, detail: str = "") -> None:
        now = time.time()
        self.x(
            "INSERT INTO alphas VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(alpha_id) DO UPDATE SET "
            "state=excluded.state, detail=excluded.detail, updated=excluded.updated",
            (alpha_id, field_id, dataset, expr, json.dumps(settings or {}), sharpe, fitness,
             turnover, state, detail, now, now),
        )

    def alphas(self, state: str) -> List[sqlite3.Row]:
        return self.q("SELECT * FROM alphas WHERE state=? ORDER BY sharpe*fitness DESC", (state,))

    # --------------------------------------------------------------- queue
    def queued(self) -> List[sqlite3.Row]:
        return self.q("SELECT * FROM queue WHERE status='queued' ORDER BY pos")

    def set_queue_state(self, alpha_id: str, status: str, detail: str = "") -> None:
        self.x("UPDATE queue SET status=?, detail=?, updated=? WHERE alpha_id=?",
               (status, detail, time.time(), alpha_id))

    def set_alpha_state(self, alpha_id: str, state: str, detail: str = "") -> None:
        self.x("UPDATE alphas SET state=?, detail=?, updated=? WHERE alpha_id=?",
               (state, detail, time.time(), alpha_id))
