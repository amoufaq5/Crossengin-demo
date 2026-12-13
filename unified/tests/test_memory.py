"""Tests for ucm.memory.AssociativeMemory: CrossEngin evidence semantics,
read filtering, retraction cascade, edit/history, delete, disk round-trip,
re-encoding and read ordering.

Constants are checked against the NOVA sources themselves (read from the
repository checkout, no network) so a drift on either side is caught.
"""

import json
import re
import sqlite3
from pathlib import Path

import numpy as np
import pytest
import torch

from ucm import hv
from ucm import memory as M
from ucm.memory import AssociativeMemory

DIM = 1024
REPO = Path(__file__).resolve().parents[2]
NOVA = {
    "atom": REPO / "src/kg/atom_store.nova",
    "sa": REPO / "src/learning/source_authority.nova",
    "promo": REPO / "src/learning/promotion.nova",
    "ct": REPO / "src/learning/confidence_thresholds.nova",
    "lic": REPO / "src/kg/licenses.nova",
}


@pytest.fixture
def cb():
    return hv.Codebook("mem", DIM, seed=1)


@pytest.fixture
def mem():
    m = AssociativeMemory(DIM, "bipolar")
    yield m
    m.close()


def _flip(v: torch.Tensor, frac: float) -> torch.Tensor:
    out = v.clone()
    out[: int(len(v) * frac)] *= -1
    return out


# ---- constants vs NOVA ------------------------------------------------------

def _nova_lets(path: Path) -> dict[str, int]:
    text = path.read_text()
    return {m.group(1): int(m.group(2)) for m in re.finditer(r"^let\s+(\w+)\s*=\s*(-?\d+)", text, re.M)}


def _nova_fn_returns(path: Path, fn: str) -> list[int]:
    text = path.read_text()
    body = re.search(rf"fn {fn}\([^)]*\)\s*\{{(.*?)\n\}}", text, re.S).group(1)
    return [int(x) for x in re.findall(r"return (\d+)", body)]


@pytest.mark.skipif(not NOVA["atom"].exists(), reason="NOVA sources not present")
def test_constants_match_nova():
    atom = _nova_lets(NOVA["atom"])
    assert M.BEL_PRIOR == atom["BEL_PRIOR"] == 1000
    assert M.BEL_FORMAL_PIN == atom["BEL_FORMAL_PIN"]
    for name in ("GRADE_UNKNOWN", "GRADE_FORMAL", "GRADE_EMPIRICAL_STRONG", "GRADE_EMPIRICAL_WEAK",
                 "GRADE_TESTIMONIAL", "GRADE_CONTESTED", "LICENSE_UNKNOWN", "LICENSE_OWNER",
                 "LICENSE_OPEN", "LICENSE_CC_BY_SA", "LICENSE_PROPRIETARY"):
        assert getattr(M, name) == atom[name], name
    assert M.PROOF_NONE == atom["PROV_NONE"]
    # grade_weight: STRONG, WEAK, TESTIMONIAL, CONTESTED, default
    assert _nova_fn_returns(NOVA["atom"], "grade_weight") == [
        M.grade_weight(g) for g in (M.GRADE_EMPIRICAL_STRONG, M.GRADE_EMPIRICAL_WEAK,
                                    M.GRADE_TESTIMONIAL, M.GRADE_CONTESTED, M.GRADE_UNKNOWN)]

    sa = _nova_lets(NOVA["sa"])
    assert (M.TIER_A, M.TIER_B, M.TIER_C) == (sa["SA_TIER_A"], sa["SA_TIER_B"], sa["SA_TIER_C"])
    assert _nova_fn_returns(NOVA["sa"], "sa_weight") == [M.tier_weight(t) for t in (M.TIER_A, M.TIER_B, M.TIER_C)]
    assert _nova_fn_returns(NOVA["sa"], "sa_increment") == [
        M.tier_increment(t) for t in (M.TIER_A, M.TIER_B, M.TIER_C)] == [3000, 1500, 600]

    promo = _nova_lets(NOVA["promo"])
    for ours, theirs in (("STATE_CANDIDATE", "CAND_CANDIDATE"), ("STATE_PROMOTED", "CAND_PROMOTED"),
                         ("STATE_QUARANTINED", "CAND_QUARANTINED"), ("STATE_CONTESTED", "CAND_CONTESTED"),
                         ("STATE_REJECTED", "CAND_REJECTED")):
        assert getattr(M, ours) == promo[theirs], ours
    assert M.CAND_HIGH_CONF == promo["CAND_HIGH_CONF"]
    assert M.CAND_STRONG_CORROBORATION == promo["CAND_STRONG_CORROBORATION"]

    ct = _nova_lets(NOVA["ct"])
    for name in ("CT_LOW_STRENGTH", "CT_LOW_MEAN", "CT_HIGH_STRENGTH", "CT_HIGH_MEAN"):
        assert getattr(M, name) == ct[name], name


