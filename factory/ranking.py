"""The submission queue: every unsubmitted passer on BRAIN, ranked, de-duplicated.

BRAIN's SELF_CORRELATION only compares a candidate with *submitted* alphas, so
two stockpiled twins both look clean until one of them is submitted. Here we
compare candidates with each other too, using their daily PnL:

  1. collect every UNSUBMITTED alpha above the Sharpe/Fitness bar (date-sliced,
     because BRAIN refuses to list more than 1,000 rows per query);
  2. rank by quality;
  3. greedy: walk down the ranking, keep an alpha only if its PnL correlation
     with every submitted alpha *and* every alpha already kept is < CORR_MAX.
     When two candidates are correlated, the higher-quality one wins.

BRAIN's own check (incl. PROD_CORRELATION) still runs right before submitting.
"""
from __future__ import annotations

import json
import logging
import math
import operator
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .brain import Brain, SimResult
from .config import MIN_FITNESS, MIN_SHARPE
from .recipes import is_candidate
from .store import Store

log = logging.getLogger("factory.ranking")

CORR_MAX = 0.7          # BRAIN's SELF_CORRELATION limit
CORR_DAYS = 4 * 252     # BRAIN correlates the last ~4 years of daily PnL
LIST_CAP = 950          # BRAIN lists at most 1,000 rows per query
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


# ------------------------------------------------------------------ quality
def quality(r: SimResult) -> float:
    """Higher is better. Fitness and Sharpe first; drawdown, turnover, lopsided books cost."""
    q = r.sharpe * r.fitness
    if r.drawdown > 0.10:
        q *= max(0.5, 1 - 3 * (r.drawdown - 0.10))
    if r.turnover > 0.40:
        q *= 0.8
    if r.book_balance < 0.5:
        q *= 0.9
    return round(q, 4)


