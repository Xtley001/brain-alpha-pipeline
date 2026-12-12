import json
from collections import deque

import pytest

from factory.brain import API, Brain, Settings, SimResult, checks_verdict
from factory.config import Config
from factory.miner import Miner
from factory.recipes import Recipe, first_order, is_candidate, neighbors, score
from factory.store import Store
from factory.submitter import diversified, submit


# --------------------------------------------------------------- fake HTTP
class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body
        self.text = "" if body is None else (body if isinstance(body, str) else json.dumps(body))

    def json(self):
        return json.loads(self.text)


class FakeSession:
    """Routes (method, url-suffix) to a queue of responses."""

    def __init__(self, routes):
        self.routes = {k: deque(v) for k, v in routes.items()}
        self.calls = []

    def _next(self, method, url):
        self.calls.append((method, url))
        for (m, suffix), q in self.routes.items():
            if m == method and url.endswith(suffix) and q:
                return q.popleft() if len(q) > 1 else q[0]
        raise AssertionError(f"unrouted {method} {url}")

    def post(self, url, **kw):
        return self._next("POST", url)

    def request(self, method, url, **kw):
        return self._next(method, url)


def brain_with(routes):
    routes.setdefault(("POST", "/authentication"), [Resp(201, {})])
    b = Brain("u", "p", session=FakeSession(routes), sleep=lambda s: None)
    b.login(force=True)
    return b


ALPHA = {"id": "A1", "status": "UNSUBMITTED",
         "is": {"sharpe": 1.6, "fitness": 1.2, "turnover": 0.1, "returns": 0.08, "margin": 0.001,
                "checks": [{"name": "LOW_SHARPE", "result": "PASS"}]}}


def test_simulate_polls_retry_after_then_fetches_alpha():
    b = brain_with({
        ("POST", "/simulations"): [Resp(201, "", {"Location": f"{API}/simulations/S1"})],
        ("GET", "/simulations/S1"): [Resp(200, "", {"Retry-After": "2"}),
                                     Resp(200, {"status": "COMPLETE", "alpha": "A1"})],
        ("GET", "/alphas/A1"): [Resp(200, ALPHA)],
    })
    res = b.simulate("rank(close)", Settings())
    assert res.ok and res.alpha_id == "A1" and res.sharpe == 1.6 and not res.failed_checks


def test_simulate_reports_errors_and_concurrency_limit():
    b = brain_with({
        ("POST", "/simulations"): [Resp(429, "CONCURRENT_SIMULATION_LIMIT_EXCEEDED"),
                                   Resp(201, "", {"Location": f"{API}/simulations/S2"})],
        ("GET", "/simulations/S2"): [Resp(200, {"status": "ERROR", "message": "Attempted to use unknown variable"})],
    })
    res = b.simulate("rank(nope)", Settings())
    assert not res.ok and "unknown variable" in res.error


def test_relogin_on_401():
    b = brain_with({
        ("GET", "/alphas/A1"): [Resp(401, "expired"), Resp(200, ALPHA)],
    })
    b._authed_at -= 120  # session is 2 min old: past the 60s re-login guard
    assert b.get_alpha("A1")["id"] == "A1"
    assert sum(1 for m, u in b.s.calls if u.endswith("/authentication")) == 2


def test_check_waits_for_pending():
    b = brain_with({("GET", "/alphas/A1/check"): [
        Resp(200, {"is": {"checks": [{"name": "SELF_CORRELATION", "result": "PENDING"}]}}),
        Resp(200, {"is": {"checks": [{"name": "SELF_CORRELATION", "result": "PASS"}]}}),
    ]})
    passed, failures, pending = checks_verdict(b.check("A1"))
    assert passed and not failures and not pending


def test_checks_verdict():
    assert checks_verdict([])[0] is False
    assert checks_verdict([{"name": "X", "result": "WARNING"}])[0] is True
    assert checks_verdict([{"name": "SELF_CORRELATION", "result": "FAIL"}])[1] == ["SELF_CORRELATION"]


# ----------------------------------------------------------------- recipes
def test_first_order_shapes():
    fund = first_order("assets", "fundamental6", "MATRIX", "Fundamental")
    assert {r.template for r in fund} == {"xs_level", "ts_level", "surprise", "per_cap"}
    assert all("ts_backfill(assets, 120)" in r.expression for r in fund)
    opt = first_order("iv30", "option8", "MATRIX", "Option")
    assert "reversal" in {r.template for r in opt}
    assert all("ts_backfill" not in r.expression for r in opt)
    vec = first_order("news_x", "news12", "VECTOR", "News")
    assert all("vec_avg(news_x)" in r.expression for r in vec)