def test_licence_and_grade_helpers():
    assert [M.licence_clean(c) for c in range(5)] == [False, True, True, True, False]
    assert M.assign_grade(0) == M.GRADE_TESTIMONIAL
    assert M.assign_grade(1) == M.GRADE_EMPIRICAL_WEAK
    assert M.assign_grade(2) == M.GRADE_EMPIRICAL_STRONG
    assert M.assign_grade(0, formally_proven=True) == M.GRADE_FORMAL


# ---- evidence math ----------------------------------------------------------

def test_prior_mean_strength(mem, cb):
    i = mem.write(cb.get("a"), label="a")
    e = mem.get(i)
    assert (e.alpha_milli, e.beta_milli) == (1000, 1000)
    assert mem.mean(i) == 0.5 and mem.mean_milli(i) == 500
    assert mem.strength(i) == 2.0
    assert mem.evidence(i) == 0
    assert M.bel_mean_milli(0, 0) == 500


@pytest.mark.parametrize("tier,inc", [("A", 3000), ("B", 1500), ("C", 600), (M.TIER_A, 3000)])
def test_tier_increments(mem, cb, tier, inc):
    i = mem.write(cb.get("a"))
    mem.observe(i, +1, tier)
    e = mem.get(i)
    assert (e.alpha_milli, e.beta_milli) == (1000 + inc, 1000)
    mem.observe(i, -1, tier)
    e = mem.get(i)
    assert (e.alpha_milli, e.beta_milli) == (1000 + inc, 1000 + inc)
    assert mem.mean(i) == 0.5
    log = mem.evidence_log(i)
    assert [(r["sign"], r["d_alpha"], r["d_beta"]) for r in log] == [(1, inc, 0), (-1, 0, inc)]


def test_observe_defaults_to_entry_tier_and_integer_mean(mem, cb):
    i = mem.write(cb.get("a"), tier="B")
    mem.observe(i, 1)
    mem.observe(i, 1)
    mem.observe(i, -1, "C")
    e = mem.get(i)
    assert (e.alpha_milli, e.beta_milli) == (4000, 1600)
    assert mem.mean_milli(i) == 4000 * 1000 // 5600 == 714
    assert mem.mean(i) == pytest.approx(4000 / 5600)
    assert mem.strength(i) == pytest.approx(5.6)
    assert mem.evidence(i) == 3          # (5600 - 2000) // 1000
    assert mem.get(i).version == 0       # observations do not bump version


def test_formal_requires_proof_and_pins(mem, cb):
    with pytest.raises(ValueError):
        mem.write(cb.get("t"), grade=M.GRADE_FORMAL)
    i = mem.write(cb.get("t"), grade="formal", proof_ref=7)
    mem.observe(i, +1, "C")
    e = mem.get(i)
    assert (e.alpha_milli, e.beta_milli) == (M.BEL_FORMAL_PIN, M.BEL_PRIOR)
    assert mem.mean_milli(i) == 999
    mem.observe(i, +1, "A")                  # pinned, not accumulated
    assert mem.get(i).alpha_milli == M.BEL_FORMAL_PIN
    mem.observe_graded(i, -1)
    e = mem.get(i)
    assert (e.alpha_milli, e.beta_milli) == (M.BEL_PRIOR, M.BEL_FORMAL_PIN)


@pytest.mark.parametrize("grade,w", [(M.GRADE_EMPIRICAL_STRONG, 1000), (M.GRADE_EMPIRICAL_WEAK, 400),
                                     (M.GRADE_TESTIMONIAL, 250), (M.GRADE_CONTESTED, 250),
                                     (M.GRADE_UNKNOWN, 600)])
def test_graded_observation_weights(mem, cb, grade, w):
    i = mem.write(cb.get("g"), grade=grade)
    mem.observe_graded(i, 1)
    mem.observe_graded(i, -1)
    e = mem.get(i)
    assert (e.alpha_milli, e.beta_milli) == (1000 + w, 1000 + w)


