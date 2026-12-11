# DELETE.md: The Purge

> **About 470 files and roughly 40,000 lines go. 18 files stay.**
> Nothing is lost: all of it is frozen at git tag **`legacy-v1`**.
> `git checkout legacy-v1 -- <path>` brings back anything, any time.

The rule: **a file stays only if the running system imports it, runs it, or needs it to be configured.** "Might be useful someday" doesn't count. Git remembers it.

---

## 🔥 Kill list

### 1. The old engines: 239 files, ~2.5 MB
| Path | Files | Why it dies |
|---|---:|---|
| `brain_options/` | 185 | The v1 engine: 30 strategy folders × 5 boilerplate files, a 2,536-line Postgres layer, LLM adapter, "10-axis decorrelator", drip, optimizer, sweep, notifier. Replaced by `factory/` (~1,100 lines). |
| `brain_generators/` | 33 | Hand-written generators per paper. They produced the near-duplicate grid sweeps that killed yield. Their *ideas* survive as Tier 2 templates in `PLAN.md` §5.2. |
| `brain_risk_model/` | 19 | Second copy of the same architecture, for one category. Includes a duplicate `strategies.py` next to a `strategies/` package. |
| `brain_synthesis/` | 2 | One hard-coded "apex" blend, hundreds of correlated variants of it. |

### 2. Script graveyard: 91 files, ~1 MB
| Pattern | Examples | Why it dies |
|---|---|---|
| Miners, each "the final one" | `master_quintuple_vault_miner_500.py`, `master_omni_vault_miner_100.py`, `master_tri_vault_miner_300.py`, `autonomous_24h_vault_miner.py`, `cloud_multi_miner.py`, `run_resilient_100_miner.py`, `mine_*` | Six-plus competing entry points. Now there's one: `python -m factory mine`. |
| Rescue / qualify / salvage | `qualify_*` (7), `rescue_*`, `salvage_*`, `targeted_salvage_and_churn.py`, `fix_sub_universe_sharpe.py`, `run_precision_breakthrough.py` | Patching the symptoms of problem #1. Now `harvest` + refinement. |
| One-off inspectors | `inspect_*` (10), `check_*` (7), `debug_*`, `deep_db_search.py`, `find_*`, `print_qualified.py` | Ad-hoc Neon queries. Now `python -m factory status`. |
| Stats / reports | `hourly_*`, `live_*`, `stats_48h_audit.py`, `multi_day_analysis.py`, `detailed_*breakdown.py`, `october_1_audit.py` | Same. |
| Submit variants | `submit_daily_vault.py`, `submit_alpha_tonight.py`, `bank_submission_ready_alpha.py`, `send_reserve_tg_alert.py` | Now `python -m factory submit`. One of them hard-codes `c:\Users\pc\...`. |
| Experiments | `test_*.py` in scripts/ (9), `tune_breakeven_delta.py`, `patch_xzz_signals.py` | Never part of CI. Results lost anyway. |
| Misc | `purge_fake_alpha.py`, `mark_superseded.py`, `prune_db.py`, `extract_pdf_text.py`, `pull_exact_brain_fields.py` | Neon housekeeping and paper extraction. Field discovery is now `catalog`. |

### 3. Docs and research dump: 133 files, 7.6 MB (the biggest thing in the repo)
| Path | Why it dies |
|---|---|
| `docs/kb/extracted_text/` (89 papers) | Not needed at runtime. Their value is now ~16 template lines (`PLAN.md` §5.2). Keep the PDFs in a personal folder, not in git. |
| `docs/kb/*.md` | Agent instructions and "surgical extraction master plan" for the paper pipeline. |
| `docs/98_high_grade_alpha_arsenal_blueprint.md`, `MASTER_SCALE_ROADMAP_500_ALPHAS.md`, `RESEARCH_DRIVEN_UPDATE_PLAN_V0.2.0.md`, `institutional_sentiment_and_risk_canon.md`, `LAUNCH_BLOG_POST.md`, `archive/victory.md` | Plans and marketing for a system that's being deleted. Replaced by `PLAN.md`. |
| `docs/ARCHITECTURE.md`, `HOW_IT_WORKS.md`, `architecture/…` | Describe v1. `PLAN.md` §4 is the architecture now. |

