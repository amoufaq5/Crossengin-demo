"""Tests for ucm.reason: codes, memory build, template / learned parse, the
checked reasoning loop (1-hop, 2-hop, abstentions), edits and traces.

Everything is built from a small handcrafted fact set in RAM; no network,
no prepared data directory.
"""

from __future__ import annotations

import json

import pytest
import torch

from ucm import hv, reason
from ucm.data.evalsets import COMPOSITIONS, TEMPLATES
from ucm.data.wikidata import Entity, Fact
from ucm.memory import AssociativeMemory

K = 1024


def F(s, sl, p, o, ol):
    return {"subject": s, "subject_label": sl, "property": p, "object": o, "object_label": ol}


FACTS = [
    F("Q1", "Alphaland", "P36", "Q2", "Alphaville"),
    F("Q1", "Alphaland", "P30", "Q3", "Northia"),
    F("Q1", "Alphaland", "P38", "Q4", "alpha coin"),
    F("Q1", "Alphaland", "P47", "Q5", "Betaland"),
    F("Q1", "Alphaland", "P47", "Q7", "Deltaland"),
    F("Q1", "Alphaland", "P17", "Q1", "Alphaland"),  # Wikidata-style self fact
    F("Q2", "Alphaville", "P17", "Q1", "Alphaland"),
    F("Q5", "Betaland", "P36", "Q6", "Betatown"),
    F("Q5", "Betaland", "P30", "Q3", "Northia"),
    F("Q10", "Ann Example", "P19", "Q2", "Alphaville"),
    F("Q10", "Ann Example", "P27", "Q1", "Alphaland"),
    F("Q20", "Hydrogen", "P1086", "1", "1"),
    F("Q31", "Georgia", "P36", "Q32", "Tbilisi"),
    F("Q30", "Georgia", "P31", "Q33", "state"),
    F("Q40", "Bookish", "P50", "Anonymous", "Anonymous"),
    F("Q50", "Selfton", "P17", "Q51", "Loopland"),
    F("Q51", "Loopland", "P36", "Q50", "Selfton"),
]
EXTRA_LABELS = {"Q60": "Gammaland"}


@pytest.fixture
def world():
    cb = reason.make_codebooks(K, seed=0)
    ents = {q: Entity(q, lab, lab, True) for q, lab in EXTRA_LABELS.items()}
    labels = reason.LabelIndex(FACTS, ents)
    mem = AssociativeMemory(K, "bipolar")
    ids = reason.build_memory_from_facts(FACTS, mem, cb, source_file="eval/facts_train.jsonl", labels=labels)
    r = reason.Reasoner(mem, cb, labels)
    return cb, labels, mem, ids, r


# --------------------------------------------------------------------------- codes


def test_codebooks_and_key_similarities():
    cb = reason.make_codebooks(K, seed=3)
    assert cb.dim == K and cb.kind == "bipolar"
    assert (cb.entity.name, cb.relation.name, cb.role.name) == ("ucm.entity", "ucm.relation", "ucm.role")
    assert {cb.entity.seed, cb.relation.seed, cb.role.seed} == {3}
    same = hv.similarity(reason.key_code(cb, "Q1", "P17"), reason.key_code(cb, "Q1", "P17"))
    s_shared = hv.similarity(reason.key_code(cb, "Q1", "P17"), reason.key_code(cb, "Q1", "P36"))
    r_shared = hv.similarity(reason.key_code(cb, "Q1", "P17"), reason.key_code(cb, "Q2", "P17"))
    none = hv.similarity(reason.key_code(cb, "Q1", "P17"), reason.key_code(cb, "Q2", "P36"))
    assert float(same) == pytest.approx(1.0)
    assert abs(float(s_shared) - 0.5) < 0.1 and abs(float(r_shared) - 0.5) < 0.1
    # bipolar bundles of two members take the shared tie-break vector where the
    # members disagree, so unrelated keys still agree on ~1/4 of coordinates
    assert abs(float(none) - 0.25) < 0.1
    real = reason.make_codebooks(K, seed=3, kind="real")
    assert abs(float(hv.similarity(reason.key_code(real, "Q1", "P17"), reason.key_code(real, "Q2", "P36")))) < 0.15
    assert abs(float(hv.similarity(reason.key_code(real, "Q1", "P17"), reason.key_code(real, "Q1", "P36"))) - 0.5) < 0.1
    assert torch.equal(reason.value_code(cb, "Q5"), cb.entity.get("Q5"))
    assert torch.equal(reason.value_code(cb, "79"), cb.entity.get("lit:79"))
    assert reason.entity_label("Q9") == "Q9" and reason.entity_label("79") == "lit:79"
    assert reason.entity_label("lit:79") == "lit:79"
    fc = reason.fact_code(cb, "Q1", "P36", "Q2")
    assert torch.equal(fc, hv.fact_code(cb.entity.get("Q1"), cb.relation.get("P36"), cb.entity.get("Q2"), cb.role))
    # independent instances agree exactly (TRAIN / MODEL / REASON share codes)
    cb2 = reason.make_codebooks(K, seed=3)
    assert torch.equal(reason.key_code(cb, "Q1", "P17"), reason.key_code(cb2, "Q1", "P17"))


