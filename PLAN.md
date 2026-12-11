# PLAN: Rebuilding brain-alpha-pipeline into a system that ships alphas

> Status: v2 rebuild on branch `rebuild/alpha-factory`. Old system frozen at tag `legacy-v1`.
> Owner goal: **200+ submitted, mutually uncorrelated BRAIN alphas.**

---

## 1. The goal, made measurable

| Metric | Definition | Target |
|---|---|---|
| **Submitted** | alphas with status ACTIVE on BRAIN | 200+ |
| **Uncorrelated** | every one passed BRAIN's SELF_CORRELATION (< 0.7) and PROD_CORRELATION at submit time | 100% (enforced, not hoped) |
| **Yield** | READY alphas per 100 simulations | measure in week 1; ≥ 1.0 is healthy |
| **Breadth** | distinct datasets among submitted alphas | ≥ 15 |
| **Waste** | sims that end in ERROR | < 10% |

`python -m factory status` reports all of these. Every change gets judged by **yield** and **breadth**. Lines of code, architecture and how clever the method is don't count.

---

## 2. Why v1 failed (post-mortem)

| # | Problem | Evidence | Consequence |
|---|---|---|---|
| 1 | **Depth instead of breadth** | ~800 queued variants of ~8 ideas, many differing only in `decay` | Siblings ρ≈0.95: one passes, the rest die on correlation |
| 2 | **5 datasets out of dozens** | hard-coded option8/9, model16/51, analyst4 | Field pool too small to yield 200 independent signals |
| 3 | **Negative signals discarded** | gate `sharpe >= 1.25`, no sign flip | Every strong inverted signal thrown away |
| 4 | **No submission loop** | QUALIFIED rows sat in Neon | Work never turned into score |
| 5 | **Sim-slot contention** | 4 overlapping workflows × 3 slots | 429 throttling, wasted runner hours |
| 6 | **Rebuilt BRAIN's checks locally** | local PnL correlation vs a 24-alpha cache | Stale, disagreed with BRAIN |
| 7 | **Infrastructure gravity** | Neon + alembic + FastAPI + 3 LLM chains + session cache in Postgres | Every failure mode was in plumbing, not in alpha research |
| 8 | **Script sprawl** | ~110 one-off scripts (`qualify_*`, `rescue_*`, `master_*_500`) | No single source of truth for what actually runs |

---

## 3. Design principles

1. **Breadth beats depth.** You get 200 uncorrelated alphas by finding 200 different signals. Tweaking parameters doesn't add new ones.
2. **BRAIN is the oracle.** Use its checks, correlation and alpha store. Never re-implement them locally.
3. **One process, one state file, one workflow.** SQLite on disk, carried between CI runs by the Actions cache.
4. **Close a field once it wins.** Its siblings are by construction correlated with the winner.
5. **Fail soft, resume always.** A crash or cache loss costs one run at most, never progress. `harvest` can rebuild the READY list from BRAIN itself.
6. **Every knob is an env var.** No code edits to tune.
7. **No LLM in the loop** until the deterministic sweep has had a fair run (§9).

---

## 4. Architecture

```
                     ┌────────────────────────── GitHub Actions: factory.yml ───────────────────────────┐
                     │  every 6h · one job · concurrency group "factory" · ~5.5h budget                 │
                     │                                                                                  │
  BRAIN API  ◄───────┤  restore state/ ─► python -m factory mine --submit ─► save state/ (cache+artifact)│
  (oracle)           └──────────────────────────────────────────────────────────────────────────────────┘

  factory/
  ├── brain.py      HTTP client: login/relogin, 429/5xx backoff, Retry-After polling,
  │                 simulate · get_alpha · check · submit · datasets · fields · my_alphas
  ├── catalog.py    datasets + fields from the API → ranked exploration list
  ├── recipes.py    field → expressions (templates), score, candidate gate, hill-climb neighbours
  ├── miner.py      scheduler: refinement heap > exploration deque; N sim threads + 2 check threads
  ├── submitter.py  harvest (rescue past passers) · daily-capped, re-checked, dataset-diverse submit
  ├── store.py      SQLite: datasets · fields · sims · alphas
  ├── notify.py     optional Telegram
  ├── config.py     env-driven knobs
  └── __main__.py   CLI: doctor · catalog · mine · harvest · submit · status
```