def test_learned_enough_thresholds(mem, cb):
    k = cb.get("x")
    assert mem.learned_enough(mem.write(k, alpha=9, beta=3)) is True            # 12.0, 0.75
    assert mem.learned_enough(mem.write(k, alpha=9, beta=3.001)) is False       # mean 749
    assert mem.learned_enough(mem.write(k, alpha=8.25, beta=2.749)) is False    # strength 10.999
    assert mem.learned_enough(mem.write(k, alpha=17, beta=3), "high") is True   # 20.0, 0.85
    assert mem.learned_enough(mem.write(k, alpha=16.95, beta=2.99), "high") is False  # 19.94, mean 850
    assert mem.learned_enough(mem.write(k, alpha=17, beta=3.1), "high") is False  # mean 845
    assert mem.learned_enough(mem.write(k, alpha=17, beta=3), "low") is True


def test_protection_and_hard_conflict(mem, cb):
    k = cb.get("x")
    assert mem.is_protected(mem.write(k, licence="owner")) is True
    assert mem.is_protected(mem.write(k, alpha=4, beta=1)) is False      # mean exactly 800
    assert mem.is_protected(mem.write(k, alpha=4.1, beta=1)) is True     # 803
    assert mem.is_high_confidence(mem.write(k, alpha=16.2, beta=4)) is True     # 20.2, mean 801
    assert mem.is_high_confidence(mem.write(k, alpha=16.2, beta=3.8)) is True   # 20.0, mean 810
    assert mem.is_high_confidence(mem.write(k, alpha=16.1, beta=3.8)) is False  # 19.9, mean 809
    assert mem.is_high_confidence(mem.write(k, alpha=16, beta=4)) is False      # 20.0, mean 800


def test_govern_licence_gate(mem, cb):
    q = mem.write(cb.get("q"), licence=M.LICENSE_UNKNOWN)
    p = mem.write(cb.get("p"), licence=M.LICENSE_PROPRIETARY)
    o = mem.write(cb.get("o"), licence=M.LICENSE_OWNER)
    w = mem.write(cb.get("w"), licence=M.LICENSE_OPEN)
    assert mem.govern(q) == M.STATE_QUARANTINED
    assert mem.govern(p) == M.STATE_QUARANTINED
    assert mem.get(q).grade == M.GRADE_EMPIRICAL_WEAK
    assert not mem.readable(q, include_candidates=True, include_contested=True)
    assert mem.get(q).alpha_milli == 1000
    assert mem.govern(o) == M.STATE_PROMOTED
    assert mem.get(o).grade == M.GRADE_TESTIMONIAL and mem.get(o).alpha_milli == 1250
    assert mem.govern(w) == M.STATE_PROMOTED
    assert mem.get(w).grade == M.GRADE_EMPIRICAL_WEAK and mem.get(w).alpha_milli == 1400


# ---- read filtering ---------------------------------------------------------

def test_candidate_exclusion(mem, cb):
    k = cb.get("k")
    cand = mem.write(k, state="candidate")
    prom = mem.write(k, state=M.STATE_PROMOTED)
    ungov = mem.write(k)
    assert {h.id for h in mem.read(k, k=10)} == {prom, ungov}
    assert {h.id for h in mem.read(k, k=10, include_candidates=True)} == {cand, prom, ungov}
    mem.edit(cand, state="promoted")
    assert cand in {h.id for h in mem.read(k, k=10)}


def test_quarantined_rejected_contested_exclusion(mem, cb):
    k = cb.get("k")
    q = mem.write(k, state="quarantined")
    r = mem.write(k, state="rejected")
    c = mem.write(k, state="contested")
    ok = mem.write(k, state="promoted")
    assert [h.id for h in mem.read(k, k=10, include_candidates=True)] == [ok]
    got = {h.id for h in mem.read(k, k=10, include_candidates=True, include_contested=True)}
    assert got == {c, ok}
    assert q not in got and r not in got


def test_min_mean_filter(mem, cb):
    k = cb.get("k")
    lo = mem.write(k, alpha=1, beta=3)
    hi = mem.write(k, alpha=3, beta=1)
    assert [h.id for h in mem.read(k, k=5, min_mean=0.6)] == [hi]
    assert [h.id for h in mem.read(k, k=5, min_mean=0.25)] == [lo, hi]
    assert mem.read(k, k=5, min_mean=0.8) == []