def test_label_index_lookup_and_order():
    ents = {"Q2": Entity("Q2", "Alpha City", "Alpha City", True)}
    li = reason.LabelIndex(FACTS, ents)
    assert li.label("Q2") == "Alpha City"  # the entity table wins
    assert li.lookup("Alpha City") == ["Q2"] and li.lookup("alpha city") == ["Q2"]
    assert li.lookup("Georgia") == ["Q30", "Q31"]
    assert li.label("lit:1") == "1" and "lit:Anonymous" in li.entities()
    order = li.entities()
    assert order == sorted(order, key=lambda q: (0, int(q[1:])) if q.startswith("Q") else (1, 0))  # QIDs first
    assert li.lookup("Kalo Vesen") == []


def test_read_facts_jsonl(tmp_path):
    p = tmp_path / "facts.jsonl"
    p.write_text("".join(json.dumps(f) + "\n" for f in FACTS[:3]), encoding="utf-8")
    assert reason.read_facts_jsonl(p) == FACTS[:3]


# --------------------------------------------------------------------------- memory build


def test_build_memory_metadata_and_inverse(world):
    cb, labels, mem, ids, r = world
    eid = ids[("Q1", "P36", "Q2")]
    e = mem.get(eid)
    assert e.label == "Alphaland | P36 | Alphaville" and e.kind == "fact" and e.source == "wikidata"
    assert (e.tier, e.licence, e.grade, e.state) == (2, 2, 3, -1)  # B, open, empirical_weak, ungoverned
    assert e.mean == pytest.approx(2.5 / 3.5)
    assert e.source_pointer == {"fact": ["Q1", "P36", "Q2"], "file": "eval/facts_train.jsonl", "line": 0,
                                "inverse_of": None}
    assert torch.equal(e.key, reason.key_code(cb, "Q1", "P36")) and torch.equal(e.value, cb.entity.get("Q2"))
    lit = mem.get(ids[("Q20", "P1086", "1")])
    assert torch.equal(lit.value, cb.entity.get("lit:1")) and lit.label == "Hydrogen | P1086 | 1"
    # symmetric inverse
    orig = ids[("Q1", "P47", "Q5")]
    inv = ids[("Q5", "P47", "Q1")]
    ie = mem.get(inv)
    assert ie.derived_from == [orig] and ie.source_pointer["inverse_of"] == orig
    assert ie.label == "Betaland | P47 | Alphaland"
    assert len(ids) == len(FACTS) + 2 and len(mem) == len(ids)
    # duplicates and triples already in memory are skipped; deterministic ids
    again = reason.build_memory_from_facts(FACTS[:2], mem, cb)
    assert again == {} and len(mem) == len(ids)
    mem2 = AssociativeMemory(K, "bipolar")
    assert reason.build_memory_from_facts(FACTS + FACTS[:1], mem2, cb, labels=labels) == ids
    # retracting the original retracts the inverse (rule 4)
    assert mem.retract(orig) == sorted([orig, inv])
    with pytest.raises(ValueError):
        reason.build_memory_from_facts(FACTS, AssociativeMemory(64, "bipolar"), cb)


# --------------------------------------------------------------------------- parse


def test_every_template_and_composition_parses(world):
    *_, r = world
    for p, tpl in TEMPLATES.items():
        parse = r.parse_template(tpl.format(s="Alphaland"))
        assert parse is not None and parse.relations == [p] and parse.subjects == ["Q1"], tpl
        assert parse.method == "template" and parse.template == tpl and parse.subject_text == "Alphaland"
    for p1, p2, tpl in COMPOSITIONS:
        parse = r.parse_template(tpl.format(s="Ann Example"))
        assert parse is not None and parse.relations == [p1, p2] and parse.subjects == ["Q10"], tpl


