"""Turning data fields into Fast Expressions, and improving promising ones.

Philosophy: 200 uncorrelated alphas come from 200 *different signals*, not
from 200 parameter tweaks of one signal. So:
  * every usable field gets a few structurally different first-order templates;
  * a negative result is a positive alpha with the sign flipped;
  * only promising lineages get a small hill-climb over settings;
  * once a field produces a submittable alpha, the field is closed.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any, Dict, List

from .brain import Settings, SimResult
from .config import MIN_FITNESS, MIN_SHARPE

NEUTRALIZATIONS = ("SUBINDUSTRY", "INDUSTRY", "SECTOR", "MARKET")

# Categories whose fields update daily: no need to forward-fill.
_DAILY_HINTS = ("price", "volume", "option", "pv", "imbalance")


def base_term(field_id: str, field_type: str, category: str) -> str:
    x = f"vec_avg({field_id})" if (field_type or "").upper() == "VECTOR" else field_id
    cat = (category or "").lower()
    if any(h in cat for h in _DAILY_HINTS):
        return x
    # Quarterly / event data: carry the last value forward so ts_* ops see a series.
    return f"ts_backfill({x}, 120)"


# Structurally different shapes of the same field: each captures a different
# economic idea, so siblings are not near-copies of each other.
TEMPLATES: Dict[str, str] = {
    "xs_level": "group_rank({x}, industry)",           # cheap vs. peers today
    "ts_level": "ts_rank({x}, 252)",                   # high vs. own 1y history
    "surprise": "ts_zscore({x}, 63)",                  # recent deviation / shock
}
DAILY_EXTRA = {"reversal": "-ts_delta({x}, 5)"}       # short-term overreaction
FUNDAMENTAL_EXTRA = {"per_cap": "group_rank({x} / cap, industry)"}  # size-scaled value

WRAPS: Dict[str, str] = {
    "none": "{e}",
    # Neutralize against size deciles: kills the most common hidden factor,
    # which is what usually trips PROD_CORRELATION.
    "size": 'group_neutralize({e}, bucket(rank(cap), range="0.1,1,0.1"))',
    # The two shapes behind most v1 winners: both cut turnover, which is the
    # main thing between a Sharpe-1.3 signal and Fitness > 1.
    "liquid": "trade_when(volume > adv20 * 0.8, {e}, -1)",            # trade only on active days
    "extreme": "trade_when(abs(rank({e}) - 0.5) > 0.3, {e}, -1)",     # trade only strong readings
}


@dataclass(frozen=True)
class Recipe:
    field: str
    dataset: str
    template: str
    core: str
    sign: int = 1
    wrap: str = "none"
    neutralization: str = "SUBINDUSTRY"
    decay: int = 4
    universe: str = "TOP3000"
    region: str = "USA"

    @property
    def expression(self) -> str:
        e = self.core if self.sign > 0 else f"-({self.core})"
        return WRAPS[self.wrap].format(e=e)

    @property
    def settings(self) -> Settings:
        return Settings(region=self.region, universe=self.universe, decay=self.decay,
                        neutralization=self.neutralization)

    @property
    def lineage(self) -> tuple:
        return (self.field, self.template)

    def with_(self, **kw: Any) -> "Recipe":
        return replace(self, **kw)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Recipe":
        return cls(**d)


def first_order(field_id: str, dataset: str, field_type: str, category: str,
                region: str = "USA", universe: str = "TOP3000") -> List[Recipe]:
    x = base_term(field_id, field_type, category)
    cat = (category or "").lower()
    templates = dict(TEMPLATES)
    if any(h in cat for h in _DAILY_HINTS):
        templates.update(DAILY_EXTRA)
    if "fundamental" in cat:
        templates.update(FUNDAMENTAL_EXTRA)
    return [
        Recipe(field=field_id, dataset=dataset, template=name, core=t.format(x=x),
               region=region, universe=universe)
        for name, t in templates.items()
    ]


def score(res: SimResult) -> float:
    """Distance to submittable, sign-agnostic. 1.0 == just meets Sharpe & Fitness."""
    if not res.ok:
        return 0.0
    s = min(abs(res.sharpe) / MIN_SHARPE, abs(res.fitness) / MIN_FITNESS)
    if res.turnover > 0.7 or res.turnover < 0.01:
        s *= 0.5
    return round(s, 4)


MIN_BOOK_BALANCE = 0.3  # e.g. 793 long vs 122 short (0.15) is a fluke-prone book


def is_candidate(res: SimResult) -> bool:
    """Clean in-sample: worth running the (slow) full submission check."""
    return (res.ok and res.sharpe >= MIN_SHARPE and res.fitness >= MIN_FITNESS
            and 0.01 <= res.turnover <= 0.7 and not res.failed_checks
            and res.book_balance >= MIN_BOOK_BALANCE)


def neighbors(r: Recipe, res: SimResult) -> List[Recipe]:
    """One-axis moves from `r`, most promising first."""
    if res.sharpe < 0:
        return [r.with_(sign=-r.sign)]  # same signal, right direction
    out: List[Recipe] = []
    # Decay is the strongest Fitness lever: Fitness ~ Sharpe*sqrt(|ret|/max(TO,.125)).
    if res.turnover > 0.30:
        decays = [10, 20]
    elif res.turnover < 0.05:
        decays = [0]
    else:
        decays = [10, 0]
    out += [r.with_(decay=d) for d in decays if d != r.decay]
    out += [r.with_(neutralization=n) for n in NEUTRALIZATIONS if n != r.neutralization]
    if r.wrap == "none":
        # Turnover-cutting gates first when Fitness is what's missing.
        gates = [r.with_(wrap="extreme"), r.with_(wrap="liquid")]
        # (High turnover is handled by decay first, the stronger lever.)
        fitness_short = res.sharpe >= 1.0 and res.fitness < MIN_FITNESS and res.turnover <= 0.30
        out = gates + out if fitness_short else out + gates
        out.append(r.with_(wrap="size"))
    if r.universe == "TOP3000" and res.sharpe >= 1.0:
        out.append(r.with_(universe="TOP1000"))
    return out