def test_negative_signal_is_flipped():
    r = first_order("f", "d", "MATRIX", "Model")[0]
    flipped = neighbors(r, SimResult(alpha_id="x", sharpe=-1.5, fitness=-1.1, turnover=0.1))
    assert len(flipped) == 1 and flipped[0].sign == -1
    assert flipped[0].expression.startswith("-(")


def test_neighbors_use_decay_for_high_turnover():
    r = first_order("f", "d", "MATRIX", "Model")[0]
    ns = neighbors(r, SimResult(alpha_id="x", sharpe=1.1, fitness=0.6, turnover=0.5))
    assert ns[0].decay == 10 and any(n.wrap == "size" for n in ns)
    assert any(n.universe == "TOP1000" for n in ns)


def test_score_and_candidate():
    good = SimResult(alpha_id="a", sharpe=1.5, fitness=1.1, turnover=0.1)
    assert score(good) >= 1 and is_candidate(good)
    assert not is_candidate(SimResult(alpha_id="a", sharpe=1.5, fitness=1.1, turnover=0.1,
                                      checks=[{"name": "CONCENTRATED_WEIGHT", "result": "FAIL"}]))
    assert score(SimResult(error="boom")) == 0


# ------------------------------------------------------- miner end-to-end
class FakeBrain:
    """Signal strength depends on the field; settings change it like real life (roughly)."""

    def __init__(self, correlated=()):
        self.n = 0
        self.correlated = set(correlated)
        self.exprs = {}

    def simulate(self, expr, settings):
        self.n += 1
        aid = f"A{self.n}"
        self.exprs[aid] = expr
        neg = expr.startswith("-(") or expr.startswith("group_neutralize(-(")
        if "strong" in expr:
            s, f = (-1.5, -1.2)          # strong but inverted
        elif "weak" in expr:
            s, f = (1.1, 0.7)            # needs decay to pass
            if settings.decay >= 10:
                s, f = (1.35, 1.05)
        elif "broken" in expr:
            return SimResult(error="unknown variable")
        else:
            s, f = (0.2, 0.1)
        if neg:
            s, f = -s, -f
        return SimResult(alpha_id=aid, sharpe=s, fitness=f, turnover=0.4 if "weak" in expr else 0.1)

    def check(self, aid):
        corr = any(c in self.exprs[aid] for c in self.correlated)
        return [{"name": "SELF_CORRELATION", "result": "FAIL" if corr else "PASS"}]

    def set_properties(self, *a, **k):
        pass


def seeded_store():
    st = Store(":memory:")
    st.upsert_dataset({"id": "ds1", "category": "Model", "value_score": 5})
    st.upsert_dataset({"id": "ds2", "category": "Model", "value_score": 1})
    for fid, ds in [("strong_f", "ds1"), ("weak_f", "ds2"), ("noise_f", "ds1"), ("broken_f", "ds2")]:
        st.upsert_field({"id": fid, "dataset": ds, "category": "Model", "type": "MATRIX",
                         "coverage": 0.9, "alpha_count": 1, "priority": 1.0})
    st.commit()
    return st


def test_miner_finds_flipped_and_refined_alphas():
    st, fb = seeded_store(), FakeBrain()
    cfg = Config(concurrency=2, field_budget=14)
    stats = Miner(cfg, fb, st).run(minutes=1)
    ready = {a["field"] for a in st.alphas("ready")}
    assert ready == {"strong_f", "weak_f"}
    assert st.field("strong_f")["state"] == "won"
    # once a field wins we stop spending on it
    assert st.field("noise_f")["sims"] <= cfg.field_budget
    assert stats["ready"] == 2 and stats["errors"] >= 1
    # rerun is idempotent: nothing new to simulate for won fields
    before = fb.n
    Miner(cfg, fb, st).run(minutes=1)
    assert all("strong_f" not in fb.exprs[f"A{i}"] for i in range(before + 1, fb.n + 1))


def test_correlated_lineage_is_abandoned():
    st, fb = seeded_store(), FakeBrain(correlated=["strong_f"])
    Miner(Config(concurrency=1, field_budget=14), fb, st).run(minutes=1)
    assert "strong_f" not in {a["field"] for a in st.alphas("ready")}
    assert any(a["field"] == "strong_f" for a in st.alphas("rejected"))


def test_broken_dataset_gets_disabled():
    st = Store(":memory:")
    st.upsert_dataset({"id": "nope", "category": "Model"})
    for i in range(10):
        st.upsert_field({"id": f"broken_{i}", "dataset": "nope", "category": "Model", "type": "MATRIX",
                         "coverage": 1, "alpha_count": 0, "priority": 1})
    st.commit()
    fb = FakeBrain()
    Miner(Config(concurrency=1), fb, st).run(minutes=1)
    assert st.q("SELECT disabled FROM datasets WHERE id='nope'")[0]["disabled"] == 1
    assert fb.n < 40  # stopped well before sweeping every field


