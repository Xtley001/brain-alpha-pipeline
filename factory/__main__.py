"""CLI:  python -m factory <command>

  doctor            verify credentials + API access (optionally one test sim)
  catalog           (re)discover datasets & fields from BRAIN
  mine              run the miner for --minutes, optionally --submit at the end
  harvest           find already-simulated, unsubmitted alphas that pass all checks
  queue             rank + de-correlate every unsubmitted passer into the submission queue
  submit            submit the top of the queue (dry run unless --live)
  stats             competition rank, score, days of submission
  status            progress report
"""
from __future__ import annotations

import argparse
import logging
import os
import sys

from dotenv import load_dotenv

import threading

from . import ranking
from .brain import Brain, Settings
from .config import Config
from .notify import Notifier
from .store import Store


def _setup() -> tuple[Config, Store]:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname).1s %(name)s: %(message)s",
                        stream=sys.stdout)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    cfg = Config()
    return cfg, Store(cfg.db_path)


def _brain(cfg: Config) -> Brain:
    b = Brain(cfg.username, cfg.password)
    b.login(force=True)
    return b


def cmd_status(store: Store) -> None:
    q = store.q
    print("Fields   ", {r["state"]: r["n"] for r in q("SELECT state, COUNT(*) n FROM fields GROUP BY state")})
    s = q("SELECT COUNT(*) n, SUM(error IS NOT NULL) e, SUM(score>=1) p FROM sims")[0]
    print(f"Sims      {s['n']} total, {s['e'] or 0} errors, {s['p'] or 0} met Sharpe/Fitness")
    print("Alphas   ", {r["state"]: r["n"] for r in q("SELECT state, COUNT(*) n FROM alphas GROUP BY state")})
    print("\nYield by dataset (sims / ready+submitted):")
    for r in q("""SELECT d.id, d.sims, d.errors, d.disabled,
                         (SELECT COUNT(*) FROM alphas a WHERE a.dataset=d.id AND a.state IN ('ready','submitted')) won
                  FROM datasets d WHERE d.sims > 0 ORDER BY won DESC, d.sims DESC LIMIT 25"""):
        flag = "  [disabled]" if r["disabled"] else ""
        print(f"  {r['id']:<28} {r['sims']:>6} sims {r['errors']:>5} err {r['won']:>4} won{flag}")
    print("\nTop ready alphas:")
    for a in store.alphas("ready")[:15]:
        print(f"  {a['alpha_id']}  S={a['sharpe']:.2f} F={a['fitness']:.2f}  {a['expr'][:90]}")


def _build_queue(brain: Brain, cfg: Config) -> None:
    try:
        ranking.build(brain, Store(cfg.db_path))
    except Exception:  # never let the queue kill a mining run
        logging.getLogger("factory").exception("queue build failed")


def cmd_stats(brain: Brain, notifier: Notifier) -> None:
    rows = brain._req("GET", "/users/self/competitions").json().get("results") or []
    for c in rows:
        lb = c.get("leaderboard") or {}
        line = (f"{c.get('name')}: rank {lb.get('rank')}  score {lb.get('score')}  "
                f"days {lb.get('daysOfSubmission')}  IS {lb.get('isScore')}  uniq {lb.get('uniquenessScore')}")
        print(line)
        notifier.send(line)
    div = brain._req("GET", "/users/self/activities/diversity").json().get("alphas") or []
    cats = {d["dataCategory"]["name"]: d["alphaCount"] for d in div if (d.get("dataCategory") or {}).get("name")}
    print("Submitted by category:", cats)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="factory")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor"); d.add_argument("--sim", action="store_true")
    sub.add_parser("catalog")
    m = sub.add_parser("mine")
    m.add_argument("--minutes", type=float, default=60)
    m.add_argument("--refresh-catalog", action="store_true")
    m.add_argument("--submit", action="store_true", help="submit ready alphas when mining ends")
    h = sub.add_parser("harvest"); h.add_argument("--max", type=int, default=3000)
    s = sub.add_parser("submit"); s.add_argument("--live", action="store_true")
    qp = sub.add_parser("queue")
    qp.add_argument("--max-age", type=float, default=0, help="rebuild only if older than this many hours")
    qp.add_argument("--show", type=int, default=30)
    sub.add_parser("status")
    sub.add_parser("stats")
    args = p.parse_args(argv)

    cfg, store = _setup()
    notifier = Notifier(cfg.telegram_token, cfg.telegram_chat)
    if args.cmd == "status":
        cmd_status(store)
        return 0
    if args.cmd == "queue" and args.max_age and ranking.age_hours(store) < args.max_age:
        ranking.show(store, args.show)
        return 0

    brain = _brain(cfg)
    if args.cmd == "doctor":
        me = brain._req("GET", "/users/self").json()
        print("Logged in as:", me.get("id"), "| datasets visible:", len(brain.datasets(cfg.region, cfg.universe)))
        if args.sim:
            res = brain.simulate("rank(-ts_delta(close, 5))", Settings())
            print("Test sim:", res)
        return 0
    if args.cmd == "catalog":
        from . import catalog
        catalog.refresh(brain, store, cfg)
    elif args.cmd == "mine":
        from .miner import Miner
        # Rebuild a stale queue on a side thread (own DB connection): PnL fetches
        # are plain GETs, so they don't take a simulation slot from the miner.
        qt = None
        if ranking.age_hours(store) >= 20:
            qt = threading.Thread(target=_build_queue, args=(brain, cfg), daemon=True)
            qt.start()
        Miner(cfg, brain, store, notifier).run(args.minutes, args.refresh_catalog)
        if qt is not None:
            qt.join(timeout=1800)
        if args.submit:
            from .submitter import submit
            submit(brain, store, cfg, dry_run=os.environ.get("AUTO_SUBMIT", "").lower() != "true",
                   notifier=notifier)
    elif args.cmd == "harvest":
        from .submitter import harvest
        harvest(brain, store, args.max)
    elif args.cmd == "queue":
        ranking.build(brain, store)
        ranking.show(store, args.show)
        return 0
    elif args.cmd == "stats":
        cmd_stats(brain, notifier)
        return 0
    elif args.cmd == "submit":
        from .submitter import submit
        submit(brain, store, cfg, dry_run=not args.live, notifier=notifier)
    cmd_status(store)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