def test_read_ordering_and_ties(mem, cb):
    q = cb.get("q")
    far = mem.write(_flip(q, 0.30), label="far")
    exact = mem.write(q, label="exact", value=cb.get("v_exact"))
    near = mem.write(_flip(q, 0.10), label="near")
    mem.write(cb.get("random"), label="rand")
    twin = mem.write(q, label="twin")
    hits = mem.read(q, k=4)
    assert [h.id for h in hits] == [exact, twin, near, far]
    expected = [1.0, 1.0, 1 - 2 * int(DIM * 0.10) / DIM, 1 - 2 * int(DIM * 0.30) / DIM]
    assert [h.score for h in hits] == pytest.approx(expected, abs=1e-6)
    assert torch.equal(hits[0].value, cb.get("v_exact"))
    assert hits[0].label == "exact"
    assert [h.id for h in mem.read(q, k=1)] == [exact]
    assert mem.read(q, k=0) == []


def test_bipolar_memory_rejects_non_bipolar_codes(mem, cb):
    with pytest.raises(ValueError):
        mem.write(cb.get("a") * 0.5)
    with pytest.raises(ValueError):
        mem.write(torch.ones(DIM + 1))


# ---- retraction --------------------------------------------------------------

def test_retract_cascade_multi_level(mem, cb):
    a = mem.write(cb.get("a"), label="a")
    b = mem.write(cb.get("b"), label="b", derived_from=[a])
    c = mem.write(cb.get("c"), label="c", derived_from=[b])
    d = mem.write(cb.get("d"), label="d", derived_from=[a])
    e = mem.write(cb.get("e"), label="e")
    f = mem.write(cb.get("f"), label="f", derived_from=[e, c])   # depth 3, mixed parents
    g = mem.write(cb.get("g"), label="g", derived_from=[e])

    assert mem.retract(b) == [b, c, f]
    assert not mem.get(a).retracted and not mem.get(d).retracted
    assert mem.retract(a) == [a, d]           # b, c, f already retracted
    for i in (a, b, c, d, f):
        ent = mem.get(i)
        assert ent.retracted                   # kept for audit
        assert mem.read(cb.get(ent.label), k=1)[0].id not in (a, b, c, d, f)
        assert not mem.readable(i, include_candidates=True, include_contested=True)
    for i in (e, g):
        assert not mem.get(i).retracted
        assert mem.read(mem.get(i).key, k=1)[0].id == i
    log = mem.retraction_log()
    assert [(r["id"], r["root"]) for r in log] == [(b, b), (c, b), (f, b), (a, a), (d, a)]
    assert mem.history(c)[-1]["retracted"] is True
    assert mem.history(c)[0]["retracted"] is False
    with pytest.raises(ValueError):
        mem.write(cb.get("z"), derived_from=[a])
    with pytest.raises(ValueError):
        mem.edit(c, label="nope")


def test_retract_follows_edited_derivations(mem, cb):
    a = mem.write(cb.get("a"))
    b = mem.write(cb.get("b"))
    c = mem.write(cb.get("c"), derived_from=[a])
    mem.edit(c, derived_from=[b])
    assert mem.retract(a) == [a]
    assert mem.retract(b) == [b, c]
    with pytest.raises(ValueError):
        mem.write(cb.get("d"), derived_from=[999])


def test_derivation_cycle_rejected(mem, cb):
    a = mem.write(cb.get("a"))
    b = mem.write(cb.get("b"), derived_from=[a])
    with pytest.raises(ValueError):
        mem.edit(a, derived_from=[b])
    with pytest.raises(ValueError):
        mem.edit(a, derived_from=[a])


# ---- edit / history / delete -----------------------------------------------------

def test_edit_and_history(mem, cb):
    i = mem.write(cb.get("k"), value=cb.get("v1"), label="old", source="s1")
    created = mem.get(i).created
    assert mem.edit(i, label="new", value=cb.get("v2"), tier="A") == 1
    assert mem.edit(i, key=cb.get("k2")) == 2
    e = mem.get(i)
    assert (e.label, e.tier, e.version, e.created) == ("new", M.TIER_A, 2, created)
    assert e.updated > created
    hist = mem.history(i)
    assert [h["version"] for h in hist] == [0, 1, 2]
    assert [h["label"] for h in hist] == ["old", "new", "new"]
    assert torch.equal(hist[0]["value"], cb.get("v1"))
    assert torch.equal(hist[1]["value"], cb.get("v2"))
    assert torch.equal(hist[1]["key"], cb.get("k"))
    assert torch.equal(hist[2]["key"], cb.get("k2"))
    hits = mem.read(cb.get("k2"), k=1)
    assert hits[0].id == i and torch.equal(hits[0].value, cb.get("v2"))
    assert mem.read(cb.get("k"), k=1)[0].score < 0.2
    with pytest.raises(ValueError):
        mem.edit(i, id=5)
    with pytest.raises(ValueError):
        mem.edit(i, grade="formal")          # FORMAL without proof_ref
    assert mem.get(i).version == 2            # rejected edits leave no trace