# --------------------------------------------------------------- submitter
def test_diversified_round_robin():
    rows = [{"dataset": d, "i": i} for i, d in enumerate("aaab")]
    assert [r["dataset"] for r in diversified(rows)] == ["a", "b", "a", "a"]


def test_submit_dry_run_respects_quota(monkeypatch):
    st = Store(":memory:")
    for i in range(4):
        st.add_alpha(f"R{i}", "ready", dataset="d", expr="x", sharpe=1.5, fitness=1.1)

    class B:
        submitted = []
        def check(self, aid): return [{"name": "SELF_CORRELATION", "result": "PASS"}]
        def submit(self, aid): self.submitted.append(aid); return True, "ACTIVE"
        def my_alphas(self, *a, **k): return iter([])
        def get_alpha(self, aid): return {"id": aid, "is": {"sharpe": 1.5, "fitness": 1.1, "turnover": 0.1,
                                                           "longCount": 900, "shortCount": 880}}

    b = B()
    assert submit(b, st, Config(submits_per_day=2), dry_run=True) == 2 and not b.submitted
    assert submit(b, st, Config(submits_per_day=2), dry_run=False) == 2
    assert len(st.alphas("submitted")) == 2


def test_late_sibling_of_won_field_is_not_checked():
    st = seeded_store()
    m = Miner(Config(), FakeBrain(), st)
    st.set_field("strong_f", state="won")
    r = first_order("strong_f", "ds1", "MATRIX", "Model")[1]
    late = SimResult(alpha_id="late", sharpe=1.6, fitness=1.2, turnover=0.1)
    assert m.on_sim(r, "k-late", late) is False


def test_lopsided_book_is_not_a_candidate():
    # 78366r1O in the first live run: 793 long vs 122 short
    lopsided = SimResult(alpha_id="a", sharpe=1.34, fitness=1.81, turnover=0.03, long_count=793, short_count=122)
    balanced = SimResult(alpha_id="b", sharpe=1.64, fitness=1.35, turnover=0.03, long_count=1568, short_count=1502)
    assert not is_candidate(lopsided) and is_candidate(balanced)


def test_submit_skips_lopsided_ready_alpha():
    st = Store(":memory:")
    st.add_alpha("BAD", "ready", dataset="pv13", expr="x", sharpe=1.34, fitness=1.81)

    class B:
        submitted = []
        def get_alpha(self, aid): return {"id": aid, "is": {"sharpe": 1.34, "fitness": 1.81, "turnover": 0.03,
                                                           "longCount": 793, "shortCount": 122}}
        def check(self, aid): return [{"name": "SELF_CORRELATION", "result": "PASS"}]
        def submit(self, aid): self.submitted.append(aid); return True, "ACTIVE"
        def my_alphas(self, *a, **k): return iter([])

    b = B()
    assert submit(b, st, Config(submits_per_day=3), dry_run=False) == 0 and not b.submitted
    assert st.alphas("rejected")[0]["detail"].startswith("QUALITY")


def test_junk_fields_detected():
    from factory.catalog import is_junk_field
    assert is_junk_field("pv13_reveremap", "Mapping data")
    assert is_junk_field("gvkey_id", "")
    assert not is_junk_field("rel_num_all", "number of the companies whose product overlapped with the instrument")


# ----------------------------------------------------------------- ranking
def _series(vals):
    return {f"2020-01-{i:03d}": v for i, v in enumerate(vals)}


def test_greedy_keeps_better_of_correlated_pair_and_respects_submitted():
    import random
    from factory.ranking import Corr, greedy
    rnd = random.Random(1)
    base = [rnd.gauss(0, 1) for _ in range(300)]
    other = [rnd.gauss(0, 1) for _ in range(300)]
    third = [rnd.gauss(0, 1) for _ in range(300)]
    corr = Corr({
        "best": _series(base),
        "twin": _series([x + rnd.gauss(0, 0.2) for x in base]),   # near-copy of best
        "indep": _series(other),
        "subm": _series(third),
        "like_subm": _series([x + rnd.gauss(0, 0.2) for x in third]),
    })
    assert corr("best", "twin") > 0.9 and abs(corr("best", "indep")) < 0.2
    kept, worst = greedy(["best", "twin", "like_subm", "indep"], ["subm"], corr)
    assert kept == ["best", "indep"]           # twin loses to the higher-ranked best
    assert worst["twin"][1] == "best" and worst["like_subm"][1] == "subm"