### Data model (`state/factory.db`)

| Table | Key | Purpose |
|---|---|---|
| `datasets` | id | value score, sims, errors, auto-`disabled` when mostly erroring (no access) |
| `fields` | id | coverage, crowding, priority, **state**: `new → exploring → won / done` |
| `sims` | sha1(expr+settings) | every simulation ever run, which dedupes across runs forever |
| `alphas` | alpha_id | `ready → submitted` or `rejected` (with the failing checks) |

### Threading model

The main thread owns all state and all SQLite writes. Worker threads only make BRAIN calls. That means no locks around state and no races.

### One run, step by step

1. Restore `state/` from the cache. If there are no fields yet, build the catalog.
2. `resume()`: rebuild the queues from the DB (unfinished sweeps plus the best open lineages).
3. Loop until the deadline:
   - Keep `FACTORY_CONCURRENCY` sims in flight. The next recipe comes from the refinement heap first, otherwise from exploration.
   - When a sim finishes: record it, score it, and either queue neighbours or launch a full check.
   - When a check finishes: mark the alpha READY and lock the field, or mark the lineage dead if it failed on correlation.
4. Submit: re-check each candidate, then submit up to the daily cap, rotating across datasets.
5. Save `state/` to the cache and upload it as an artifact.

---

## 5. Method

### 5.1 Field ranking

```
priority = coverage / (1 + ln(1 + alphaCount) / 3)
```

High coverage keeps the alpha diversified, which passes the concentration and sub-universe checks. Low `alphaCount` means less crowding, which passes PROD_CORRELATION. Exploration rotates across datasets, so no single dataset monopolises the slots.

### 5.2 Template tiers

**Tier 1, generic shapes (live now).** Every field gets 3–5 of these:

| Template | Expression | Idea |
|---|---|---|
| `xs_level` | `group_rank(x, industry)` | cheap or rich vs peers |
| `ts_level` | `ts_rank(x, 252)` | high or low vs its own year |
| `surprise` | `ts_zscore(x, 63)` | recent shock |
| `reversal` | `-ts_delta(x, 5)` | overreaction (daily data only) |
| `per_cap` | `group_rank(x / cap, industry)` | size-scaled value (fundamentals only) |

Here `x` is `ts_backfill(field, 120)` for quarterly or event data, `vec_avg(field)` for VECTOR fields, and the raw field for daily data.

**Tier 2, hypothesis templates (Phase 3).** These come from the research papers and use specific fields. Field names below are indicative: confirm them against `catalog`.

| Source | Signal | Shape |
|---|---|---|
| Ball-Brown, Bernard-Thomas, Martineau (PEAD) | earnings surprise drift | `ts_backfill(group_rank((actual_eps - est_eps)/abs(est_eps), industry), 60)` |
| Givoly-Lakonishok, Gleason-Lee | revision momentum | `ts_delta(est_eps_mean, 20) / abs(est_eps_mean)` |
| Diether-Malloy-Scherbina | dispersion → underperformance | `-rank(est_eps_std / abs(est_eps_mean))` |
| Sloan-style accruals, Cooper-Gulen-Schill | asset growth / accruals | `-rank(ts_delta(assets, 252) / ts_delay(assets, 252))` |
| Novy-Marx | gross profitability | `rank((sales - cogs) / assets)` |
| Piotroski | F-score composite | sum of 9 binary `ts_delta(...) > 0` terms |
| Frazzini-Pedersen, Blitz-van Vliet, Ang et al. | low beta / low vol / low idio-vol | `-rank(beta_last_60_days_spy)`, `-rank(unsystematic_risk_last_60_days)` |
| Xing-Zhang-Zhao, Bakshi-Kapadia-Madan | IV smirk | `-rank(implied_volatility_put_30 - implied_volatility_call_30)` |
| Bali-Hovakimian, Carr-Wu, Bollerslev | variance risk premium | `rank(historical_volatility_30 - implied_volatility_mean_30)` |
| Pan-Poteshman | put/call volume | `-ts_zscore(pcr_vol_30, 60)` |
| Rapach et al., Engelberg et al. | short interest | `-ts_zscore(short_interest / shares_out, 120)` |
| Cohen-Malloy-Pomorski, Lakonishok-Lee | opportunistic insider buying | `ts_sum(insider_net_buy, 60) / cap` |
| Lee-Swaminathan | momentum × volume | `ts_rank(returns, 252) * -rank(volume / adv20)` |
| Menzly-Ozbas, Cohen-Frazzini | linked-firm lead-lag | industry-return lead: `group_mean(ts_sum(returns, 20), industry) - ts_sum(returns, 20)` |
| Kakushadze 101 | formulaic price/volume | a curated 20 of the 101, converted to FastExpr |
| Da-Engelberg-Gao, Tetlock | attention / news tone | `ts_zscore(vec_avg(news_sentiment), 20)` |

