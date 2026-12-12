# TAKEOVER: top 3 in Nigeria, then hold it

> Written 2026-12-12. Every number below was measured today against the live BRAIN account, not estimated.

---

## 0. Where we stand (measured today)

| Thing | Value |
|---|---|
| Competition | **Challenge – Nigeria** (scoring: PERFORMANCE) |
| Current rank | **732** |
| Score | 0.27 · IS score 5466 · uniqueness 0.68 |
| Days of submission | **1** ← this is the cheapest lever we have |
| Submitted (ACTIVE) alphas | 24. Of those, 19 are Option and nearly all the same `call_breakeven − forward_price` idea |
| Unsubmitted alphas with Sharpe > 1.25 & Fitness > 1.0 | ~1,050 (BRAIN stops listing at 1,000, so there may be more) |
| …that also pass the IS checks and the book-balance gate | 628 |
| …in distinct structural families | 212 |
| …that pass BRAIN's full check incl. SELF_CORRELATION | **__CHECKED__** (top 60 family leaders tested) |
| Concurrent simulation cap | **3**: probed today, the 4th one gets `CONCURRENT_SIMULATION_LIMIT_EXCEEDED` |
| Multi-simulation (10 alphas per slot) | **403**: consultant-only |
| v2 miner throughput | 496 sims / 320 min ≈ **93 sims/hour** |
| v2 miner yield | 1 READY per 496 sims (≈ 0.2 per 100) |

### The bar (leaderboard screenshot, 2026-12-12)

| Rank | Score | Days of submission | IS score | Uniqueness |
|---|---|---|---|---|
| 1 | 0.78 | 59 | 10,881 | 0.75 |
| 2 | 0.76 | 58 | 10,278 | 0.74 |
| 3 | 0.75 | 40 | 9,928 | 0.63 |
| 4–17 | 0.71–0.74 | 31–60 | 9,663–11,748 | 0.58–0.77 |
| **Us** | **0.27** | **1** | **5,466** | **0.68** |

What it says:
- **Days of submission is the gap.** Every name in the top 17 has 31–60 days; we have 1. Our uniqueness (0.68) is already in the top-3 range.
- **IS score roughly doubles** (5.5k → ~10k). It rises with the quality of what we submit, so the queue goes best-first.
- Rank 3 got there with 40 days. Ranks 1–2 have ~58. **Plan for ~60 days of unbroken submissions.**
- The API doesn't expose the full leaderboard (every path returned 404). `python -m factory stats` tracks our own row.

---

## 1. The hard truths (read this before "5x")

### 1a. More servers / more API calls does NOT make it faster
BRAIN limits **each account** to 3 simulations running at once. The CI miner already holds all 3 slots. When I fired extra sims today, every one was rejected. So:

