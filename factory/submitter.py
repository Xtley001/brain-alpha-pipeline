"""Harvest already-simulated passers from BRAIN, and submit ready alphas."""
from __future__ import annotations

import logging
from collections import defaultdict, deque
from datetime import datetime
from typing import List
from zoneinfo import ZoneInfo

from .brain import Brain, SimResult, checks_verdict
from .config import MIN_FITNESS, MIN_SHARPE, Config
from .notify import Notifier, submitted_msg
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


def candidates(store: Store) -> List:
    """Ranked, mutually uncorrelated queue first; then fresh miner finds the
    queue hasn't seen yet (they get ranked at the next queue build)."""
    queued = list(store.queued())
    known = {r["alpha_id"] for r in store.q("SELECT alpha_id FROM queue")}
    fresh = [a for a in diversified(store.alphas("ready")) if a["alpha_id"] not in known]
    return queued + fresh


def _reject(store: Store, aid: str, detail: str) -> None:
    store.set_alpha_state(aid, "rejected", detail)
    store.set_queue_state(aid, "rejected", detail)


LOW_QUEUE = 10       # warn when fewer than this many uncorrelated alphas are left
FAIL_ALERT = 3       # warn after this many candidates fail their final check in a row


def submit(brain: Brain, store: Store, cfg: Config, dry_run: bool = True,
           notifier: Notifier | None = None, picks: List | None = None) -> int:
    """Submit up to today's quota. `picks` (if given) collects what was (or would be) submitted."""
    notifier = notifier or Notifier()
    picks = picks if picks is not None else []
    quota = cfg.submits_per_day - submitted_today(brain)
    ready = candidates(store)
    log.info("Submit: %d ready, quota left today %d%s", len(ready), max(quota, 0),
             " (dry run)" if dry_run else "")
    done = streak = 0
    for a in ready:
        if done >= quota:
            break
        if streak == FAIL_ALERT and not dry_run:
            notifier.send(f"⚠️ <b>{FAIL_ALERT} candidates in a row failed BRAIN's final check</b>\n"
                          "The queue may be stale. Still trying the next ones; "
                          "rebuild with <code>python -m factory queue</code>.")
        aid = a["alpha_id"]
        fresh = brain.get_alpha(aid)
        if fresh and fresh.get("status") not in (None, "UNSUBMITTED"):
            store.set_queue_state(aid, "submitted", fresh.get("status"))
            continue  # submitted by hand / elsewhere
        if fresh and not is_candidate(SimResult.from_alpha(fresh)):
            res = SimResult.from_alpha(fresh)
            detail = f"QUALITY: book {res.long_count}L/{res.short_count}S, S={res.sharpe:.2f} F={res.fitness:.2f}"
            _reject(store, aid, detail)
            log.info("SKIP %s: %s", aid, detail)
            continue
        # Fresh check: correlation vs. everything submitted since it was queued,
        # and PROD_CORRELATION, which can't be computed locally.
        checks = brain.check(aid)
        if not checks:
            log.info("SKIP %s: check unavailable, will retry next run", aid)
            continue
        passed, failures, pending = checks_verdict(checks)
        if not passed:
            _reject(store, aid, ",".join(failures or pending))
            log.info("SKIP %s: %s", aid, ",".join(failures or pending))
            streak += 1
            continue
        streak = 0
        if dry_run:
            log.info("WOULD SUBMIT %s S=%.2f F=%.2f %s", aid, a["sharpe"], a["fitness"], a["expr"])
            picks.append(dict(a))
            done += 1
            continue
        ok, status = brain.submit(aid)
        if ok:
            done += 1
            store.set_alpha_state(aid, "submitted", status)
            store.set_queue_state(aid, "submitted", status)
            log.info("SUBMITTED %s (%s)", aid, status)
            picks.append(dict(a))
            notifier.send(submitted_msg(dict(a), len(store.queued()), cfg.submits_per_day))
        else:
            _reject(store, aid, status)
            log.warning("Submit failed %s: %s", aid, status)
    left = len(store.queued())
    if not dry_run and left < LOW_QUEUE:
        notifier.send(f"🟡 <b>Queue low</b>: {left} uncorrelated alphas left "
                      f"(~{left // max(cfg.submits_per_day, 1)} days of streak). Mine new datasets.")
    if not dry_run and quota > 0 and done == 0 and ready:
        notifier.send("🚨 <b>Streak at risk</b>: nothing submitted today, every candidate failed "
                      "its final check. Submit one by hand before midnight ET.")
    return done