def test_delete_is_hard(mem, cb):
    a = mem.write(cb.get("a"))
    b = mem.write(cb.get("b"))
    mem.observe(a, 1, "A")
    mem.edit(a, label="x")
    mem.delete(a)
    assert a not in mem and len(mem) == 1
    with pytest.raises(KeyError):
        mem.get(a)
    with pytest.raises(KeyError):
        mem.history(a)
    assert mem.evidence_log(a) == []
    assert [h.id for h in mem.read(cb.get("a"), k=5)] == [b]
    c = mem.write(cb.get("c"))
    assert c > b                               # ids are never reused


# ---- disk round trip -------------------------------------------------------

def _state(m: AssociativeMemory) -> dict:
    out = {}
    for i in m.ids():
        e = m.get(i)
        out[i] = (e.metadata(), e.key.clone(), e.value.clone(), m.history(i), m.evidence_log(i))
    return out


def _assert_same_state(s1: dict, s2: dict) -> None:
    assert s1.keys() == s2.keys()
    for i in s1:
        meta1, k1, v1, h1, ev1 = s1[i]
        meta2, k2, v2, h2, ev2 = s2[i]
        assert meta1 == meta2
        assert torch.equal(k1, k2) and torch.equal(v1, v2)
        assert len(h1) == len(h2)
        for x, y in zip(h1, h2):
            assert {kk: vv for kk, vv in x.items() if kk not in ("key", "value")} == \
                   {kk: vv for kk, vv in y.items() if kk not in ("key", "value")}
            assert torch.equal(x["key"], y["key"]) and torch.equal(x["value"], y["value"])
        assert ev1 == ev2


def test_disk_round_trip_bipolar(tmp_path, cb):
    path = str(tmp_path / "mem")
    m = AssociativeMemory(DIM, "bipolar", path=path)
    ids = [m.write(cb.get(f"k{i}"), value=cb.get(f"v{i}"), label=f"l{i}", source=f"src{i}",
                   tier="B", licence="open", state="promoted", source_pointer={"label": f"k{i}"},
                   derived_from=[1] if i > 0 else [])
           for i in range(40)]                        # > initial capacity: memmap must grow
    m.observe(ids[3], 1, "A")
    m.observe_graded(ids[3], -1)
    m.edit(ids[5], label="edited", value=cb.get("other"))
    m.retract(ids[7])
    m.delete(ids[9])
    before = _state(m)
    reads = [(h.id, h.score) for h in m.read(cb.get("k5"), k=5)]
    log = m.retraction_log()
    m.close()
    assert (tmp_path / "mem" / "keys.bin").stat().st_size >= 40 * DIM // 8

    m2 = AssociativeMemory(path=path)
    assert (m2.dim, m2.kind) == (DIM, "bipolar")
    _assert_same_state(before, _state(m2))
    assert [(h.id, h.score) for h in m2.read(cb.get("k5"), k=5)] == reads
    assert m2.retraction_log() == log
    new = m2.write(cb.get("fresh"))
    assert new == ids[-1] + 1
    assert m2.get(new).created > max(e[0]["updated"] for e in before.values())
    assert m2.retract(ids[0]) == sorted(set(ids) - {ids[7], ids[9]})   # cascade index rebuilt
    m2.close()
    with pytest.raises(ValueError):
        AssociativeMemory(DIM * 2, "bipolar", path=path)
    with pytest.raises(ValueError):
        AssociativeMemory(DIM, "real", path=path)


def test_disk_round_trip_real(tmp_path):
    rcb = hv.Codebook("real", 256, seed=2, kind="real")
    path = str(tmp_path / "rmem")
    with AssociativeMemory(256, "real", path=path) as m:
        i = m.write(rcb.get("a") * 3.0, value=rcb.get("b"))
        stored = m.get(i).key
        # float16 storage: cache holds the rounded value, close to the input
        assert torch.allclose(stored, rcb.get("a") * 3.0, atol=1e-2)
        assert torch.equal(stored, (rcb.get("a") * 3.0).half().float())
        before = _state(m)
    with AssociativeMemory(path=path) as m2:
        _assert_same_state(before, _state(m2))
        assert m2.read(rcb.get("a"), k=1)[0].id == i


def test_in_memory_needs_dim_and_kind():
    with pytest.raises(ValueError):
        AssociativeMemory()
    with pytest.raises(ValueError):
        AssociativeMemory(DIM, "ternary")