def test_longest_template_wins_and_unresolved_subject(world):
    *_, r = world
    # matches P36 ("the country where Alphaville is" as subject) and the P17->P36 composition
    p = r.parse_template("What is the capital of the country where Alphaville is?")
    assert p.relations == ["P17", "P36"] and p.subjects == ["Q2"]
    p = r.parse_template("Where was the author of Bookish born?")
    assert p.relations == ["P50", "P19"]
    # fabricated subject: longest template, no subject
    p = r.parse_template("What is the capital of the country of citizenship of Kalo Vesen?")
    assert p.relations == ["P27", "P36"] and p.subjects == [] and p.subject_text == "Kalo Vesen"
    a = r.answer("Which country is Kalo Vesen in?")
    assert a.abstained and a.text == "unknown" and a.trace["reason"] == "subject_unresolved"
    assert r.parse_template("Tell me a joke.") is None
    a = r.answer("Tell me a joke.")
    assert a.abstained and a.trace["reason"] == "no_parse" and a.trace["parse"]["method"] == "template"


# --------------------------------------------------------------------------- answers


def test_one_hop_answer_and_confidence(world):
    *_, r = world
    a = r.answer("What is the capital of Alphaland?")
    assert not a.abstained and a.text == "Alphaville" and a.answer_ids == ["Q2"]
    assert a.confidence == pytest.approx(2.5 / 3.5, abs=1e-6)
    assert a.trace["decision"] == "answer" and a.trace["reason"] == "ok"
    a = r.answer("What is the atomic number of Hydrogen?")
    assert a.text == "1" and a.answer_ids == ["lit:1"]
    a = r.answer("What does Alphaland share a border with?")
    assert sorted(a.answer_ids) == ["Q5", "Q7"] and sorted(a.answers) == ["Betaland", "Deltaland"]
    a = r.answer("What does Betaland share a border with?")  # through the inverse entry
    assert a.answer_ids == ["Q1"]
    a = r.answer("Which country is Alphaland in?")  # self fact is a valid 1-hop answer
    assert a.answer_ids == ["Q1"]


def test_two_hop_answer(world):
    *_, r = world
    a = r.answer("What is the capital of the country of citizenship of Ann Example?")
    assert a.text == "Alphaville" and not a.abstained
    assert a.confidence == pytest.approx((2.5 / 3.5) ** 2, abs=1e-6)
    hops = a.trace["chains"][0]["hops"]
    assert [(h["hop"], h["subject"], h["relation"]) for h in hops] == [(0, "Q10", "P27"), (1, "Q1", "P36")]
    a = r.answer("On which continent is the country of citizenship of Ann Example?")
    assert a.text == "Northia"


def test_subject_candidates_tried_in_order(world):
    *_, r = world
    a = r.answer("What is the capital of Georgia?")
    assert a.text == "Tbilisi"
    assert [c["subject"] for c in a.trace["chains"]] == ["Q30", "Q31"]
    assert a.trace["chains"][0]["consistent"] is False and a.trace["chains"][1]["consistent"] is True


def test_unknown_when_absent(world):
    *_, r = world
    a = r.answer("What is the currency of Betaland?")
    assert a.abstained and a.text == "unknown" and a.confidence == 0.0
    assert a.trace["reason"] == "below_tau_key" and a.trace["decision"] == "abstain"
    entries = a.trace["chains"][0]["hops"][0]["entries"]
    assert entries and all(e["rejected_by"] == "key_sim" for e in entries)
    # second hop missing: broken chain
    a = r.answer("On which continent is the place where Ann Example was born?")
    assert a.abstained and a.trace["reason"] == "below_tau_key"


def test_unknown_when_belief_too_low(world):
    _cb, _l, mem, ids, r = world
    eid = ids[("Q5", "P36", "Q6")]
    mem.observe(eid, -1)
    mem.observe(eid, -1)  # alpha 2.5, beta 4.0 -> mean 0.385
    a = r.answer("What is the capital of Betaland?")
    assert a.abstained and a.trace["reason"] == "below_belief"
    top = a.trace["chains"][0]["hops"][0]["entries"][0]
    assert top["id"] == eid and top["rejected_by"] == "belief" and top["key_sim"] == pytest.approx(1.0)
    assert top["mean"] == pytest.approx(2.5 / 6.5)


