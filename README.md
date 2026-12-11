# brain-alpha-pipeline

A lean WorldQuant BRAIN alpha factory. Its goal is many **uncorrelated**, submittable alphas, and it gets there by sweeping a wide range of signals, not by tuning a few of them over and over.

## How it works

```
catalog ─► every usable field in every dataset you can access (ranked: high coverage, low crowding)
   │
explore ─► 3–5 structurally different templates per field
   │         xs_level   group_rank(x, industry)
   │         ts_level   ts_rank(x, 252)
   │         surprise   ts_zscore(x, 63)
   │         reversal   -ts_delta(x, 5)                 (daily data)
   │         per_cap    group_rank(x / cap, industry)   (fundamentals)
   │
refine ──► promising lineages only: flip the sign if negative, then single-axis
   │         moves over decay / neutralization / size-bucket / TOP1000
   │
check ───► BRAIN's own IS checks, then the full /check (SELF + PROD correlation)
   │
lock ────► a field that produces a READY alpha is closed (its siblings would be correlated)
   │
submit ──► fresh re-check before each submit, daily cap, round-robin across datasets
```

All state lives in one SQLite file (`state/factory.db`). In CI, the Actions cache carries it from one run to the next.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env            # BRAIN_USERNAME / BRAIN_PASSWORD
python -m factory doctor --sim  # verifies login, dataset access, one test simulation
python -m factory catalog       # discover datasets + fields
python -m factory harvest       # rescue already-simulated alphas that pass every check
python -m factory mine --minutes 60
python -m factory status
python -m factory submit        # dry run; add --live to actually submit
```

## GitHub Actions

`factory.yml` runs every 6 hours, mines for about 5.5 hours, then submits.

- **Secrets:** `BRAIN_USERNAME`, `BRAIN_PASSWORD`, optional `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
- **Variables:**
  - `AUTO_SUBMIT=true` turns on real submission. Without it, submission is a dry run.
  - `FACTORY_SUBMITS_PER_DAY` caps daily submissions (default 5).
  - `FACTORY_CONCURRENCY` sets how many simulations run at once (default 3).
  - `FACTORY_DATASETS` lists which datasets to mine (default `auto`, meaning every dataset you can access).
- **Manual run:** *Actions → factory → Run workflow*, with `mode` set to `harvest`, `submit`, `catalog` or `mine`.

## Tuning

| Knob | Default | Effect |
|---|---|---|
| `FACTORY_FIELD_BUDGET` | 14 | Most simulations spent on one field before moving on |
| `FACTORY_REFINE_THRESHOLD` | 0.6 | Score at which a lineage gets refined, where score = min(\|Sharpe\|/1.25, \|Fitness\|) |
| `FACTORY_MIN_COVERAGE` | 0.3 | Skips sparse fields |

To add a signal shape, add a template in `factory/recipes.py`. That is the main lever for yield.

The previous pipeline is preserved at git tag `legacy-v1`.