# ---- re-encoding -----------------------------------------------------------

def test_reencode_from_source_pointer(mem):
    v0 = hv.Codebook("words", DIM, seed=5, version=0)
    v1 = hv.Codebook("words", DIM, seed=5, version=1)
    ids = [mem.write(v0.get(w), label=w, source_pointer=w) for w in ("cat", "dog", "emu")]
    orphan = mem.write(v0.get("orphan"), label="orphan")        # no pointer
    calls = []

    def fn(pointer, entry):
        calls.append((pointer, entry.id))
        return v1.get(pointer), v1.get(pointer + ":value")

    out = mem.reencode(fn, new_code_version=1)
    assert out == {"reencoded": ids, "skipped": [orphan]}
    assert calls == [("cat", ids[0]), ("dog", ids[1]), ("emu", ids[2])]
    assert mem.code_version == 1
    for w, i in zip(("cat", "dog", "emu"), ids):
        e = mem.get(i)
        assert e.code_version == 1 and e.version == 1
        assert torch.equal(e.key, v1.get(w)) and torch.equal(e.value, v1.get(w + ":value"))
        hit = mem.read(v1.get(w), k=1)[0]
        assert hit.id == i and hit.score == pytest.approx(1.0)
        assert torch.equal(mem.history(i)[0]["key"], v0.get(w))
    assert mem.get(orphan).code_version == 0
    assert torch.equal(mem.get(orphan).key, v0.get("orphan"))
    assert mem.get(mem.write(v1.get("new"))).code_version == 1
    with pytest.raises(ValueError):
        mem.reencode(fn, new_code_version=1)


def test_reencode_single_code_return(mem):
    v0 = hv.Codebook("w", DIM, seed=5, version=0)
    v1 = hv.Codebook("w", DIM, seed=5, version=1)
    i = mem.write(v0.get("a"), value=v0.get("x"), source_pointer="a")
    mem.reencode(lambda p, e: v1.get(p), new_code_version=3)
    e = mem.get(i)
    assert torch.equal(e.key, v1.get("a")) and torch.equal(e.value, v1.get("a"))
    assert e.code_version == 3 and mem.code_version == 3


# ---- retracted entries are frozen (S1-HVMEM-2) -------------------------------

def test_retracted_entries_refuse_observations_and_reencode_skips_them(mem):
    v0 = hv.Codebook("w", DIM, seed=5, version=0)
    v1 = hv.Codebook("w", DIM, seed=5, version=1)
    p = mem.write(v0.get("p"), source_pointer="p")
    c = mem.write(v0.get("c"), source_pointer="c", derived_from=[p])
    live = mem.write(v0.get("live"), source_pointer="live")
    assert mem.retract(p) == [p, c]
    before = {i: (mem.get(i).metadata(), mem.get(i).key) for i in (p, c)}
    with pytest.raises(ValueError, match="retracted"):
        mem.observe(p, +1, "A")
    with pytest.raises(ValueError, match="retracted"):
        mem.observe_graded(c, 1)
    with pytest.raises(ValueError, match="retracted"):
        mem.edit(c, label="x")
    assert mem.evidence_log(p) == [] and mem.evidence_log(c) == []
    out = mem.reencode(lambda ptr, e: v1.get(ptr), new_code_version=1)
    assert out == {"reencoded": [live], "skipped": [p, c]}
    for i in (p, c):
        meta, key = before[i]
        assert mem.get(i).metadata() == meta          # alpha, version, code_version unchanged
        assert torch.equal(mem.get(i).key, key)
    assert mem.get(live).code_version == 1 and torch.equal(mem.get(live).key, v1.get("live"))


# ---- source_pointer normalisation (S1-HVMEM-4) ---------------------------------