**Tier 3, cross-dataset combos (Phase 3).** Pair two fields that each almost passed, from different datasets: `rank(a) + rank(b)` and `rank(a) * (rank(b) > 0.5)`. Combining weakly correlated near-misses is where 1.1-Sharpe signals become 1.4.

### 5.3 Scoring and the candidate gate

```
score = min(|Sharpe| / 1.25, |Fitness| / 1.0)     (halved if turnover is outside 1–70%)
candidate = Sharpe ≥ 1.25 and Fitness ≥ 1.0 and 1% ≤ TO ≤ 70% and no FAIL in BRAIN IS checks
```

Being a candidate triggers BRAIN's full `/check`, which includes SELF_CORRELATION and PROD_CORRELATION.

### 5.4 Refinement (hill-climb)

Refinement only happens when `score ≥ 0.6` and the lineage is within 0.1 of the field's best score. Each step changes one axis, best expected gain first:

1. **Sign:** if Sharpe < 0, the only move is to flip it.
2. **Decay:** turnover > 30% → 10, 20. Turnover < 5% → 0. Otherwise → 10, 0. (Fitness ∝ √(returns / max(TO, 12.5%)).)
3. **Neutralization:** SUBINDUSTRY, INDUSTRY, SECTOR, MARKET.
4. **Size-bucket wrapper:** `group_neutralize(e, bucket(rank(cap), range="0.1,1,0.1"))`. This strips the size factor, the most common reason for failing PROD_CORRELATION.
5. **Universe:** TOP1000, when Sharpe ≥ 1.0.

Budget: at most `FACTORY_FIELD_BUDGET` (14) sims per field. After that the field is marked `done`.

### 5.5 Correlation strategy

- **Between fields:** locking a field after a win is the main defence.
- **Against submitted alphas:** BRAIN's SELF_CORRELATION at mining time and again at submit time.
- **Against the crowd:** low-`alphaCount` field priority, the size-bucket wrapper, and PROD_CORRELATION.
- **Among READY, unsubmitted alphas:** submissions run one at a time with a fresh check before each, so the second of two correlated alphas fails automatically.

### 5.6 Submission policy

Each run first counts today's submissions on BRAIN (New York day). It then fills the remaining `FACTORY_SUBMITS_PER_DAY` quota with READY alphas, rotating across datasets. Any alpha that fails its fresh check is marked `rejected` with the reason. A check that times out leaves the alpha READY for the next run.

---

## 6. Throughput math (honest version)

| Quantity | Estimate |
|---|---|
| Sim duration | 1–3 min |
| Concurrent slots | 3 (BRAIN default; consultants get more) |
| Sims/day | ~1,500–2,500 |
| Usable fields (USA TOP3000, all datasets) | unknown until `catalog` runs, likely 2,000–8,000 |
| First-pass sims per field | ~4, plus refinements on ~10–20% of fields |
| Full USA first pass | ~1–2 weeks |
| **Real bottleneck** | **the submission cap.** 200 alphas at 5/day ≈ 40 days; at 10/day ≈ 20 days |

**Unknowns we'll measure in week 1:** yield per 100 sims, and which templates and datasets win. Everything after Phase 1 is tuned from that data, not from guesses.

---

## 7. Roadmap

