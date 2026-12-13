"""Tests for ucm.eval: the pure metric functions on hand-made inputs with
known answers, and the ``ucm.eval.run`` suites end to end on a synthetic
data directory with a stand-in model (no checkpoint, no network, no
prepared data directory).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import torch
from torch import nn

from ucm import reason
from ucm.data import evalsets, wikidata
from ucm.data.wikidata import Entity, Fact
from ucm.eval import metrics, run
from ucm.sim.physics2d import PhysicsParams, World, generate_dataset

NAN = float("nan")


def isnan(x) -> bool:
    return isinstance(x, float) and math.isnan(x)


# =========================================================================== metrics


def test_bits_per_byte():
    assert metrics.bits_per_byte(100 * 8 * math.log(2), 100) == pytest.approx(8.0)
    assert metrics.bits_per_byte(math.log(2), 1) == pytest.approx(1.0)
    assert isnan(metrics.bits_per_byte(1.0, 0))


def test_normalize_and_is_correct():
    assert metrics.normalize_answer("  The  Hague. ") == "the hague"
    assert metrics.normalize_answer("Café") == metrics.normalize_answer("Café")
    assert metrics.is_correct("paris.", ["Paris", "Lyon"]) and not metrics.is_correct("Rome", ["Paris"])
    assert metrics.is_correct("unknown", ["unknown"])


RECORDS = [
    {"id": "a", "kind": "1hop", "subject": "Q1", "answers": ["Paris"]},
    {"id": "b", "kind": "1hop", "subject": "Q2", "answers": ["Rome", "Milan"]},
    {"id": "c", "kind": "unknown", "subject": "Q3", "answers": ["unknown"]},
    {"id": "d", "kind": "unknown", "subject": None, "answers": ["unknown"]},
    {"id": "e", "kind": "2hop", "subject": "Q4", "answers": ["X"]},
]
PREDS = [
    {"text": "paris.", "abstained": False, "confidence": 0.7},   # correct
    {"text": "unknown", "abstained": True, "confidence": 0.0},   # wrong (gold known)
    {"text": "unknown", "abstained": True, "confidence": 0.0},   # correct abstention
    {"text": "Foo", "abstained": False, "confidence": 0.3},      # wrong (should abstain)
    {"text": "Y", "abstained": False, "confidence": 0.5},        # wrong
]


def test_qa_scores_known_values():
    s = metrics.qa_scores(RECORDS, PREDS, marked={"Q1": "heldout", "Q4": "adaptation"},
                          answerable=[True, True, False, False, False])
    assert s["n"] == 5 and s["n_correct"] == 2
    assert s["accuracy"] == pytest.approx(0.4) and s["coverage"] == pytest.approx(0.6)
    assert s["selective_accuracy"] == pytest.approx(1 / 3)
    assert s["abstain_precision"] == pytest.approx(0.5) and s["abstain_recall"] == pytest.approx(0.5)
    assert s["abstain_f1"] == pytest.approx(0.5)
    bk = s["by_kind"]
    assert set(bk) == {"1hop", "2hop", "unknown"}
    assert bk["1hop"]["accuracy"] == pytest.approx(0.5) and bk["unknown"]["accuracy"] == pytest.approx(0.5)
    # no abstention and no gold-unknown in 2hop: NaN denominators
    assert bk["2hop"]["accuracy"] == 0.0 and isnan(bk["2hop"]["abstain_precision"])
    assert isnan(bk["2hop"]["abstain_recall"]) and isnan(bk["2hop"]["abstain_f1"])
    bm = s["by_marked"]
    assert set(bm) == {"marked_heldout", "marked_adaptation", "unmarked"}
    assert bm["marked_heldout"]["n"] == 1 and bm["marked_heldout"]["accuracy"] == 1.0
    assert bm["marked_adaptation"]["n"] == 1 and bm["marked_adaptation"]["accuracy"] == 0.0
    assert bm["unmarked"]["n"] == 3 and bm["unmarked"]["accuracy"] == pytest.approx(1 / 3)
    assert s["n_answerable"] == 2 and s["answerable"]["accuracy"] == pytest.approx(0.5)
    # should abstain on c, d (unknown) and e (not answerable); abstained on b, c
    assert s["effective_abstain_precision"] == pytest.approx(0.5)
    assert s["effective_abstain_recall"] == pytest.approx(1 / 3)
    out = json.loads(json.dumps(metrics.jsonable(s), allow_nan=False))
    assert out["by_kind"]["2hop"]["abstain_precision"] is None
    assert "answerable" not in metrics.qa_scores(RECORDS, PREDS)


def test_qa_scores_empty_and_length_check():
    s = metrics.qa_scores([], [])
    assert s["n"] == 0 and isnan(s["accuracy"]) and isnan(s["coverage"]) and s["by_kind"] == {}
    assert all(s["by_marked"][g]["n"] == 0 for g in metrics.MARKED_GROUPS)
    with pytest.raises(ValueError):
        metrics.qa_scores(RECORDS, PREDS[:2])


def test_jsonable():
    x = {"a": NAN, "b": np.float32(1.5), "c": (np.int64(2), float("inf")), 3: np.array([1, 2]),
         "d": torch.tensor(0.25), "e": np.bool_(True)}
    assert metrics.jsonable(x) == {"a": None, "b": 1.5, "c": [2, None], "3": [1, 2], "d": 0.25, "e": True}


def _free_flight_episode(gravity=0.0, friction=0.0, n=2, steps=30, walls_far=True, actions=None, seed=0):
    """Trajectory of a World; returns (obs [1, steps+1, N=3, 4], mask [1, 3], params dict)."""
    size = 1000.0 if walls_far else 4.0
    p = PhysicsParams(radius=np.full(n, 0.3), mass=np.linspace(1.0, 2.0, n), width=size, height=size,
                      gravity=gravity, restitution=0.8, friction=friction, dt=0.02, substeps=8)
    w = World(p, seed=seed)
    pos = np.array([[size / 2 - 10 * i if walls_far else 1.0 + i, size / 2 if walls_far else 2.0] for i in range(n)])
    vel = np.array([[1.5, -0.7], [-0.4, 2.0], [3.0, 3.0]])[:n] * (1 if walls_far else 4)
    w.set_state(pos, vel)
    obs = np.zeros((1, steps + 1, 3, 4))
    obs[0, 0, :n] = w.obs()
    for t in range(steps):
        a = None
        if actions is not None and actions[0, t, 0] >= 0:
            a = tuple(actions[0, t])
        obs[0, t + 1, :n] = w.step(a)
    mask = np.zeros((1, 3), dtype=bool)
    mask[0, :n] = True
    params = {"radius": np.pad(p.radius, (0, 3 - n))[None], "mass": np.pad(p.mass, (0, 3 - n))[None],
              "width": np.array([p.width]), "height": np.array([p.height]), "gravity": np.array([p.gravity]),
              "restitution": np.array([p.restitution]), "friction": np.array([p.friction]),
              "dt": np.array([p.dt]), "substeps": np.array([p.substeps])}
    return obs, mask, params


def test_constant_velocity_exact_on_free_flight():
    obs, mask, params = _free_flight_episode(gravity=0.0, friction=0.0, n=2, steps=30)
    obs[0, :, 2] = 123.0  # padded ball holds junk: must stay 0 in the rollout and be ignored
    cv = metrics.constant_velocity_rollout(obs[:, 0], params["dt"], 30, mask)
    assert cv.shape == (1, 31, 3, 4) and np.all(cv[:, :, 2] == 0)
    err = metrics.rollout_error(cv, obs, mask, horizons=(1, 5, 20, 40))
    assert set(err["pos_rmse_m"]) == {"1", "5", "20"}  # 40 > H is left out
    assert all(v < 1e-9 for v in err["pos_rmse_m"].values())
    assert all(v < 1e-9 for v in err["vel_rmse_mps"].values())
    assert np.allclose(metrics.constant_velocity_rollout(obs[:, 0], 0.02, 30, mask), cv)


def test_ballistic_matches_simulator_for_one_ball():
    steps = 60
    actions = np.zeros((1, steps, 3))
    actions[..., 0] = -1
    actions[0, 10] = (0, 2.0, 5.0)
    obs, mask, params = _free_flight_episode(gravity=9.81, friction=0.3, n=1, steps=steps, walls_far=False,
                                             actions=actions)
    bal = metrics.ballistic_rollout(obs[:, 0], params, steps, mask, actions=actions)
    assert np.allclose(bal, obs, atol=1e-12, rtol=0)
    cv = metrics.constant_velocity_rollout(obs[:, 0], params["dt"], steps, mask)
    cmp = metrics.compare_rollouts(obs, mask, {"ballistic": bal, "constant_velocity": cv}, (1, 5, 20))
    assert cmp["ballistic"]["pos_rmse_m"]["20"] < 1e-9 < cmp["constant_velocity"]["pos_rmse_m"]["20"]
    assert cmp["ballistic_over_cv"]["20"] < 1e-6


def test_rollout_error_and_ratio_known_values():
    rng = np.random.default_rng(0)
    true = rng.normal(size=(2, 11, 3, 4))
    mask = np.array([[True, True, False], [True, False, False]])
    model = true.copy()
    model[..., 0] += 0.3
    model[..., 1] += 0.4
    model[..., 3] -= 2.0
    model[:, :, 2] += 50.0  # padded ball: ignored
    cv = true.copy()
    cv[..., 0] += 1.0
    err = metrics.rollout_error(model, true, mask, (0, 1, 10))
    assert err["pos_rmse_m"] == pytest.approx({"0": 0.5, "1": 0.5, "10": 0.5})
    assert err["vel_rmse_mps"] == pytest.approx({"0": 2.0, "1": 2.0, "10": 2.0})
    assert err["n_balls"] == 3
    cmp = metrics.compare_rollouts(true, mask, {"model": model, "constant_velocity": cv}, (1, 10))
    assert cmp["model_over_cv"] == pytest.approx({"1": 0.5, "10": 0.5})
    same = metrics.compare_rollouts(true, mask, {"model": true, "constant_velocity": true}, (1,))
    assert isnan(same["model_over_cv"]["1"])  # CV error 0: empty denominator
    none = metrics.rollout_error(true, true, np.zeros((2, 3), dtype=bool), (1,))
    assert isnan(none["pos_rmse_m"]["1"])
    with pytest.raises(ValueError):
        metrics.rollout_error(true[:, :5], true, mask)


def test_edit_immediacy_known_values():
    res = [
        {"old_answer": "Paris", "new_answer": "Rome", "pre": {"text": "Paris", "answers": ["Paris"]},
         "post": {"text": "Rome", "answers": ["Rome"], "abstained": False}},
        {"old_answer": "Paris", "new_answer": "Rome", "pre": {"text": "Paris", "answers": ["Paris", "Lyon"]},
         "post": {"text": "Paris", "answers": ["Paris", "Rome"], "abstained": False}},
        {"old_answer": "Oslo", "new_answer": "Bern", "pre": {"text": "unknown", "abstained": True, "answers": []},
         "post": {"text": "unknown", "abstained": True, "answers": []}},
    ]
    s = metrics.edit_immediacy(res)
    assert s["n"] == 3
    assert s["pre_old_rate"] == pytest.approx(2 / 3) and s["post_new_rate"] == pytest.approx(2 / 3)
    assert s["post_old_gone_rate"] == pytest.approx(2 / 3) and s["edit_success_rate"] == pytest.approx(1 / 3)
    assert s["post_top_new_rate"] == pytest.approx(1 / 3)
    assert isnan(metrics.edit_immediacy([])["edit_success_rate"])


def test_adaptation_forgetting_compute_stats():
    a = metrics.adaptation({"accuracy": 0.1, "coverage": 0.1},
                           {"accuracy": 0.9, "coverage": 0.95, "bpb_fresh": 3.0, "bpb_session": 2.5,
                            "bpb_session_no_fast": 2.75})
    assert a["accuracy_gain"] == pytest.approx(0.8) and a["bpb_gain"] == pytest.approx(0.5)
    assert a["bpb_gain_fast_weights"] == pytest.approx(0.25)
    assert "bpb_gain" not in metrics.adaptation({"accuracy": 0.0}, {"accuracy": 1.0})
    f = metrics.forgetting({"qa": {"accuracy": 0.9}, "bpb": 2.0}, {"qa": {"accuracy": 0.85}, "bpb": 2.1})
    assert f["qa_accuracy_drop"] == pytest.approx(0.05) and f["bpb_increase"] == pytest.approx(0.1)
    f = metrics.forgetting({"qa": {"accuracy": 0.9}}, {"qa": {"accuracy": 0.9}})
    assert f["qa_accuracy_drop"] == 0.0 and isnan(f["bpb_before"]) and isnan(f["bpb_increase"])
    c = metrics.compute_stats(1000, {"core": 600, "heads": 400}, 0.25, 4000.0, 4, 2.0, 1000, 3 * 2**20, 7)
    assert c["macs_per_byte"] == 1000.0 and c["flops_per_byte"] == 2000.0
    assert c["throughput_bytes_per_s"] == 500.0 and c["peak_mem_mb"] == 3.0 and c["memory_entries"] == 7
    assert isnan(metrics.compute_stats(1, {}, 1.0, 1.0, 4, 0.0, 10)["throughput_bytes_per_s"])
    cfg = {"d_model": 64, "hv_dim": 128, "patch_bytes": 4, "byte_embed_dim": 16, "n_levels": 2,
           "n_columns": 4, "column_width": 16, "top_k_columns": 2, "td_hidden": 64}
    m0, m1 = metrics.analytic_macs_per_patch(cfg, 0), metrics.analytic_macs_per_patch(cfg, 10)
    assert m1["total"] - m0["total"] == 10 * 128 and m0["total"] == sum(v for k, v in m0.items() if k != "total")


# =========================================================================== run (synthetic data + stand-in model)


def synthetic_world(n_people: int = 90):
    """Countries, cities, people; every entity fully fetched (as in test_data)."""
    countries = [(f"Q{1000 + i}", f"Countria{i}") for i in range(8)]
    labels = {"Q900": "Eurasia", "Q901": "Southland", "Q5": "human", "Q515": "city", "Q6256": "country"}
    facts, cities = [], []
    for i, (cq, cl) in enumerate(countries):
        labels[cq] = cl
        cap = f"Q{2000 + i * 10}"
        for j in range(2):
            q = f"Q{2000 + i * 10 + j}"
            labels[q] = f"Capitol{i}" if j == 0 else f"Town{i}x{j}"
            cities.append((q, cq))
            facts += [Fact(q, labels[q], "P31", "Q515", "city"), Fact(q, labels[q], "P17", cq, cl)]
        facts += [Fact(cq, cl, "P31", "Q6256", "country"), Fact(cq, cl, "P36", cap, labels[cap]),
                  Fact(cq, cl, "P30", "Q900" if i % 2 else "Q901", labels["Q900" if i % 2 else "Q901"]),
                  Fact(cq, cl, "P38", f"Q{3000 + i}", f"coin{i}")]
        labels[f"Q{3000 + i}"] = f"coin{i}"
    for k in range(n_people):
        pq, pl = f"Q{10000 + k}", f"Person Number{k}"
        labels[pq] = pl
        city, country = cities[k % len(cities)]
        cit = country if k % 3 == 0 else countries[(k + 3) % len(countries)][0]
        facts += [Fact(pq, pl, "P31", "Q5", "human"), Fact(pq, pl, "P19", city, labels[city]),
                  Fact(pq, pl, "P27", cit, labels[cit])]
        if k % 2 == 0:
            facts.append(Fact(pq, pl, "P106", "Q82955", "politician"))
    labels["Q82955"] = "politician"
    subjects = {f.subject_qid for f in facts}
    ents = {q: Entity(q, labels[q], labels[q], True) for q in labels if q in subjects}
    return wikidata.sort_facts(facts), ents


def make_data_dir(root: Path) -> Path:
    """Prepared-data layout: wikidata/, eval/ (built by evalsets), wiki/ with a val shard."""
    facts, ents = synthetic_world()
    (root / "wikidata").mkdir(parents=True)
    wikidata.write_facts_tsv(root / "wikidata" / "facts.tsv", facts)
    wikidata.write_entities_tsv(root / "wikidata" / "entities.tsv", ents)
    evalsets.build_evalsets(facts, ents, root / "eval", log=lambda s: None)
    adapt_titles = sorted((root / "eval" / "adaptation_exclude_titles.txt").read_text().splitlines())
    assert adapt_titles, "synthetic world needs adaptation subjects"
    docs = [("Doc A", "val", "Alpha text. " * 40), (adapt_titles[0], "val", "Adaptation article text. " * 60),
            ("Doc B", "val", "Beta words here. " * 30), ("Doc C", "train", "Train only. " * 10)]
    (root / "wiki" / "shards").mkdir(parents=True)
    index, shards = [], {}
    for title, split, text in docs:
        name = f"{split}-00000.bin"
        buf = shards.setdefault(name, bytearray())
        body = f"{title}\n\n{text}".encode()
        index.append({"title": title, "split": split, "shard": name, "offset": len(buf), "length": len(body)})
        buf += body + b"\x1e"
    for name, buf in shards.items():
        (root / "wiki" / "shards" / name).write_bytes(bytes(buf))
    (root / "wiki" / "index.jsonl").write_text("".join(json.dumps(e) + "\n" for e in index))
    (root / "manifest.json").write_text("{}")
    return root


CFG = {"d_model": 8, "hv_dim": 256, "hv_kind": "bipolar", "hv_seed": 0, "patch_bytes": 4, "byte_embed_dim": 4,
       "n_levels": 2, "n_columns": 4, "column_width": 4, "top_k_columns": 2, "td_hidden": 8, "memory_top_k": 2,
       "value_gamma": 0.9}


class FakeSession:
    def __init__(self):
        self.seen = 0
        self.fast = True
        self.core = 0  # stand-in carried state (FakeModel.text_nll counts calls on it)

    def reset_fast_weights(self):
        self.fast = False


class FakeModel(nn.Module):
    """Stand-in for UnifiedModel with known outputs: uniform bytes (8 bits),
    constant-velocity physics, oracle binding codes, sessions whose fast
    weights save 2 bits/byte and whose state saves 1 bit/byte."""

    def __init__(self, cb=None, oracle=None):
        super().__init__()
        self.emb = nn.Embedding(256, 8)
        self.lin = nn.Linear(8, 8)
        self.cb, self.oracle = cb, oracle
        self.nll_calls = []

    def text_nll(self, byte_chunk, state=None, memory=None):
        B, Lb = byte_chunk.shape
        n = (Lb // CFG["patch_bytes"] - 1) * CFG["patch_bytes"]
        self.nll_calls.append(state)
        return (torch.full((B,), n * math.log(256.0)), torch.full((B,), n, dtype=torch.long),
                (0 if state is None else state) + 1)

    def parse_codes(self, texts, memory=None, max_bytes=256):
        out = {k: [] for k in ("s", "r1", "r2", "o")}
        for t in texts:
            p = self.oracle(t)
            s = p.subjects[0] if p and p.subjects else "Q0"
            rels = (list(p.relations) if p else []) + [reason.NO_RELATION] * 2
            out["s"].append(self.cb.entity.get(s))
            out["r1"].append(self.cb.relation.get(rels[0]))
            out["r2"].append(self.cb.relation.get(rels[1]))
            out["o"].append(torch.zeros(self.cb.dim))
        return {k: torch.stack(v) for k, v in out.items()}

    def rollout_physics(self, obs, actions, mask, params, horizon):
        o = obs[:, -1].double()
        j = torch.arange(horizon + 1, dtype=torch.float64)[None, :, None, None]
        dt = params["dt"].double()[:, None, None, None]
        out = o[:, None].repeat(1, horizon + 1, 1, 1)
        out[..., :2] = o[:, None, :, :2] + j * dt * o[:, None, :, 2:]
        return out.float()

    def forward(self, batch, state=None, memory=None):
        x = self.lin(self.emb(batch["text"]["bytes"]))
        return SimpleNamespace(loss=x.pow(2).mean(), losses={}, diagnostics={}, state={}, moments={})

    def new_session(self, batch_size=1, device=None, moment_gain=None, session_id=""):
        return FakeSession()

    def read_text(self, session, text, memory=None):
        n = (len(text) // CFG["patch_bytes"] - 1) * CFG["patch_bytes"]
        bits = 8.0 - (1.0 if session.seen else 0.0) - (2.0 if session.seen and session.fast else 0.0)
        session.seen += 1
        return {"nll_nats": n * bits * math.log(2), "n_bytes": n, "bpb": bits, "moments": 0}


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory):
    return make_data_dir(tmp_path_factory.mktemp("ucm_data"))


@pytest.fixture
def ctx(data_dir, tmp_path):
    model = FakeModel()
    c = run.build_context(model, CFG, data_dir, tmp_path / "out", device="cpu", seed=0, make_bank=False,
                          ckpt_meta={"step": 7})
    model.cb = c.codebooks
    oracle = run.make_reasoner(c)
    model.oracle = oracle.parse_template
    return c


def test_build_context(ctx, data_dir):
    n_train = len(reason.read_facts_jsonl(data_dir / "eval" / "facts_train.jsonl"))
    assert len(ctx.train_memory) == n_train and len(ctx.extra["train_triples"]) == n_train
    assert ctx.codebooks.dim == 256 and ctx.cfg["patch_bytes"] == 4 and ctx.bank is None


def test_eval_bpb_uniform_model_and_carried_state(ctx, data_dir):
    res = run.eval_bpb(ctx, "val", max_bytes=10_000, rows=2, chunk_patches=16)
    assert res["bpb"] == pytest.approx(8.0)
    index = [json.loads(x) for x in (data_dir / "wiki" / "index.jsonl").read_text().splitlines()]
    excluded = run._exclude_titles(data_dir)
    n = sum(e["length"] + 1 for e in index if e["split"] == "val" and e["title"] not in excluded)
    n_patch = n // (2 * 4)
    assert res["bytes"] == 2 * (n_patch - 1) * 4  # adaptation article skipped, one-patch overlap
    calls = ctx.model.nll_calls
    assert calls[0] is None and calls[1:] == list(range(1, len(calls)))  # state carried chunk to chunk


def test_unigram_bpb_baseline():
    uniform = np.arange(256, dtype=np.uint8).repeat(4)
    assert metrics.unigram_bpb(uniform, uniform) == pytest.approx(8.0)
    assert metrics.unigram_bpb(np.zeros(1000, np.uint8), np.zeros(10, np.uint8), alpha=0.0) == pytest.approx(0.0)
    assert isnan(metrics.unigram_bpb(uniform, np.zeros(0, np.uint8)))


def test_eval_bpb_reports_unigram_baseline_on_scored_bytes(ctx):
    res = run.eval_bpb(ctx, "val", max_bytes=10_000, rows=2, chunk_patches=16, unigram_train_bytes=50_000)
    assert 0.0 < res["unigram_bpb"] < 8.0 and 0 < res["unigram_train_bytes"] <= 50_000
    assert "unigram_bpb" not in run.eval_bpb(ctx, "val", max_bytes=10_000, rows=2, chunk_patches=16)


def test_eval_qa_template_and_learned(ctx):
    res = run.eval_qa(ctx, parses=("template", "learned"), conditions=("train", "open_book"), max_items=40)
    for parse in ("template", "learned"):
        tr, ob = res["train"][parse], res["open_book"][parse]
        assert tr["1hop"]["n"] > 0 and tr["1hop"]["coverage"] == 0.0  # heldout facts never in the train memory
        assert tr["1hop"]["n_answerable"] == 0
        assert ob["1hop"]["accuracy"] == 1.0 and ob["1hop"]["n_answerable"] == ob["1hop"]["n"]
        for cond in (tr, ob):
            assert cond["unknown"]["accuracy"] == 1.0 and cond["unknown"]["abstain_recall"] == 1.0
            assert cond["2hop"]["answerable"]["accuracy"] == 1.0
            assert cond["2hop"]["effective_abstain_recall"] in (1.0, None) or isnan(cond["2hop"]["effective_abstain_recall"])
            assert cond["all"]["n"] == cond["1hop"]["n"] + cond["2hop"]["n"] + cond["unknown"]["n"]
        assert set(tr["1hop"]["by_marked"]) == set(metrics.MARKED_GROUPS)
        assert tr["1hop"]["by_marked"]["marked_heldout"]["n"] > 0
    lines = (ctx.out_dir / "qa_predictions.jsonl").read_text().splitlines()
    assert len(lines) == 2 * 2 * res["train"]["template"]["all"]["n"]
    row = json.loads(lines[0])
    assert set(row) == {"id", "condition", "parse", "question", "gold", "text", "answers", "confidence",
                        "abstained", "correct", "answerable", "subject_ok", "trace"}
    cal = res["train"]["learned"]["calibration"]       # learned thresholds calibrated on train questions
    assert cal["n"] > 0 and cal["entity"]["accept_rate"] == 1.0 and cal["entity"]["false_accept_rate"] == 0.0
    assert res["train"]["learned"]["thresholds"]["tau_parse"] == pytest.approx(cal["tau_parse"])
    # seeded sample, file order kept, deterministic
    a = run.eval_qa(ctx, parses=("template",), conditions=("train",), max_items=5)
    b = run.eval_qa(ctx, parses=("template",), conditions=("train",), max_items=5)
    assert a == b and a["train"]["template"]["1hop"]["n"] == 5


def test_eval_qa_learned_skipped_without_parse_codes(ctx):
    ctx.model = SimpleNamespace()  # a model without parse_codes
    res = run.eval_qa(ctx, parses=("template", "learned"), conditions=("train",), max_items=3)
    assert "skipped" in res["train"]["learned"] and res["train"]["template"]["1hop"]["n"] == 3


def test_eval_edit_success_and_revert(ctx):
    before = {i: ctx.train_memory.get(i) for i in ctx.train_memory.ids()}
    res = run.eval_edit(ctx, max_items=12)
    assert res["n"] == 12 and res["skipped_no_entry"] == 0 and res["reverted"] == 12
    assert res["edit_success_rate"] == 1.0 and res["post_new_rate"] == 1.0 and res["pre_old_rate"] == 1.0
    for i, e in before.items():  # memory restored (codes and metadata)
        now = ctx.train_memory.get(i)
        assert torch.equal(now.value, e.value) and torch.equal(now.key, e.key)
        assert (now.label, now.source, now.tier, now.licence, now.source_pointer) == \
               (e.label, e.source, e.tier, e.licence, e.source_pointer)


def test_eval_adaptation_and_forgetting(ctx):
    res = run.eval_adaptation(ctx, max_items=20, max_articles=4)
    a, f = res["adaptation"], res["forgetting"]
    assert a["accuracy_before"] == 0.0 and a["accuracy_after"] == 1.0 and a["accuracy_gain"] == 1.0
    assert a["bpb_fresh"] == pytest.approx(8.0) and a["bpb_session"] == pytest.approx(5.0)
    assert a["bpb_gain"] == pytest.approx(3.0) and a["bpb_gain_fast_weights"] == pytest.approx(2.0)
    assert res["session"]["articles"] == 1
    assert f["qa_accuracy_before"] == 1.0 and f["qa_accuracy_drop"] == 0.0
    assert f["bpb_before"] == pytest.approx(8.0) and f["bpb_increase"] == pytest.approx(0.0)
    assert res["memory_entries_after"] > res["memory_entries_before"] == len(ctx.train_memory)


def test_eval_physics_with_cv_model(ctx):
    arrays = generate_dataset(4, 2 + 20, seed=5, action_prob=0.1)
    res = run.eval_physics(ctx, n_episodes=4, warmup=2, horizons=(1, 5, 20), arrays=arrays)
    assert set(res["model"]["pos_rmse_m"]) == {"1", "5", "20"}
    assert res["model_over_cv"] == pytest.approx({"1": 1.0, "5": 1.0, "20": 1.0}, rel=1e-5)
    assert res["ballistic"]["pos_rmse_m"]["1"] >= 0 and res["episodes"] == 4
    assert "skipped" in res["teacher_forced"] or "pos_rmse_m" in res["teacher_forced"]
    with pytest.raises(ValueError):
        run.eval_physics(ctx, n_episodes=4, warmup=2, horizons=(1, 50), arrays=arrays)


def test_eval_stats(ctx):
    res = run.eval_stats(ctx, seq_patches=8, batch=2, repeats=2)
    assert res["params"] == 256 * 8 + 8 * 8 + 8 and res["params_by_module"] == {"emb": 2048, "lin": 72}
    assert res["active_column_fraction"] == 0.5
    assert res["macs_per_patch_measured"] == pytest.approx(2 * 9 * 4 * 64 / (2 * 8))
    assert res["macs_per_byte"] == pytest.approx(res["macs_per_patch"] / 4)
    assert res["throughput_bytes_per_s"] > 0 and res["s_per_step_train"] > 0


def test_main_writes_eval_json(ctx, monkeypatch, tmp_path):
    out = tmp_path / "evalout"
    monkeypatch.setattr(run, "load_context", lambda *a, **k: ctx)
    ctx.out_dir = out
    out.mkdir()
    code = run.main(["--ckpt", "x.pt", "--data", str(ctx.data_dir), "--out", str(out), "--suite", "qa,edit,bpb",
                     "--max-items", "4", "--max-bytes", "2000", "--parse", "template"])
    assert code == 0
    ev = json.loads((out / "eval.json").read_text())
    assert ev == json.loads((out / "metrics.json").read_text())
    assert set(ev) >= {"ckpt", "step", "model_config", "data", "seed", "device", "suites", "wall_s"}
    assert ev["step"] == 7 and set(ev["suites"]) == {"qa", "edit", "bpb"} and ev["suites"]["bpb"]["bpb"] == pytest.approx(8.0)
    assert ev["data"]["manifest_sha256"] is not None
    assert run.main(["--ckpt", "x", "--data", "d", "--out", str(out), "--suite", "nope"]) == 2


# =========================================================================== review fixes (S1.1)


class WrongSubjectFake(FakeModel):
    """FakeModel whose subject slot is a weak code (cosine ``strength``) of
    another entity: what a weak learned parse gives."""

    def __init__(self, cb, oracle, pick, strength=0.3):
        super().__init__(cb, oracle)
        self.pick, self.strength = pick, strength

    def parse_codes(self, texts, memory=None, max_bytes=256):
        out = super().parse_codes(texts, memory, max_bytes)
        g = torch.Generator().manual_seed(1)
        K = self.cb.dim
        for i, t in enumerate(texts):
            e = self.cb.entity.get(self.pick(t)).float()
            noise = torch.randn(K, generator=g)
            noise = noise - (noise @ e) / K * e
            a = self.strength
            out["s"][i] = a * e / K ** 0.5 + (1 - a * a) ** 0.5 * noise / noise.norm()
        return out


def _wrong_subject_picker(c):
    """Map a question to a different subject that has facts with the same relation."""
    oracle = run.make_reasoner(c)
    train = reason.read_facts_jsonl(c.data_dir / "eval" / "facts_train.jsonl")
    by_p = {}
    for f in train:
        by_p.setdefault(f["property"], []).append(f["subject"])

    def pick(q):
        p = oracle.parse_template(q)
        if p is None or not p.relations:
            return "Q5"
        subj = p.subjects[0] if p.subjects else ""
        cands = [s for s in by_p.get(p.relations[0], []) if s != subj]
        return cands[0] if cands else "Q5"
    return pick


def test_learned_parse_on_wrong_subject_is_refused_in_eval_qa(ctx):
    """F1 (reason_eval): a noise-level subject slot that cleans up to another
    entity is refused in the eval (coverage 0), although memory holds
    answers for that entity; parse similarities are in the trace."""
    model = WrongSubjectFake(ctx.codebooks, run.make_reasoner(ctx).parse_template, _wrong_subject_picker(ctx))
    ctx.model = model
    q = next(r["question"] for r in run._read_jsonl(ctx.data_dir / "eval" / "qa_2hop.jsonl"))
    r_default = run.make_reasoner(ctx)
    p = r_default.parse_learned(q)
    assert 0.2 <= p.checks["s"]["sim"] < r_default.tau_parse_entity and p.subjects == []
    res = run.eval_qa(ctx, parses=("learned",), conditions=("train", "open_book"), max_items=20)
    for cond in ("train", "open_book"):
        for s in ("1hop", "2hop"):
            assert res[cond]["learned"][s]["coverage"] == 0.0, (cond, s)
    rows = [json.loads(x) for x in (ctx.out_dir / "qa_predictions.jsonl").read_text().splitlines()]
    assert rows and all(r["abstained"] for r in rows)
    assert {r["trace"]["reason"] for r in rows} == {"below_tau_parse"}
    assert all("sim" in r["trace"]["parse"]["checks"]["s"] for r in rows)


class SwapSubjectFake(FakeModel):
    """FakeModel whose subject slot is the EXACT code of a wrong entity (a
    confident wrong parse that the gate cannot see)."""

    def __init__(self, cb, oracle, pick):
        super().__init__(cb, oracle)
        self.pick = pick

    def parse_codes(self, texts, memory=None, max_bytes=256):
        out = super().parse_codes(texts, memory, max_bytes)
        for i, t in enumerate(texts):
            out["s"][i] = self.cb.entity.get(self.pick(t)).float()
        return out


def test_wrong_subject_answers_are_never_credited(ctx):
    """F1 (reason_eval): an answer whose text matches gold but comes from a
    wrong subject is coincidental and does not count as correct."""
    s = metrics.qa_scores([{"kind": "1hop", "answers": ["Bern"]}] * 2,
                          [{"text": "Bern", "abstained": False, "subject_ok": False},
                           {"text": "Bern", "abstained": False, "subject_ok": True}])
    assert s["n_correct"] == 1 and s["n_coincidental"] == 1 and s["selective_accuracy"] == 0.5
    # end to end: every person is "human", so a parse onto another person matches the gold text
    people = sorted({f["subject"] for f in reason.read_facts_jsonl(ctx.data_dir / "eval" / "facts_heldout.jsonl")
                     if f["property"] == "P31" and f["object"] == "Q5"})
    other = sorted({f["subject"] for f in reason.read_facts_jsonl(ctx.data_dir / "eval" / "facts_train.jsonl")
                    if f["property"] == "P31" and f["object"] == "Q5"})[0]
    ctx.model = SwapSubjectFake(ctx.codebooks, run.make_reasoner(ctx).parse_template, lambda q: other)
    recs = [r for r in run._read_jsonl(ctx.data_dir / "eval" / "qa_1hop.jsonl")
            if r["property"] == "P31" and r["subject"] in people][:5]
    assert recs
    preds, ans = run._qa_run(ctx, run.make_reasoner(ctx), recs, "learned", ctx.extra["train_triples"], "train", None)
    assert all(not p["abstained"] and p["text"] == "human" and p["subject_ok"] is False for p in preds)
    sc = metrics.qa_scores(recs, preds, None, ans)
    assert sc["n_correct"] == 0 and sc["n_coincidental"] == len(recs) and sc["accuracy"] == 0.0


def test_parse_calibration_uses_train_questions_only(ctx):
    """F1 (reason_eval): calibration questions come from facts_train and are
    never eval questions."""
    from ucm.train.data import eval_question_texts
    ex = run.parse_calibration_examples(ctx, 60)
    train_subj = {f["subject"] for f in reason.read_facts_jsonl(ctx.data_dir / "eval" / "facts_train.jsonl")}
    banned = eval_question_texts(ctx.data_dir)
    assert len(ex) == 60 and {len(r) for _q, _s, r in ex} == {1, 2}
    assert all(s in train_subj and q not in banned for q, s, _r in ex)
    assert ex == run.parse_calibration_examples(ctx, 60)


def test_is_answerable_any_complete_path():
    """F2 (reason_eval): answerable = at least one complete support path is
    in the condition's memory."""
    two = {"subject": "Q1", "properties": ["P27", "P30"], "answer_ids": ["Q9"], "answers": ["Eurasia"],
           "support": [["Q1", "P27", "Q2"], ["Q2", "P30", "Q9"], ["Q1", "P27", "Q3"], ["Q3", "P30", "Q9"]]}
    one_path = {("Q1", "P27", "Q3"), ("Q3", "P30", "Q9")}       # the Q2 bridge is heldout
    assert run.is_answerable(two, one_path)
    assert not run.is_answerable(two, {("Q1", "P27", "Q2"), ("Q3", "P30", "Q9")})   # no complete path
    assert not run.is_answerable(two, {("Q1", "P27", "Q1"), ("Q1", "P30", "Q9")})   # a bridge may not be the subject
    one = {"subject": "Q1", "property": "P31", "answer_ids": ["Q5", "Q6"], "answers": ["a", "b"]}
    assert run.is_answerable(one, {("Q1", "P31", "Q6")})
    assert not run.is_answerable(one, {("Q1", "P31", "Q7")})
    unk = {"subject": "Q1", "property": "P31", "answers": ["unknown"]}
    assert not run.is_answerable(unk, {("Q1", "P31", "Q6")})
    # effective abstention: a supported, correct answer is "should answer"
    recs = [two, unk]
    preds = [{"text": "Eurasia", "abstained": False}, {"text": "unknown", "abstained": True}]
    ans = [run.is_answerable(r, one_path) for r in recs]
    s = metrics.qa_scores(recs, preds, None, ans)
    assert s["n_answerable"] == 1 and s["answerable"]["accuracy"] == 1.0
    assert s["effective_abstain_recall"] == 1.0 and s["effective_abstain_precision"] == 1.0