def test_interleave_avoids_same_category_back_to_back():
    from factory.ranking import interleave
    rows = [{"category": c} for c in "ooop"]
    assert [r["category"] for r in interleave(rows)] == ["o", "p", "o", "o"]


def test_submit_takes_queue_order_first():
    st = Store(":memory:")
    st.add_alpha("MINER", "ready", dataset="d", expr="x", sharpe=3.0, fitness=3.0)
    for pos, aid in enumerate(["Q1", "Q2"], 1):
        st.x("INSERT INTO queue(alpha_id,pos,status,sharpe,fitness,expr) VALUES(?,?,?,?,?,?)",
             (aid, pos, "queued", 1.5, 1.2, "x"))

    class B:
        submitted = []
        def check(self, aid): return [{"name": "SELF_CORRELATION", "result": "PASS"}]
        def submit(self, aid): self.submitted.append(aid); return True, "ACTIVE"
        def my_alphas(self, *a, **k): return iter([])
        def get_alpha(self, aid): return {"id": aid, "status": "UNSUBMITTED",
                                          "is": {"sharpe": 1.5, "fitness": 1.2, "turnover": 0.1,
                                                 "longCount": 900, "shortCount": 880}}

    b = B()
    assert submit(b, st, Config(submits_per_day=1), dry_run=False) == 1
    assert b.submitted == ["Q1"]
    assert st.q("SELECT status FROM queue WHERE alpha_id='Q1'")[0]["status"] == "submitted"


def test_dry_dataset_is_skipped():
    st = Store(":memory:")
    for ds, sims in [("dry", 200), ("fresh", 0)]:
        st.upsert_dataset({"id": ds, "category": "Model", "value_score": 1})
        st.x("UPDATE datasets SET sims=? WHERE id=?", (sims, ds))
        st.upsert_field({"id": f"{ds}_f", "dataset": ds, "category": "Model", "type": "MATRIX",
                         "coverage": 1, "alpha_count": 0, "priority": 1})
    st.commit()
    assert [r["id"] for r in st.next_fields(10)] == ["fresh_f"]


def test_gates_come_first_when_fitness_is_short():
    r = first_order("f", "ds", "MATRIX", "Model")[0]
    res = SimResult(alpha_id="a", sharpe=1.3, fitness=0.8, turnover=0.1)
    assert [n.wrap for n in neighbors(r, res)[:2]] == ["extreme", "liquid"]


def test_clean_drops_superseded_rows_and_keeps_queue():
    from factory.ranking import clean
    st = Store(":memory:")
    st.add_alpha("REJ", "rejected", expr="x")
    st.add_alpha("DUP", "ready", expr="x")
    st.add_alpha("KEEP", "ready", expr="x")
    st.x("INSERT INTO queue(alpha_id,pos,status) VALUES('DUP',NULL,'dup')")
    st.x("INSERT INTO queue(alpha_id,pos,status) VALUES('KEEP',1,'queued')")
    clean(st)
    assert [r["alpha_id"] for r in st.q("SELECT alpha_id FROM alphas")] == ["KEEP"]
    assert len(st.queued()) == 1


# ------------------------------------------------------------- telegram
def test_digest_escapes_expressions_and_links_alphas():
    from factory.notify import run_digest
    a = dict(alpha_id="Ab12", dataset="option8", sharpe=1.5, fitness=1.2, turnover=0.1,
             expr="trade_when(volume > adv20, rank(x) < 0.5, -1)")
    msg = run_digest(stats={"sims": 500, "errors": 1}, seconds=19500, new_ready=[a],
                     queued=[{"category": "option"}] * 6, per_day=1, picks=[a], live=False,
                     submitted_today=0, comp={"name": "Nigeria", "rank": 700, "score": 0.3, "days": 1},
                     prev_rank=732)
    assert "volume &gt; adv20" in msg and "rank(x) &lt; 0.5" in msg
    assert 'href="https://platform.worldquantbrain.com/alpha/Ab12"' in msg
    assert "5h25m" in msg and "(▲32)" in msg and "Would submit today" in msg
    assert "<b>6</b> uncorrelated / 75" in msg


def test_long_expression_is_truncated():
    from factory.notify import EXPR_MAX, expr_block
    assert len(expr_block("x" * 2000)) < EXPR_MAX + 20


def test_send_falls_back_to_plain_text(monkeypatch):
    import factory.notify as n
    sent = []

    class R:
        def __init__(self, code): self.status_code, self.text = code, ""

    def post(url, json, timeout):
        sent.append(json)
        return R(400 if "parse_mode" in json else 200)
    monkeypatch.setattr(n.requests, "post", post)
    n.Notifier("t", "c").send("<b>hi</b> a &gt; b")
    assert len(sent) == 2 and sent[1]["text"] == "hi a > b"