def test_source_pointer_json_normalised_and_get_returns_copy(tmp_path, cb):
    path = str(tmp_path / "sp")
    m = AssociativeMemory(DIM, "bipolar", path=path)
    a = m.write(cb.get("a"), source_pointer=("Q42", 7))
    b = m.write(cb.get("b"), source_pointer={1: "wiki"})
    c = m.write(cb.get("c"), source_pointer={"qid": "Q1"})
    assert m.get(a).source_pointer == ["Q42", 7]        # as sqlite will return it
    assert m.get(b).source_pointer == {"1": "wiki"}
    m.get(c).source_pointer["qid"] = "MUTATED"           # a copy: no effect
    assert m.get(c).source_pointer == {"qid": "Q1"}
    m.edit(c, source_pointer=("Q9", {2: 3}))
    assert m.get(c).source_pointer == ["Q9", {"2": 3}]
    seen = {}

    def fn(ptr, entry):
        seen[entry.id] = json.loads(json.dumps(ptr))
        ptr.append("junk") if isinstance(ptr, list) else ptr.update(junk=1)  # must not leak back
        return cb.get(f"new{entry.id}")

    m.reencode(fn, 1)
    assert seen == {a: ["Q42", 7], b: {"1": "wiki"}, c: ["Q9", {"2": 3}]}
    ram = {i: m.get(i).source_pointer for i in (a, b, c)}
    assert ram == {a: ["Q42", 7], b: {"1": "wiki"}, c: ["Q9", {"2": 3}]}
    m.close()
    with AssociativeMemory(path=path) as m2:
        assert {i: m2.get(i).source_pointer for i in (a, b, c)} == ram
    with AssociativeMemory(DIM, "bipolar") as m3, pytest.raises(TypeError):
        m3.write(cb.get("x"), source_pointer={"s": {1, 2}})


# ---- retraction-log clocks and hard-delete erasure (S1-HVMEM-5) ------------------

def test_retraction_log_clocks(mem, cb):
    a = mem.write(cb.get("a"))
    b = mem.write(cb.get("b"), derived_from=[a])
    c = mem.write(cb.get("c"), derived_from=[b])
    x = mem.write(cb.get("x"))
    mem.observe(x, 1)
    earlier = max(mem.evidence_log(x)[-1]["clock"], max(mem.get(i).updated for i in (a, b, c, x)))
    assert mem.retract(b) == [b, c]
    first = mem.retraction_log()
    assert [r["clock"] for r in first] == [mem.get(b).updated] * 2   # shared clock = root's post-retraction clock
    assert first[0]["clock"] > earlier
    mem.observe(x, 1)
    assert mem.retract(a) == [a]
    second = mem.retraction_log()[2:]
    assert [r["clock"] for r in second] == [mem.get(a).updated]
    assert second[0]["clock"] > first[0]["clock"]
    assert second[0]["clock"] > mem.get(c).updated                  # later than every earlier mutation
    assert second[0]["clock"] > mem.evidence_log(x)[-1]["clock"]