def test_forgetting_after_uses_the_adaptation_session(data_dir, tmp_path):
    """F3 (reason_eval): the "after" val bpb is scored from the state of the
    session that read the adaptation articles (fast weights carried), with
    the adapted memory bank; not from a fresh state."""
    from ucm.model.config import ModelConfig
    from ucm.model.core import MemoryBank
    from ucm.model.model import UnifiedModel

    torch.manual_seed(0)
    cfg = ModelConfig.preset("tiny")
    model = UnifiedModel(cfg).eval()
    with torch.no_grad():
        for lv in model.core.levels:
            lv.plastic.W_slow.normal_(0.0, 0.3)
        model.core.reader.W_o.weight.normal_(0.0, 0.1)
    c = run.build_context(model, cfg.to_dict(), data_dir, tmp_path / "out", device="cpu", seed=0)
    res = run.eval_adaptation(c, max_items=3, max_articles=2, bpb_bytes=4000)
    f = res["forgetting"]

    texts = run._adaptation_texts(c, 2, 4096)
    assert texts
    mem2, _ = run.build_memory(c, data_dir, ["facts_train.jsonl", "facts_adaptation.jsonl"])
    bank2 = MemoryBank.from_memory(mem2)
    data = run._split_bytes(data_dir, "val", 4000, run._exclude_titles(data_dir))
    P, rows = cfg.patch_bytes, 8
    n_patch = len(data) // (rows * P)
    arr = torch.from_numpy(data[: rows * n_patch * P].astype(np.int64).reshape(rows, n_patch * P))

    def score(state, bank):
        nll = nb = 0.0
        pos = 0
        while pos < n_patch - 1:
            T = min(128, n_patch - 1 - pos)
            a, b, state = model.text_nll(arr[:, pos * P:(pos + T + 1) * P], state=state, memory=bank)
            nll, nb, pos = nll + float(a.double().sum()), nb + int(b.sum()), pos + T
        return nll / nb / math.log(2.0)

    sess = model.new_session(rows)
    for t in texts:
        model.read_text(sess, t, memory=bank2)
    expect = score(sess.core, bank2)
    sess.reset_fast_weights()
    expect_nf = score(sess.core, bank2)
    fresh = score(None, bank2)
    assert f["bpb_before"] == pytest.approx(score(None, c.bank), rel=1e-9)
    assert f["bpb_after"] == pytest.approx(expect, rel=1e-9)
    assert f["bpb_after_no_fast"] == pytest.approx(expect_nf, rel=1e-9)
    assert abs(expect - fresh) > 1e-6 and abs(expect - expect_nf) > 1e-6


