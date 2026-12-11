"""Harvest already-simulated passers from BRAIN, and submit ready alphas."""
from __future__ import annotations

import logging
from collections import defaultdict, deque
from datetime import datetime
from typing import List
from zoneinfo import ZoneInfo

from .brain import Brain, SimResult, checks_verdict
from .config import MIN_FITNESS, MIN_SHARPE, Config
from .notify import Notifier
from .recipes import is_candidate
from .store import Store

log = logging.getLogger("factory.submit")
BRAIN_TZ = ZoneInfo("America/New_York")  # BRAIN's day boundary


def harvest(brain: Brain, store: Store, max_items: int = 3000) -> int:
    """Find UNSUBMITTED alphas on BRAIN (from any past run or tool) that pass every check.

    Thousands of simulations from the old pipeline live on BRAIN; some already
    clear every gate and were simply never submitted.
    """
    known = {r["alpha_id"] for r in store.q("SELECT alpha_id FROM alphas")}
    filters = {"status": "UNSUBMITTED", "order": "-is.sharpe",
               "is.sharpe>": MIN_SHARPE, "is.fitness>": MIN_FITNESS}
    rows = list(brain.my_alphas(max_items, **filters))
    if not rows:  # server rejected the filters: fall back to a plain scan
        rows = list(brain.my_alphas(max_items, status="UNSUBMITTED"))
    found = 0
    for a in rows:
        res = SimResult.from_alpha(a)
        if res.alpha_id in known or not is_candidate(res):
            continue
        checks = brain.check(res.alpha_id)
        if not checks:
            continue  # transient: retry on the next harvest
        passed, failures, _ = checks_verdict(checks)
        expr = (a.get("regular") or {}).get("code", "")
        state = "ready" if passed else "rejected"
        store.add_alpha(res.alpha_id, state, expr=expr, settings=a.get("settings") or {},
                        sharpe=res.sharpe, fitness=res.fitness, turnover=res.turnover,
                        detail=",".join(failures), dataset="harvested")
        found += passed
        log.info("%s %s S=%.2f F=%.2f %s", state.upper(), res.alpha_id, res.sharpe, res.fitness,
                 ",".join(failures))
    log.info("Harvest: %d scanned, %d ready", len(rows), found)
    return found


def submitted_today(brain: Brain) -> int:
    today = datetime.now(BRAIN_TZ).date()
    n = 0
    for a in brain.my_alphas(100, stage="OS", order="-dateSubmitted"):
        ts = a.get("dateSubmitted")
        if not ts:
            continue
        if datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(BRAIN_TZ).date() != today:
            break
        n += 1
    return n


def diversified(rows: List) -> List:
    """Round-robin across datasets so one dataset can't eat the daily quota."""
    by_ds = defaultdict(deque)
    for r in rows:
        by_ds[r["dataset"] or "?"].append(r)
    out = []
    while by_ds:
        for ds in list(by_ds):
            out.append(by_ds[ds].popleft())
            if not by_ds[ds]:
                del by_ds[ds]
    return out


def submit(brain: Brain, store: Store, cfg: Config, dry_run: bool = True,
           notifier: Notifier | None = None) -> int:
    notifier = notifier or Notifier()
    quota = cfg.submits_per_day - submitted_today(brain)
    ready = diversified(store.alphas("ready"))
    log.info("Submit: %d ready, quota left today %d%s", len(ready), max(quota, 0),
             " (dry run)" if dry_run else "")
    done = 0
    for a in ready:
        if done >= quota:
            break
        aid = a["alpha_id"]
        fresh = brain.get_alpha(aid)
        if fresh and not is_candidate(SimResult.from_alpha(fresh)):
            res = SimResult.from_alpha(fresh)
            detail = f"QUALITY: book {res.long_count}L/{res.short_count}S, S={res.sharpe:.2f} F={res.fitness:.2f}"
            store.set_alpha_state(aid, "rejected", detail)
            log.info("SKIP %s: %s", aid, detail)
            continue
        # Fresh check: correlation vs. everything submitted since it was found.
        checks = brain.check(aid)
        if not checks:
            log.info("SKIP %s: check unavailable, will retry next run", aid)
            continue
        passed, failures, pending = checks_verdict(checks)
        if not passed:
            store.set_alpha_state(aid, "rejected", ",".join(failures or pending))
            log.info("SKIP %s: %s", aid, ",".join(failures or pending))
            continue
        if dry_run:
            log.info("WOULD SUBMIT %s S=%.2f F=%.2f %s", aid, a["sharpe"], a["fitness"], a["expr"])
            done += 1
            continue
        ok, status = brain.submit(aid)
        if ok:
            done += 1
            store.set_alpha_state(aid, "submitted", status)
            log.info("SUBMITTED %s (%s)", aid, status)
            notifier.send(f"SUBMITTED {aid}  Sharpe {a['sharpe']:.2f}  Fitness {a['fitness']:.2f}\n{a['expr']}")
        else:
            store.set_alpha_state(aid, "rejected", status)
            log.warning("Submit failed %s: %s", aid, status)
    return done