def test_retracted_and_quarantined_entries_not_used(world):
    _cb, _l, mem, ids, r = world
    assert r.answer("What is the currency of Alphaland?").text == "alpha coin"
    mem.retract(ids[("Q1", "P38", "Q4")])
    a = r.answer("What is the currency of Alphaland?")
    assert a.abstained
    assert all(e["id"] != ids[("Q1", "P38", "Q4")] for e in a.trace["chains"][0]["hops"][0]["entries"])
    mem.edit(ids[("Q1", "P30", "Q3")], state="quarantined")
    assert r.answer("Which continent is Alphaland on?").abstained
    # the retracted symmetric original takes its inverse with it
    mem.retract(ids[("Q1", "P47", "Q5")])
    assert r.answer("What does Betaland share a border with?").abstained
    assert r.answer("What does Alphaland share a border with?").answer_ids == ["Q7"]


def test_inconsistent_chains_abstain(world):
    *_, r = world
    # first hop gives a literal, which cannot be followed
    a = r.answer("Where was the author of Bookish born?")
    assert a.abstained and a.trace["reason"] == "chain_inconsistent"
    assert "not an item" in a.trace["chains"][0]["note"]
    # 2-hop answer equal to the subject
    a = r.answer("What is the capital of the country where Selfton is?")
    assert a.abstained and a.trace["reason"] == "chain_inconsistent"
    assert "question subject" in a.trace["chains"][0]["note"]


def test_edit_is_visible_immediately(world):
    cb, _l, mem, ids, r = world
    q = "What is the capital of Alphaland?"
    assert r.answer(q).text == "Alphaville"
    eid = r.edit_fact("Q1", "P36", "Q2", "Q6")
    assert eid == ids[("Q1", "P36", "Q2")]
    a = r.answer(q)  # same reasoner, same memory object, no rebuild
    assert a.text == "Betatown" and a.answer_ids == ["Q6"]
    e = mem.get(eid)
    assert e.source == "user-edit" and e.tier == 1 and e.licence == 1 and e.version == 1
    assert e.source_pointer["fact"] == ["Q1", "P36", "Q6"]
    assert e.source_pointer["edited_from"] == [["Q1", "P36", "Q2"]]
    assert a.trace["chains"][0]["hops"][0]["entries"][0]["source"] == "user-edit"
    assert r.find_entries("Q1", "P36", "Q6") == [eid] and r.find_entries("Q1", "P36", "Q2") == []
    # edit to an entity unknown to the label index
    r.edit_fact("Q1", "P36", "Q6", "Q99")
    assert r.answer(q).answer_ids == ["Q99"]
    with pytest.raises(KeyError):
        r.edit_fact("Q1", "P36", "Q2", "Q6")


def test_symmetric_edit_moves_the_inverse(world):
    *_, r = world
    r.edit_fact("Q1", "P47", "Q5", "Q60")
    assert sorted(r.answer("What does Alphaland share a border with?").answer_ids) == ["Q60", "Q7"]
    assert r.answer("What does Gammaland share a border with?").answer_ids == ["Q1"]
    assert r.answer("What does Betaland share a border with?").abstained