# ------------------------------------------------------------------ collect
def _fmt(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S-05:00")


def collect(brain: Brain, since: str = "2024-01-01", status: str = "UNSUBMITTED",
            min_sharpe: float = MIN_SHARPE, min_fitness: float = MIN_FITNESS) -> List[dict]:
    """All alphas with `status` above the bar, past BRAIN's 1,000-row listing cap."""
    base = {"status": status}
    if min_sharpe:
        base["is.sharpe>"] = min_sharpe
    if min_fitness:
        base["is.fitness>"] = min_fitness
    out: Dict[str, dict] = {}

    def count(lo: datetime, hi: datetime) -> int:
        r = brain._req("GET", "/users/self/alphas",
                       params={**base, "limit": 1, "dateCreated>": _fmt(lo), "dateCreated<": _fmt(hi)})
        return int(r.json().get("count") or 0) if r.status_code == 200 else 0

    def walk(lo: datetime, hi: datetime) -> None:
        n = count(lo, hi)
        if n == 0:
            return
        if n > LIST_CAP and hi - lo > timedelta(minutes=30):
            mid = lo + (hi - lo) / 2
            walk(lo, mid)
            walk(mid, hi)
            return
        for a in brain.my_alphas(n + 50, **base, **{"dateCreated>": _fmt(lo), "dateCreated<": _fmt(hi)}):
            out[a["id"]] = a

    walk(datetime.fromisoformat(since), datetime.now() + timedelta(days=1))
    log.info("Collected %d %s alphas above S>%.2f F>%.2f", len(out), status, min_sharpe, min_fitness)
    return list(out.values())


# ----------------------------------------------------------------------- pnl
def cached_pnl(store: Store, alpha_id: str) -> Optional[List[Tuple[str, float]]]:
    """Cumulative daily PnL [(date, pnl)]; cached for good (IS PnL doesn't change)."""
    row = store.q("SELECT data FROM pnl WHERE alpha_id=?", (alpha_id,))
    if row:
        return json.loads(row[0]["data"])
    return None


def fetch_pnl(brain: Brain, alpha_id: str) -> Optional[List[Tuple[str, float]]]:
    r = brain._poll(f"https://api.worldquantbrain.com/alphas/{alpha_id}/recordsets/pnl", 180)
    if r is None or r.status_code != 200:
        return None
    try:
        recs = r.json().get("records") or []
    except ValueError:
        return None
    return [(d, float(v or 0.0)) for d, v, *_ in recs if d]


def load_pnls(brain: Brain, store: Store, ids: Iterable[str], workers: int = 4) -> Dict[str, list]:
    ids = list(dict.fromkeys(ids))
    have = {i: cached_pnl(store, i) for i in ids}
    missing = [i for i, v in have.items() if v is None]
    if missing:
        log.info("Fetching PnL for %d alphas (%d cached)", len(missing), len(ids) - len(missing))
        with ThreadPoolExecutor(workers) as ex:
            for i, data in zip(missing, ex.map(lambda a: fetch_pnl(brain, a), missing)):
                if data:
                    store.x("INSERT OR REPLACE INTO pnl VALUES(?,?)", (i, json.dumps(data)))
                    have[i] = data
    return {i: v for i, v in have.items() if v}


# --------------------------------------------------------------- correlation
def daily_returns(cum: Sequence[Tuple[str, float]]) -> Dict[str, float]:
    return {cum[i][0]: cum[i][1] - cum[i - 1][1] for i in range(1, len(cum))}


class Corr:
    """Pearson correlation of daily PnL on one shared date grid (last CORR_DAYS days).

    Each series is z-scored once; a pair's correlation is then a dot product.
    Days a series doesn't cover count as its mean (0 after centering).
    """

    def __init__(self, series: Dict[str, Dict[str, float]]):
        days = sorted({d for s in series.values() for d in s})[-CORR_DAYS:]
        self.n = len(days)
        self.z: Dict[str, List[float]] = {}
        for k, s in series.items():
            xs = [s.get(d) for d in days]
            have = [x for x in xs if x is not None]
            if len(have) < 100:
                continue
            m = sum(have) / len(have)
            sd = math.sqrt(sum((x - m) ** 2 for x in have) / len(have)) or 1.0
            self.z[k] = [0.0 if x is None else (x - m) / sd for x in xs]

    def __call__(self, a: str, b: str) -> float:
        za, zb = self.z.get(a), self.z.get(b)
        if za is None or zb is None:
            return 0.0
        return sum(map(operator.mul, za, zb)) / self.n


def greedy(ranked: List[str], anchors: List[str], corr: Corr,
           limit: float = CORR_MAX) -> Tuple[List[str], Dict[str, Tuple[float, str]]]:
    """Keep each id whose max correlation with anchors + kept ids is < limit."""
    kept: List[str] = []
    worst: Dict[str, Tuple[float, str]] = {}
    for a in ranked:
        best = (0.0, "")
        for b in anchors + kept:
            c = corr(a, b)
            if c > best[0]:
                best = (c, b)
                if c >= limit:
                    break
        worst[a] = best
        if best[0] < limit:
            kept.append(a)
    return kept, worst


def interleave(rows: List[dict]) -> List[dict]:
    """Quality order, but never the same category twice in a row if avoidable."""
    left, out, last = list(rows), [], None
    while left:
        i = next((k for k, r in enumerate(left) if r["category"] != last), 0)
        out.append(left.pop(i))
        last = out[-1]["category"]
    return out


# --------------------------------------------------------------------- build
def categorize(store: Store, code: str) -> str:
    cats = {}
    for tok in dict.fromkeys(_IDENT.findall(code or "")):
        row = store.q("SELECT category, dataset FROM fields WHERE id=?", (tok,))
        if row:
            cat = (row[0]["category"] or row[0]["dataset"] or "?").lower()
            if cat not in ("pv", "price volume") or not cats:
                cats[cat] = cats.get(cat, 0) + 1
    if not cats:
        return "pv"
    non_pv = {k: v for k, v in cats.items() if k not in ("pv", "price volume")}
    pool = non_pv or cats
    return max(pool, key=pool.get)


def build(brain: Brain, store: Store, since: str = "2024-01-01") -> List[dict]:
    t0 = time.time()
    rows = []
    for a in collect(brain, since):
        r = SimResult.from_alpha(a)
        if not is_candidate(r):
            continue
        rows.append(dict(alpha_id=r.alpha_id, quality=quality(r), sharpe=r.sharpe, fitness=r.fitness,
                         turnover=r.turnover, drawdown=r.drawdown,
                         expr=(a.get("regular") or {}).get("code", ""),
                         settings=json.dumps(a.get("settings") or {})))
    rows.sort(key=lambda x: x["quality"], reverse=True)
    submitted = [a["id"] for a in collect(brain, "2020-01-01", status="ACTIVE", min_sharpe=0, min_fitness=0)]

    pnls = load_pnls(brain, store, submitted + [r["alpha_id"] for r in rows])
    corr = Corr({k: daily_returns(v) for k, v in pnls.items()})
    rows = [r for r in rows if r["alpha_id"] in corr.z]  # no PnL, no verdict
    kept, worst = greedy([r["alpha_id"] for r in rows], [s for s in submitted if s in corr.z], corr)
    keep = set(kept)

    for r in rows:
        r["category"] = categorize(store, r["expr"])
        r["max_corr"], r["corr_with"] = worst[r["alpha_id"]]
    queued = interleave([r for r in rows if r["alpha_id"] in keep])

    # Keep verdicts BRAIN already gave us (submitted / rejected at submit time).
    final = {r["alpha_id"]: r["status"] for r in store.q(
        "SELECT alpha_id, status FROM queue WHERE status IN ('submitted','rejected')")}
    now = time.time()
    store.db.execute("DELETE FROM queue WHERE status NOT IN ('submitted','rejected')")
    pos = 0
    for r in queued + [r for r in rows if r["alpha_id"] not in keep]:
        if r["alpha_id"] in final:
            continue
        status = "queued" if r["alpha_id"] in keep else "dup"
        if status == "queued":
            pos += 1
        store.db.execute(
            "INSERT OR REPLACE INTO queue VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["alpha_id"], pos if status == "queued" else None, status, r["quality"], r["sharpe"],
             r["fitness"], r["turnover"], r["drawdown"], r["category"], r["max_corr"], r["corr_with"],
             r["expr"], r["settings"], "", now))
    store.db.execute("INSERT OR REPLACE INTO meta VALUES('queue_built', ?)", (str(now),))
    store.commit()
    clean(store)
    log.info("Queue built in %.0fs: %d candidates -> %d mutually uncorrelated (vs %d submitted)",
             time.time() - t0, len(rows), pos, len(submitted))
    return queued