def test_forgetting_reference_gold_covers_true_facts_added_by_adaptation(data_dir, tmp_path):
    """F4 (reason_eval): a true fact added by the adaptation writes (here a
    second P36 object that sorts first) is an answer, not forgetting."""
    import shutil
    root = tmp_path / "data"
    shutil.copytree(data_dir, root)
    train = reason.read_facts_jsonl(root / "eval" / "facts_train.jsonl")
    f = next(x for x in train if x["property"] == "P36")
    extra = {"subject": f["subject"], "subject_label": f["subject_label"], "property": "P36",
             "object": "Q900", "object_label": "Eurasia"}
    with open(root / "eval" / "facts_adaptation.jsonl", "a") as fh:
        fh.write(json.dumps(extra) + "\n")
    model = FakeModel()
    c = run.build_context(model, CFG, root, tmp_path / "out", device="cpu", seed=0, make_bank=False)
    model.cb = c.codebooks
    model.oracle = run.make_reasoner(c).parse_template
    res = run.eval_adaptation(c, max_items=100_000, max_articles=1)
    refs = run._reference_questions(c, 100_000)
    ref = next(r for r in refs if r["id"] == f"ref-{f['subject']}-P36")
    assert "Eurasia" not in ref["answers"]
    full = run._with_true_gold(c, [ref], run.build_memory(c, root, ["facts_train.jsonl", "facts_adaptation.jsonl"])[1])
    assert "Eurasia" in full[0]["answers"] and set(ref["answers"]) <= set(full[0]["answers"])
    assert run.make_reasoner(c, run.build_memory(c, root, ["facts_train.jsonl",
                                                          "facts_adaptation.jsonl"])[0]).answer(ref["question"]).text \
        == "Eurasia"                                   # the new object is the top answer after adaptation
    g = res["forgetting"]
    assert g["qa_accuracy_before"] == 1.0 and g["qa_accuracy_drop"] == 0.0