- 2 runners, 10 runners, a bigger VPS: **zero extra sims**. They only fight each other for the same 3 slots (that's exactly how v1 wasted its time).
- Multiple accounts: against BRAIN's terms, and gets you banned from the competition you want to win. Not doing that.
- Multi-simulation would give ~5–10x, but it's **consultant-only**. Getting high enough in the rankings to earn a consultant invite is how that gets unlocked ("top rankers may get consultant invites every week").

**Max theoretical throughput = 3 slots × 24h ≈ 2,200 sims/day.** We currently do ~1,950/day. There's ~10% left on the table, and that's the idle gap you noticed (§3).

### 1b. So "5x" has to come from yield per sim, not sims per hour
Going from 0.2 → 1.0 READY per 100 sims is a 5x, at the same API cost. That's where all the effort goes (§4).

### 1c. Is 1,000 uncorrelated strong alphas possible?
Not soon, and anyone who says otherwise is lying to you:

- At 2,200 sims/day and a *good* yield of 1 per 100 → ~20/day before correlation. But each new alpha must be uncorrelated with **every** one already submitted, so yield **falls** as the pool grows.
- Realistic: **60–150 truly uncorrelated in the next 2 months**, then a slower climb. 1,000 is a year-scale goal and needs consultant-level access (multi-sim, more regions/universes).
- And it doesn't matter for the goal. **Top 3 for 2 weeks needs ~14–28 good alphas submitted 1–2/day with no missed day.** We almost certainly have that already, sitting in the stockpile.

### 1d. Why the "simple" one looks better than the research-paper one
Honest credit: it mostly isn't. The ~1,000 passing alphas in the stockpile were **made by v1** (Sept, your papers + pipeline). v1's problem was never finding signals. It (a) never submitted them and (b) made ~30 near-copies of each idea, so after the first one, the rest fail correlation. v2's real contributions are **breadth** (all 3,800+ fields instead of 5 datasets), **closing a field once it wins**, and **an actual submit loop**. v2's own new-alpha yield so far (1 per 496 sims) is low, and §4 is how to fix it.

---

## 2. The streak plan (this is what gets top 3)

**Rule: never miss a day. Exactly 1/day.** "Days of submission" counts days, not alphas, so one a day buys the most streak per alpha. Never 5 in one day, then nothing.

**Start: early January 2027** (your call: fresh year, not the holiday wind-down). Until then the miner runs flat out and only stockpiles.

1. ✅ **Auto-submit is off.** `AUTO_SUBMIT=false` and `FACTORY_SUBMITS_PER_DAY=1` (done 2026-12-12). The run that would have submitted 3 was cancelled; its state was saved. Every run now logs `WOULD SUBMIT …` so you can see what it would pick. **To start the streak in January, set `AUTO_SUBMIT=true`. That's all.**
2. **Build the ranked, de-duplicated queue** (`python -m factory queue`, to build):
   - pull every unsubmitted passer from BRAIN (filter by date ranges to get past the 1,000-item cap)
   - fetch each one's daily PnL and compute **pairwise correlation between the candidates themselves**. BRAIN's SELF_CORRELATION only compares against *submitted* alphas, so two stockpiled twins both look "clean" until one gets submitted
   - **greedy pick**: sort by quality score, take the best, drop everything with ρ > 0.7 to it, repeat. When two candidates are correlated, **the higher-quality one wins**, exactly as you asked
   - quality score = Fitness first, then Sharpe, penalise drawdown, turnover > 0.4 and lopsided long/short books
   - also drop anything with ρ > 0.7 to the 24 already submitted (BRAIN's own check, run at queue-build time)
3. **Daily submitter** (cron, once a day, e.g. 14:00 UTC = 09:00 ET):
   - take the top of the queue → **re-run BRAIN's full check right before submitting** (yesterday's submission may have made it correlated) → submit
   - if it fails, try the next one; if 3 in a row fail, Telegram you
   - **queue-depth alarm**: if fewer than 10 days' worth remain, Telegram you and swing the miner harder at new datasets
4. **Mix datasets.** Uniqueness score (0.68) and diversity both matter. Don't submit 14 option alphas in a row. Round-robin categories: option → pv → fundamental → analyst → sentiment → …

Two weeks at 1–2/day = 14–28 alphas. Start with the ones that survived §0's check.

---

## 3. Kill the idle gaps (the "off/on" you noticed)

Today: cron every 6h, mining 320 min + ~5 min setup → **~35 min idle every 6h (~10%)**.

GitHub Actions jobs are capped at 6h, so one process can't run forever there. Options, best first:

| Option | Idle | Effort |
|---|---|---|
| **Self-chaining**: last step of each run triggers the next run (`gh workflow run factory.yml`), mining 345 min | ~2 min / 6h | small |
| **Always-on box** (any cheap VPS / spare PC) running `python -m factory mine --minutes 1e9` under systemd | ~0 | small, costs a few $/mo |
| Bump minutes 320 → 345 and keep cron | ~10 min / 6h | 1 line |

Stop CI mining before you start a VPS. Both at once just share the same 3 slots.

The checks and the submit step must not block sims either. They already run on separate threads; keep it that way.

---

## 4. 5x yield: where the real speed is

Ordered by expected payoff per hour of work:

1. **Mine the stockpile's winners for siblings in *other* fields.** The v1 option idea works. Apply the *shape* (`trade_when(volume>adv20, group_neutralize(rank(ts_decay_linear(X))))`) to fields from other datasets, which are uncorrelated by construction.
2. **Steer the field queue by measured hit-rate per dataset.** Spend sims where READY/sim is highest; deprioritise datasets with 0 hits after N sims. The `status` command already tracks this, so feed it back into `next_fields`.
3. **Settings sweep only on near-misses**: decay, neutralization (SUBINDUSTRY ↔ INDUSTRY ↔ MARKET) and truncation, but only when the first result is ≥ 0.8 of the threshold. Already partly there (`refine_threshold`). Tune it from data.
4. **Sign-flip for free**: any strongly *negative* result is a strong positive one. v2 already does this; keep it.
5. **Operator combos known to lift Fitness**: `ts_decay_linear`, `trade_when(volume > adv20 …)` to cut turnover, `group_neutralize(…, subindustry)`, `ts_backfill` for sparse fundamentals.
6. **Pre-filter the stockpile before it wastes check calls**: local PnL correlation (§2.2) is cheap. BRAIN checks are slow and rate-limited.

Target: 0.2 → 1.0 READY per 100 sims within a week. That's ~20 candidates/day before correlation, plenty to keep a 2/day streak alive forever.

---

## 5. Order of execution

| When | What | Status |
|---|---|---|
| 2026-12-12 | `AUTO_SUBMIT=false`, `SUBMITS_PER_DAY=1`, cancel the run that would submit 3 | ✅ done |
| 2026-12-12 | `python -m factory queue`: PnL de-duplication, quality ranking, category interleave | ✅ built |
| 2026-12-12 | submitter takes the queue top-down, re-checks with BRAIN right before submitting, Telegram on low queue / 3 failures / missed day | ✅ built |
| 2026-12-12 | self-chaining mining runs (gap → job start-up only); `FACTORY_CHAIN=false` stops it | ✅ built |
| 2026-12-12 | yield: v1's `trade_when` gates as refinements; skip datasets dry after 150 sims | ✅ built |
| Dec 12 → Jan | mine non-stop, queue rebuilds itself every ~20h; target **≥ 75 queued** (60 days + failures) | running |
| **Early Jan** | set `AUTO_SUBMIT=true` → 1/day, every day | you |
| Weekly | `python -m factory stats` + leaderboard screenshot; check queue depth | you + me |

**The one number to watch until January: queue depth.** It needs to be ≥ 75 before the streak starts, so the streak can't run dry.

## 6. What we track

- rank, score, days-of-submission (pulled from `/users/self/competitions` daily)
- queue depth in days (`ready_uncorrelated / submits_per_day`)
- READY per 100 sims, sims/day, idle minutes/day
- datasets among submitted alphas