def clean(store: Store) -> Dict[str, int]:
    """Drop junk the queue has superseded; the queue is the source of truth now.

    Keeps: sims (dedupe memory), fields, queued/submitted rows, the PnL cache
    (every rebuild re-ranks the whole stockpile and needs it).
    """
    n = {}
    n["rejected_alphas"] = store.db.execute("DELETE FROM alphas WHERE state='rejected'").rowcount
    n["stale_ready"] = store.db.execute(
        "DELETE FROM alphas WHERE state='ready' AND alpha_id IN "
        "(SELECT alpha_id FROM queue WHERE status IN ('dup','rejected'))").rowcount
    n["submitted_rows"] = store.db.execute(
        "UPDATE alphas SET state='submitted' WHERE state='ready' AND alpha_id IN "
        "(SELECT alpha_id FROM queue WHERE status='submitted')").rowcount
    store.commit()
    try:
        store.db.execute("VACUUM")
    except Exception as e:  # miner holds the DB on another connection: compact next time
        log.info("VACUUM skipped: %s", e)
    log.info("Cleaned DB: %s", n)
    return n


def age_hours(store: Store) -> float:
    row = store.q("SELECT value FROM meta WHERE key='queue_built'")
    return (time.time() - float(row[0]["value"])) / 3600 if row else float("inf")


def show(store: Store, n: int = 30) -> None:
    rows = store.queued()
    by_cat: Dict[str, int] = {}
    for r in rows:
        by_cat[r["category"]] = by_cat.get(r["category"], 0) + 1
    print(f"Queue: {len(rows)} uncorrelated ready  |  built {age_hours(store):.1f}h ago  |  {by_cat}")
    for r in rows[:n]:
        print(f"  #{r['pos']:<3} {r['alpha_id']}  Q={r['quality']:.2f} S={r['sharpe']:.2f} F={r['fitness']:.2f} "
              f"TO={r['turnover']:.2f} DD={r['drawdown']:.3f} maxcorr={r['max_corr']:.2f}  [{r['category']}]  "
              f"{r['expr'][:70]}")