| Phase | When | Work | Exit criteria |
|---|---|---|---|
| **0. Purge & verify** | Day 0 | Execute `DELETE.md`. Add secrets. Run `doctor --sim`, then `catalog` | Test sim returns an alpha. Catalog lists > 1,000 fields |
| **1. Harvest + first runs** | Days 1–3 | `harvest` (rescues old passers). Enable `factory.yml` with `AUTO_SUBMIT` off | ≥ 500 sims, error rate < 10%, first READY alphas |
| **2. Measure & tune** | Week 1–2 | Query `sims`: win rate by template and dataset. Drop dead templates. Raise budget on hot datasets. Turn on `AUTO_SUBMIT` | Yield ≥ 1 per 100 sims, submissions flowing daily |
| **3. Tier 2 + Tier 3** | Week 2–3 | Add hypothesis templates (§5.2) and near-miss pair combos | Yield on Tier 2/3 ≥ Tier 1 |
| **4. Scale out** | Week 3+ | Other regions (EUR/ASI/CHN, one DB per region via `FACTORY_DB`). Multi-simulation if you have consultant access | 200 submitted |

**Region note:** field IDs repeat across regions, so each region needs its own state file, e.g. `FACTORY_REGION=EUR FACTORY_UNIVERSE=TOP2500 FACTORY_DB=state/eur.db`. In the workflow that means a matrix job, one region per job, sharing the sim-slot budget.

---

## 8. Runbook

| Situation | Action |
|---|---|
| First setup | `cp .env.example .env` → `python -m factory doctor --sim` → `catalog` → `harvest` |
| Check progress | `python -m factory status`, or download the `factory-state` artifact and run `status` locally with `FACTORY_DB` pointing at it |
| Auth failure in CI | Re-set the `BRAIN_USERNAME`/`BRAIN_PASSWORD` secrets. Check whether BRAIN is asking for re-verification in the web UI |
| A dataset shows `[disabled]` | Expected for datasets you can't access. To retry: `UPDATE datasets SET disabled=0, errors=0 WHERE id='…'` |
| Yield low | In `sims`, group by template and dataset (via `fields`). Remove losing templates. Restrict `FACTORY_DATASETS` to winners temporarily |
| Many PROD_CORRELATION rejects | Prioritise lower-`alphaCount` fields. Make the size wrapper the first refinement move |
| Cache evicted (7 days idle) | Run `catalog` then `harvest`. Sims re-dedupe naturally on BRAIN's side and you lose only queue order |
| Turn on real submission | Repo variable `AUTO_SUBMIT=true`. Cap with `FACTORY_SUBMITS_PER_DAY` |

---

## 9. Deliberately NOT doing (and when to reconsider)

| Dropped | Why | Reconsider when |
|---|---|---|
| LLM idea generation | Free-tier rate limits, made-up field names, no measured lift in v1 | Tier 1–3 yield plateaus. Then use an LLM only to *propose templates*, judged by the same yield metric |
| Neon/Postgres | Quota outages killed runs. SQLite + cache is enough | Multiple machines need shared live state |
| Local PnL correlation, HRP, "10-axis decorrelator" | BRAIN's checks are authoritative and free | Never |
| Grid sweeps of one signal | Correlated by construction | Never |
| FastAPI service, Docker | Nothing to serve | A dashboard is actually wanted |

---

## 10. Risks and open questions

- **API details not yet verified live:** the harvest filter/sort params (they fall back to a plain scan), the `bucket(..., range=...)` syntax, and the `valueScore`/`coverage`/`alphaCount` keys. `doctor` plus the first run will confirm them.
- **Submission cap:** set `FACTORY_SUBMITS_PER_DAY` to whatever BRAIN actually allows your account.
- **Actions minutes:** the repo is public, so minutes are unlimited. A private repo would burn ~1,300 min/day.
- **Crowded datasets:** popular fields (price/volume, basic fundamentals) will hit PROD_CORRELATION more often. The ranking handles this, and the per-dataset numbers in `status` will confirm it.

---

## 11. About the research papers

The 89 papers are **not needed at runtime**, and the repo shouldn't carry them (7.4 MB of extracted text committed to git). What's useful in them is the *signal ideas*, and those are now distilled into the Tier 2 table in §5.2: about 16 templates. Keep the PDFs in a personal folder outside the repo. If a specific paper suggests a new shape, add one template line to `factory/recipes.py` and let the yield metric judge it.