### 4. Old tests: 20 files
`tests/test_drip.py`, `test_concurrency.py`, `test_notifier.py`, `test_decorrelator*.py`, `test_options_*.py`, `test_peer_genome.py`, … and `tests/fixtures/`. They test code that's being deleted. Replaced by `tests/test_factory.py` (14 tests, real HTTP polling paths, end-to-end miner).

### 5. Workflows: 11 files
| File | Why it dies |
|---|---|
| `mine_options.yml`, `mine_risk_model.yml`, `mine_analyst.yml`, `mine_apex.yml` | **Still scheduled.** They'd fight `factory.yml` for BRAIN's sim slots. These must go before the new workflow runs. |
| `run.yml`, `health.yml`, `monitor.yml`, `status.yml`, `daily_digest.yml`, `keepalive.yml` | Call `brain_options.run` or deleted scripts; mostly already disabled. Your uncommitted 2-line edit to `run.yml` goes with it. |
| `.github/.last-keepalive` | Keepalive commit target. |

### 6. Data and logs: 4 files, ~1 MB
| Path | Why it dies |
|---|---|
| `data/brain_fields_exact.json` | Static field list for 5 datasets. `catalog` fetches every dataset live. |
| `data/ref_pnls_cache.json` | 24-alpha PnL cache for local correlation. BRAIN's checks replace it. |
| `logs/*.log.err` | Empty error logs committed to git. |

### 7. Root clutter: 10 files
| File | Why it dies |
|---|---|
| `Dockerfile`, `docker-compose.yml` | Nothing to containerise: it's a CLI that runs in Actions. |
| `start_monitor.bat`, `start_vault_miner.bat` | Launch deleted scripts. |
| `GEMINI_GOAL.md` | Instructions for another agent; restricts to 5 datasets (the opposite of the new method). |
| `SETUP.md`, `CONTRIBUTING.md` | v1 setup (Neon, LLM keys). README covers setup. |
| `CITATION.cff` | Cites the v1 "institutional pipeline". |
| `SECURITY.md` | Scopes `scripts/`, `brain_core`, `brain_store`, none of which exist. |
| `.prettierrc` | No JS/MD formatting in the workflow. |
| `.agents/skills/alpha-specialist/` | Skill file for another agent tool, describing v1. |

---

## ✅ Keep list: the whole repo after the purge

```
.github/workflows/factory.yml   the one scheduled job
.github/workflows/ci.yml        tests on push
factory/                        9 modules, ~1,100 lines
tests/test_factory.py           14 tests
PLAN.md                         design, method, roadmap
DELETE.md                       this file
README.md                       quickstart
requirements.txt                requests, python-dotenv, tzdata, pytest
.env.example  .gitignore  .python-version  pytest.ini  LICENSE
```

---

## 🪓 Execute

```bash
git checkout rebuild/alpha-factory

git rm -r -q -f \
  brain_options brain_generators brain_risk_model brain_synthesis \
  scripts docs data logs .agents \
  Dockerfile docker-compose.yml start_monitor.bat start_vault_miner.bat \
  GEMINI_GOAL.md SETUP.md CONTRIBUTING.md CITATION.cff SECURITY.md .prettierrc \
  .github/.last-keepalive \
  .github/workflows/mine_options.yml .github/workflows/mine_risk_model.yml \
  .github/workflows/mine_analyst.yml .github/workflows/mine_apex.yml \
  .github/workflows/run.yml .github/workflows/health.yml .github/workflows/monitor.yml \
  .github/workflows/status.yml .github/workflows/daily_digest.yml .github/workflows/keepalive.yml

git ls-files tests | grep -v '^tests/test_factory.py$' | xargs git rm -q -f
find . -name __pycache__ -not -path './.git/*' -exec rm -rf {} +

python -m pytest -q          # 14 passed
git ls-files                 # should match the keep list
```

### Optional: shrink `.git` (73 MB)
The papers and old data still live in history. To actually reclaim the space, rewrite history with `git filter-repo --path docs --path data --invert-paths`, then force-push. **That's destructive and changes every commit hash.** Do it only if repo size bothers you, and only after `legacy-v1` is pushed somewhere you trust (or accept losing it).

### Recovery
```bash
git checkout legacy-v1 -- docs/kb/extracted_text     # restore any path
git checkout legacy-v1                                # inspect the whole old system
```