def test_eval_writes_into_eval_dir_of_a_run_directory(ctx, monkeypatch, tmp_path):
    """T6: ``--out runs/<name>`` (a training run directory) writes to
    ``runs/<name>/eval/`` as the run-directory contract says."""
    run_dir = tmp_path / "runs" / "smoke"
    (run_dir / "ckpt").mkdir(parents=True)
    (run_dir / "manifest.json").write_text("{}")
    assert run.resolve_out_dir(run_dir) == run_dir / "eval"
    assert run.resolve_out_dir(tmp_path / "plain") == tmp_path / "plain"
    seen = {}

    def fake_load(ckpt, data, out, **k):
        seen["out"] = Path(out)
        ctx.out_dir = Path(out)
        ctx.out_dir.mkdir(parents=True, exist_ok=True)
        return ctx

    monkeypatch.setattr(run, "load_context", fake_load)
    code = run.main(["--ckpt", "x.pt", "--data", str(ctx.data_dir), "--out", str(run_dir), "--suite", "qa,edit",
                     "--max-items", "3", "--parse", "template"])
    assert code == 0 and seen["out"] == run_dir / "eval"
    for name in ("eval.json", "metrics.json", "qa_predictions.jsonl"):
        assert (run_dir / "eval" / name).exists() and not (run_dir / name).exists()