def _code_rows(path, name: str) -> np.ndarray:
    return np.fromfile(str(path / name), dtype=np.uint8).reshape(-1, DIM // 8)


def test_delete_zeroes_code_rows_on_disk(tmp_path, cb):
    m = AssociativeMemory(DIM, "bipolar", path=str(tmp_path / "d"))
    a = m.write(cb.get("a"), value=cb.get("va"))
    b = m.write(cb.get("b"))
    slot_a, slot_b = m.get(a).slot, m.get(b).slot
    for name in ("keys.bin", "values.bin"):
        assert _code_rows(tmp_path / "d", name)[slot_a].any()
    m.delete(a)
    for name in ("keys.bin", "values.bin"):
        rows = _code_rows(tmp_path / "d", name)            # read while the memory is still open
        assert not rows[slot_a].any()
        assert np.array_equal(rows[slot_b], hv.to_bits(cb.get("b")))
    m.close()


# ---- persistence without close and atomic re-encoding (S1-HVMEM-1, -3) -----------

_CHILD = r"""
import os, sys
sys.path.insert(0, "tests")
import torch
from test_memory import DIM, _state
from ucm import hv
from ucm.memory import AssociativeMemory

path, mode, state_file = sys.argv[1:4]
cb = hv.Codebook("mem", DIM, seed=1)
v1 = hv.Codebook("mem", DIM, seed=1, version=1)
m = AssociativeMemory(DIM, "bipolar", path=path)
ids = [m.write(cb.get(f"k{i}"), value=cb.get(f"v{i}"), label=f"l{i}", tier="B", licence="open",
               state="promoted", source_pointer={"label": f"k{i}"}, derived_from=[1] if i else [])
       for i in range(40)]
m.observe(ids[3], 1, "A")
m.observe_graded(ids[3], -1)
m.edit(ids[5], label="edited", value=cb.get("other"))
m.retract(ids[7])
m.delete(ids[9])
torch.save({"state": _state(m), "log": m.retraction_log(), "clock": m._clock,
            "code_version": m.code_version, "next_slot": m._next_slot}, state_file)


class CrashOnCommit:
    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def commit(self):
        os._exit(9)


calls = []


def fn(ptr, entry):
    calls.append(entry.id)
    if mode == "crash_in_fn" and len(calls) == 3:
        os._exit(9)
    return v1.get(ptr["label"])


if mode == "crash_at_commit":
    m._db = CrashOnCommit(m._db)
if mode != "mutate":
    m.reencode(fn, 1)
os._exit(0)   # no close(): every completed mutation must already be on disk
"""


def _run_child(tmp_path, mode: str):
    import subprocess
    import sys
    path, state_file = tmp_path / "mem", tmp_path / "state.pt"
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run([sys.executable, "-c", _CHILD, str(path), mode, str(state_file)],
                          cwd=root, capture_output=True, text=True)
    assert proc.returncode == (0 if mode == "mutate" else 9), proc.stderr
    return path, torch.load(state_file, weights_only=False)


@pytest.mark.parametrize("mode", ["mutate", "crash_in_fn", "crash_at_commit"])
def test_reopen_after_exit_without_close(tmp_path, mode):
    path, saved = _run_child(tmp_path, mode)
    if mode == "crash_at_commit":
        # the new codes reached keys.bin (fresh slots) before the commit died
        rows = _code_rows(path, "keys.bin")
        assert rows[saved["next_slot"]:].any()
    m = AssociativeMemory(path=str(path))
    _assert_same_state(saved["state"], _state(m))
    assert m.retraction_log() == saved["log"]
    assert m._clock == saved["clock"] and m.code_version == saved["code_version"] == 0
    # no row on disk that the metadata does not account for
    used = {m.get(i).slot for i in m.ids()}
    for name in ("keys.bin", "values.bin"):
        rows = _code_rows(path, name)
        assert not rows[[s for s in range(len(rows)) if s not in used]].any()
    # a retry is a clean run: one version bump per live entry with a pointer
    v1 = hv.Codebook("mem", DIM, seed=1, version=1)
    out = m.reencode(lambda p, e: v1.get(p["label"]), 1)
    assert 8 in out["skipped"]                           # ids[7] is retracted
    for i in out["reencoded"]:
        e = m.get(i)
        assert e.version == saved["state"][i][0]["version"] + 1 and e.code_version == 1
        assert torch.equal(e.key, v1.get(f"k{i - 1}"))
    m.close()
    with AssociativeMemory(path=str(path)) as m3:
        assert all(m3.get(i).code_version == 1 for i in out["reencoded"])


def test_reencode_exception_changes_nothing(tmp_path, cb):
    v1 = hv.Codebook("mem", DIM, seed=1, version=1)
    m = AssociativeMemory(DIM, "bipolar", path=str(tmp_path / "x"))
    ids = [m.write(cb.get(w), source_pointer=w) for w in ("a", "b", "c")]
    before = _state(m)
    keys_before = _code_rows(tmp_path / "x", "keys.bin").copy()

    def bad(ptr, entry):
        if ptr == "c":
            raise RuntimeError("encoder failed")
        return v1.get(ptr)

    with pytest.raises(RuntimeError):
        m.reencode(bad, 1)
    with pytest.raises(ValueError):
        m.reencode(lambda p, e: torch.ones(DIM + 1) if p == "c" else v1.get(p), 1)   # invalid code
    assert m.code_version == 0
    _assert_same_state(before, _state(m))
    assert np.array_equal(_code_rows(tmp_path / "x", "keys.bin"), keys_before)

    class FailingCommit:
        def __init__(self, db):
            self._db = db

        def __getattr__(self, name):
            return getattr(self._db, name)

        def commit(self):
            raise sqlite3.OperationalError("disk I/O error")

    real = m._db
    m._db = FailingCommit(real)
    with pytest.raises(sqlite3.OperationalError):
        m.reencode(lambda p, e: v1.get(p), 1)
    m._db = real
    assert m.code_version == 0
    _assert_same_state(before, _state(m))                # RAM state rolled back
    assert np.array_equal(_code_rows(tmp_path / "x", "keys.bin")[:len(keys_before)], keys_before)
    assert not _code_rows(tmp_path / "x", "keys.bin")[len(ids):].any()

    out = m.reencode(lambda p, e: v1.get(p), 1)
    assert out["reencoded"] == ids
    assert [m.get(i).version for i in ids] == [1, 1, 1]
    assert [len(m.history(i)) for i in ids] == [2, 2, 2]
    m.close()
    with AssociativeMemory(path=str(tmp_path / "x")) as m2:
        assert [m2.get(i).version for i in ids] == [1, 1, 1] and m2.code_version == 1
        assert all(torch.equal(m2.get(i).key, v1.get(w)) for i, w in zip(ids, "abc"))