def test_trace_fields_and_json(world):
    *_, r = world
    for q in ("What is the capital of the country of citizenship of Ann Example?",
              "What is the currency of Betaland?", "Which country is Kalo Vesen in?", "No template here"):
        a = r.answer(q)
        t = json.loads(json.dumps(a.trace))
        assert set(t) >= {"question", "parse", "thresholds", "chains", "decision", "reason"}
        assert set(t["parse"]) == {"method", "subjects", "subject_text", "relations", "scores", "template",
                                   "checks", "confident"}
        th = t["thresholds"]
        assert set(th) == {"tau_key", "tau_value", "belief_threshold", "tau_parse", "tau_parse_relation",
                           "tau_parse_margin"}
        assert (th["tau_key"], th["tau_value"], th["belief_threshold"]) == (0.8, 0.8, 0.6)
        assert th["tau_parse"] == pytest.approx(reason.parse_noise_ceiling(len(r._entity_labels), K))
        assert th["tau_parse_margin"] == pytest.approx(2.0 / K ** 0.5)
        assert "answer_subject" in t
        assert t["decision"] in ("answer", "abstain")
        for chain in t["chains"]:
            assert set(chain) >= {"subject", "consistent", "note", "hops"}
            for hop in chain["hops"]:
                assert set(hop) >= {"hop", "subject", "subject_label", "relation", "entries", "accepted"}
                for e in hop["entries"]:
                    assert set(e) >= {"id", "label", "source", "tier", "mean", "key_sim", "value", "value_label",
                                      "value_sim", "accepted", "rejected_by"}
                    assert e["tier"] in ("A", "B", "C") and e["rejected_by"] in ("", "key_sim", "value_sim", "belief")
    a = r.answer("What is the capital of the country of citizenship of Ann Example?")
    e0 = a.trace["chains"][0]["hops"][0]["entries"][0]
    assert e0["label"] == "Ann Example | P27 | Alphaland" and e0["source"] == "wikidata" and e0["tier"] == "B"
    assert e0["value"] == "Q1" and e0["value_label"] == "Alphaland" and e0["accepted"]
    assert e0["value_sim"] == pytest.approx(1.0) and e0["mean"] == pytest.approx(2.5 / 3.5)
    assert e0["source_pointer"]["fact"] == ["Q10", "P27", "Q1"]
    assert a.trace["chains"][0]["hops"][1]["accepted"] == ["Q2"]


def test_deterministic(world):
    *_, r = world
    cb, labels, mem, ids, _ = world
    mem2 = AssociativeMemory(K, "bipolar")
    reason.build_memory_from_facts(FACTS, mem2, cb, source_file="eval/facts_train.jsonl", labels=labels)
    r2 = reason.Reasoner(mem2, cb, labels)
    for q in ("What does Alphaland share a border with?", "What is the capital of Georgia?"):
        assert json.dumps(r.answer(q).trace, sort_keys=True) == json.dumps(r2.answer(q).trace, sort_keys=True)


# --------------------------------------------------------------------------- learned parse


class FakeBindingModel:
    """Stand-in for ``UnifiedModel.parse_codes``: exact (optionally noisy)
    codebook vectors for known questions, random codes otherwise."""

    def __init__(self, cb, table, noise=0.0):
        self.cb, self.table, self.noise = cb, table, noise
        self.calls = []

    def parse_codes(self, texts, memory=None, max_bytes=256):
        self.calls.append((list(texts), memory))
        out = {k: [] for k in ("s", "r1", "r2", "o")}
        g = torch.Generator().manual_seed(7)
        for t in texts:
            if t in self.table:
                s, rels = self.table[t]
                rels = list(rels) + [reason.NO_RELATION] * (2 - len(rels))
                vecs = {"s": self.cb.entity.get(s), "r1": self.cb.relation.get(rels[0]),
                        "r2": self.cb.relation.get(rels[1]), "o": torch.zeros(K)}
            else:
                vecs = {k: torch.randn(K, generator=g) for k in out}
            for k in out:
                out[k].append(vecs[k] + self.noise * torch.randn(K, generator=g))
        return {k: torch.stack(v) for k, v in out.items()}


def test_learned_parse_with_fake_binding_head(world):
    cb, labels, mem, _ids, _ = world
    q1 = "What is the capital of Alphaland?"
    q2 = "What is the capital of the country of citizenship of Ann Example?"
    fake = FakeBindingModel(cb, {q1: ("Q1", ["P36"]), q2: ("Q10", ["P27", "P36"]),
                                 "nothing": ("Q1", [])}, noise=0.5)
    r = reason.Reasoner(mem, cb, labels, model=fake, bank="BANK")
    p = r.parse_learned(q1)
    assert p.method == "learned" and p.subjects == ["Q1"] and p.relations == ["P36"]
    assert p.subject_text == "Alphaland" and set(p.scores) == {"s", "r1", "r2"}
    assert p.scores["r2"] > 0.5  # cleaned up to NONE, which ends the chain
    assert fake.calls[-1] == ([q1], "BANK")
    a = r.answer(q1, parse="learned")
    assert a.text == "Alphaville" and a.trace["parse"]["method"] == "learned"
    assert r.answer(q2, parse="learned").text == "Alphaville"
    a = r.answer("nothing", parse="learned")
    assert a.abstained and a.trace["reason"] == "no_parse"
    # random codes clean up below tau_parse -> refused by the parse gate
    a = r.answer("unseen question", parse="learned")
    assert a.abstained and a.trace["reason"] == "below_tau_parse"
    assert not a.trace["parse"]["confident"] and not a.trace["parse"]["checks"]["s"]["accepted"]
    with pytest.raises(RuntimeError):
        reason.Reasoner(mem, cb, labels).parse_learned(q1)
    with pytest.raises(ValueError):
        r.answer(q1, parse="other")


