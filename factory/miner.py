"""The mining loop.

Main thread owns all state; worker threads only talk to BRAIN.
Priority: refinements of promising lineages > exploring new fields.
"""
from __future__ import annotations

import heapq
import itertools
import json
import logging
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from . import catalog
from .brain import Brain, SimResult, checks_verdict
from .config import Config
from .notify import Notifier
from .recipes import Recipe, first_order, is_candidate, neighbors, score
from .store import Store, sim_key

log = logging.getLogger("factory.miner")


class Miner:
    def __init__(self, cfg: Config, brain: Brain, store: Store, notifier: Optional[Notifier] = None):
        self.cfg, self.brain, self.store = cfg, brain, store
        self.notify = notifier or Notifier()
        self._heap: List[Tuple[float, int, Recipe]] = []
        self._tie = itertools.count()
        self._explore: Deque[Recipe] = deque()
        self._pending: Set[str] = set()       # sim keys in flight
        self._checking: Set[str] = set()      # fields with a check in flight
        self._dead: Set[tuple] = set()        # lineages that hit correlation
        self.stats = {"sims": 0, "errors": 0, "candidates": 0, "ready": 0}
        self.found: List[Dict[str, Any]] = []  # READY this run, for the end-of-run digest

    # ------------------------------------------------------------ scheduling
    def _push_refine(self, recipes: List[Recipe], priority: float) -> None:
        for r in recipes:
            heapq.heappush(self._heap, (-priority, next(self._tie), r))

    def _usable(self, r: Recipe) -> Optional[str]:
        """Return the sim key if `r` should run now, else None."""
        if r.lineage in self._dead or r.field in self._checking:
            return None
        f = self.store.field(r.field)
        if f is None or f["state"] in ("won", "done"):
            return None
        if f["sims"] >= self.cfg.field_budget:
            self.store.set_field(r.field, state="done")
            return None
        key = sim_key(r.expression, asdict(r.settings))
        if key in self._pending or self.store.seen(key):
            return None
        return key

    def next_recipe(self) -> Optional[Tuple[Recipe, str]]:
        while self._heap:
            _, _, r = heapq.heappop(self._heap)
            key = self._usable(r)
            if key:
                return r, key
        while True:
            if not self._explore:
                rows = self.store.next_fields(25)
                if not rows:
                    return None
                for row in rows:
                    self.store.set_field(row["id"], state="exploring")
                    self._explore.extend(first_order(row["id"], row["dataset"], row["type"],
                                                     row["category"], self.cfg.region, self.cfg.universe))
            r = self._explore.popleft()
            key = self._usable(r)
            if key:
                return r, key

    def resume(self) -> None:
        """Rebuild in-memory queues after a restart (CI runs are ephemeral)."""
        rows = self.store.q(
            "SELECT id, dataset, type, category FROM fields WHERE state='exploring' AND sims < 5")
        for row in rows:  # unfinished first-order sweeps; finished ones dedupe away
            self._explore.extend(first_order(row["id"], row["dataset"], row["type"],
                                             row["category"], self.cfg.region, self.cfg.universe))
        best = self.store.q(
            """SELECT s.* FROM sims s JOIN fields f ON f.id = s.field
               WHERE f.state='exploring' AND s.score >= ? ORDER BY s.score DESC LIMIT 300""",
            (self.cfg.refine_threshold,),
        )
        for s in best:
            r = Recipe.from_dict(json.loads(s["recipe"]))
            res = SimResult(alpha_id=s["alpha_id"], sharpe=s["sharpe"], fitness=s["fitness"],
                            turnover=s["turnover"])
            self._push_refine(neighbors(r, res), s["score"])
        log.info("Resumed: %d fields mid-sweep, %d refinements queued", len(rows), len(self._heap))

    # -------------------------------------------------------------- handlers
    def on_sim(self, r: Recipe, key: str, res: SimResult) -> bool:
        """Record a simulation. Returns True if it deserves a full check."""
        self._pending.discard(key)
        sc = score(res)
        self.stats["sims"] += 1
        self.store.record_sim(key, r.field, r.expression, asdict(r.settings), r.to_dict(), res, sc)
        self.store.dataset_result(r.dataset, error=not res.ok)
        f = self.store.field(r.field)
        best = max(sc, f["best_score"] if f else 0.0)
        self.store.set_field(r.field, sims=(f["sims"] if f else 0) + 1, best_score=best)

        if not res.ok:
            self.stats["errors"] += 1
            log.info("  ERR  %-40s %s", r.field[:40], (res.error or "")[:120])
            return False
        log.info("  %s  S=%+.2f F=%+.2f TO=%4.1f%% score=%.2f  %s | %s",
                 "PASS" if is_candidate(res) else "    ", res.sharpe, res.fitness,
                 res.turnover * 100, sc, r.template, r.expression[:90])

        if f is not None and f["state"] == "won":
            return False  # a sibling already won this field while this sim was in flight
        if is_candidate(res) and r.field not in self._checking:
            self.stats["candidates"] += 1
            self._checking.add(r.field)
            return True
        # Hill-climb only from lineages near the field's best.
        if sc >= self.cfg.refine_threshold and sc >= best - 0.1:
            self._push_refine(neighbors(r, res), sc)
        return False

    def on_check(self, r: Recipe, res: SimResult, checks: List[Dict[str, Any]]) -> None:
        self._checking.discard(r.field)
        passed, failures, pending = checks_verdict(checks)
        if not checks:
            passed = True  # check endpoint timed out; submit() re-checks before submitting
        if passed:
            self.stats["ready"] += 1
            self.store.add_alpha(res.alpha_id, "ready", r.field, r.dataset, r.expression,
                                 asdict(r.settings), res.sharpe, res.fitness, res.turnover)
            self.store.set_field(r.field, state="won")
            self.brain.set_properties(res.alpha_id, f"factory_{r.field}_{r.template}", ["factory"])
            log.info("READY %s  S=%.2f F=%.2f  %s", res.alpha_id, res.sharpe, res.fitness, r.expression)
            self.found.append(dict(alpha_id=res.alpha_id, dataset=r.dataset, expr=r.expression,
                                   sharpe=res.sharpe, fitness=res.fitness, turnover=res.turnover))
            return
        detail = ",".join(failures or pending) or "no checks returned"
        log.info("CHECK FAIL %s (%s)", res.alpha_id, detail)
        if "CORRELATION" in detail:
            self._dead.add(r.lineage)  # redundant signal: stop this lineage
            self.store.add_alpha(res.alpha_id, "rejected", r.field, r.dataset, r.expression,
                                 asdict(r.settings), res.sharpe, res.fitness, res.turnover, detail)
        else:
            self._push_refine(neighbors(r, res), score(res))

    # ------------------------------------------------------------------ loop
    def run(self, minutes: float, refresh_catalog: bool = False) -> Dict[str, int]:
        if refresh_catalog or self.store.field_count() == 0:
            catalog.refresh(self.brain, self.store, self.cfg)
        self.resume()
        deadline = time.time() + minutes * 60
        sims = ThreadPoolExecutor(self.cfg.concurrency, thread_name_prefix="sim")
        checks = ThreadPoolExecutor(2, thread_name_prefix="check")
        inflight: Dict[Future, tuple] = {}
        try:
            while True:
                n_sims = sum(1 for v in inflight.values() if v[0] == "sim")
                while time.time() < deadline and n_sims < self.cfg.concurrency:
                    nxt = self.next_recipe()
                    if nxt is None:
                        break
                    r, key = nxt
                    self._pending.add(key)
                    inflight[sims.submit(self.brain.simulate, r.expression, r.settings)] = ("sim", r, key)
                    n_sims += 1
                if not inflight:
                    break
                done, _ = wait(list(inflight), timeout=30, return_when=FIRST_COMPLETED)
                for fut in done:
                    kind, r, extra = inflight.pop(fut)
                    try:
                        out = fut.result()
                    except Exception as e:  # never let one bad call kill a 6h run
                        log.exception("worker failed")
                        out = SimResult(error=str(e)) if kind == "sim" else []
                    if kind == "sim":
                        if self.on_sim(r, extra, out):
                            inflight[checks.submit(self.brain.check, out.alpha_id)] = ("check", r, out)
                    else:
                        self.on_check(r, extra, out)
        finally:
            sims.shutdown(wait=False, cancel_futures=True)
            checks.shutdown(wait=False, cancel_futures=True)
        log.info("Mining done: %s", self.stats)
        return self.stats