class WrongSubjectModel:
    """``parse_codes`` whose subject slot is a weak, noise-level code of a
    WRONG entity (cosine about ``strength`` with it), with exact relation
    codes: the situation of a learned parse after a short training run."""

    def __init__(self, cb, wrong, rels, strength=0.21, seed=3):
        self.cb, self.wrong, self.rels, self.strength, self.seed = cb, wrong, list(rels), strength, seed

    def parse_codes(self, texts, memory=None, max_bytes=256):
        g = torch.Generator().manual_seed(self.seed)
        out = {k: [] for k in ("s", "r1", "r2", "o")}
        rels = self.rels + [reason.NO_RELATION] * (2 - len(self.rels))
        dim = self.cb.dim
        for _t in texts:
            e = self.cb.entity.get(self.wrong).float()
            noise = torch.randn(dim, generator=g)
            noise = noise - (noise @ e) / dim * e
            a = self.strength
            s = a * e / dim ** 0.5 + (1 - a * a) ** 0.5 * noise / noise.norm()
            out["s"].append(s)
            out["r1"].append(self.cb.relation.get(rels[0]))
            out["r2"].append(self.cb.relation.get(rels[1]))
            out["o"].append(torch.zeros(dim))
        return {k: torch.stack(v) for k, v in out.items()}


K_SMOKE = 512


@pytest.fixture(scope="module")
def smoke_like_world():
    """The fact set of ``world`` inside a smoke-sized code space: K = 512 and
    about 5000 entities, where the best cosine of a random code is ~0.18."""
    cb = reason.make_codebooks(K_SMOKE, seed=0)
    ents = {q: Entity(q, lab, lab, True) for q, lab in EXTRA_LABELS.items()}
    ents.update({f"Q{900000 + i}": Entity(f"Q{900000 + i}", f"Filler {i}", f"Filler {i}", True)
                 for i in range(5000)})
    labels = reason.LabelIndex(FACTS, ents)
    mem = AssociativeMemory(K_SMOKE, "bipolar")
    reason.build_memory_from_facts(FACTS, mem, cb, source_file="eval/facts_train.jsonl", labels=labels)
    return cb, labels, mem


def test_wrongly_parsed_subject_is_refused_even_with_an_answer_in_memory(smoke_like_world):
    """F1 (reason_eval): a subject slot at noise level that happens to clean
    up to an entity with a stored answer must not be answered (the smoke run
    answered "What kind of thing is Japan?" from Hordaland at cosine 0.21)."""
    cb, labels, mem = smoke_like_world
    q = "What is the capital of Alphaland?"            # true subject Q1, memory also knows Betaland's capital
    model = WrongSubjectModel(cb, "Q5", ["P36"], strength=0.25)
    r = reason.Reasoner(mem, cb, labels, model=model)
    assert len(r._entity_labels) > 5000
    p = r.parse_learned(q)
    sc = p.checks["s"]
    assert sc["label"] == "Q5" and 0.2 <= sc["sim"] < r.tau_parse_entity   # top-1 is the wrong entity
    assert r.tau_parse_entity == pytest.approx(reason.parse_noise_ceiling(len(r._entity_labels), K_SMOKE))
    assert r.answer_parse(reason.Parse(["Q5"], "Betaland", ["P36"], "template"), q).text == "Betatown"
    a = r.answer(q, parse="learned")
    assert a.abstained and a.text == "unknown" and a.confidence == 0.0
    assert a.trace["reason"] == "below_tau_parse" and a.trace["chains"] == []
    checks = a.trace["parse"]["checks"]
    assert checks["s"]["rejected_by"] == "tau_parse" and checks["r1"]["accepted"]
    assert checks["s"]["sim"] == pytest.approx(sc["sim"]) and "second_sim" in checks["s"] and "margin" in checks["s"]
    assert a.trace["parse"]["scores"]["s"] == pytest.approx(sc["sim"])
    # a margin gate alone also refuses: a subject that is not clearly better than the runner-up
    r2 = reason.Reasoner(mem, cb, labels, model=model,
                         config=reason.ReasonerConfig(tau_parse=0.1, tau_parse_margin=0.5))
    a2 = r2.answer(q, parse="learned")
    assert a2.abstained and a2.trace["parse"]["checks"]["s"]["rejected_by"] == "margin"


def test_unconfident_relation_slot_is_refused(world):
    """F1 (reason_eval): a confident subject with a noise-level second
    relation slot is not silently answered as a 1-hop question."""
    cb, labels, mem, _ids, _ = world

    class Model:
        def parse_codes(self, texts, memory=None, max_bytes=256):
            g = torch.Generator().manual_seed(0)
            return {"s": cb.entity.get("Q10")[None].float(), "r1": cb.relation.get("P27")[None].float(),
                    "r2": torch.randn(1, K, generator=g), "o": torch.zeros(1, K)}

    r = reason.Reasoner(mem, cb, labels, model=Model())
    a = r.answer("What is the capital of the country of citizenship of Ann Example?", parse="learned")
    assert a.abstained and a.trace["reason"] == "below_tau_parse"
    assert a.trace["parse"]["checks"]["r2"]["rejected_by"] in ("tau_parse", "margin")


def test_learned_confidence_includes_parse_similarity(world):
    """F1 (reason_eval): the parse similarity enters the confidence."""
    cb, labels, mem, _ids, _ = world
    q1 = "What is the capital of Alphaland?"
    fake = FakeBindingModel(cb, {q1: ("Q1", ["P36"])}, noise=0.5)
    r = reason.Reasoner(mem, cb, labels, model=fake)
    a = r.answer(q1, parse="learned")
    assert a.text == "Alphaville" and a.trace["answer_subject"] == "Q1"
    ps = min(a.trace["parse"]["scores"]["s"], a.trace["parse"]["scores"]["r1"])
    assert ps < 0.95
    assert a.confidence == pytest.approx(2.5 / 3.5 * ps, rel=1e-5)
    t = r.answer(q1, parse="template")
    assert t.confidence == pytest.approx(2.5 / 3.5, rel=1e-5) and t.trace["answer_subject"] == "Q1"


def test_calibrate_parse_thresholds_bounds_false_accepts(world):
    """F1 (reason_eval): thresholds from the impostor distribution on train
    questions keep wrongly parsed slots out and correct ones in."""
    cb, labels, mem, _ids, _ = world
    good = {f"good {i}": (s, rels) for i, (s, rels) in enumerate(
        [("Q1", ["P36"]), ("Q5", ["P36"]), ("Q10", ["P27", "P36"]), ("Q2", ["P17"]), ("Q1", ["P30"])] * 8)}
    examples = [(q, s, rels) for q, (s, rels) in good.items()]
    r = reason.Reasoner(mem, cb, labels, model=FakeBindingModel(cb, good, noise=0.5))
    cal = reason.calibrate_parse_thresholds(r, examples, far=0.05)
    assert cal["n"] == len(examples) and cal["entity"]["n"] == len(examples)
    assert cal["entity"]["top1_rate"] == 1.0 and cal["entity"]["accept_rate"] == 1.0
    assert cal["entity"]["false_accept_rate"] == 0.0
    assert cal["tau_parse"] >= cal["noise_ceiling"]["entity"] and cal["tau_parse"] >= cal["entity"]["impostor_quantile"]
    assert cal["entity"]["positive_median"] > cal["tau_parse"] > cal["entity"]["impostor_median"]
    json.dumps(cal)
    # a model whose subject slot is noise-level (always a wrong entity) is refused at the calibrated thresholds
    wrong = WrongSubjectModel(cb, "Q5", ["P36"], strength=0.21)
    rw = reason.Reasoner(mem, cb, labels, model=wrong)
    cal_w = reason.calibrate_parse_thresholds(rw, [("What is the capital of Alphaland?", "Q1", ["P36"])] * 20,
                                              far=0.05)
    assert cal_w["entity"]["top1_rate"] == 0.0 and cal_w["entity"]["false_accept_rate"] == 0.0
    rc = reason.Reasoner(mem, cb, labels, model=wrong, config=reason.calibrated_config(None, cal_w))
    assert rc.tau_parse_entity == pytest.approx(cal_w["tau_parse"])
    a = rc.answer("What is the capital of Alphaland?", parse="learned")
    assert a.abstained and a.trace["thresholds"]["tau_parse"] == pytest.approx(cal_w["tau_parse"])
