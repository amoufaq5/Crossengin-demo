"""Tests for ucm.hv: hypervector algebra laws, codebooks, bit form, fact decoding.

Each test names one behaviour and is written so that breaking that behaviour
(e.g. bind -> sum, permute ignoring k, random tie-break) makes it fail.
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import torch

from ucm import hv

DIM = 4096


@pytest.fixture
def cb():
    return hv.Codebook("items", DIM, seed=7)


def test_codebook_determinism_across_instances(cb):
    other = hv.Codebook("items", DIM, seed=7)
    labels = [f"x{i}" for i in range(20)]
    # different request order must not change the vectors
    a = cb.get_many(labels)
    b = other.get_many(list(reversed(labels))).flip(0)
    assert torch.equal(a, b)
    assert cb.labels() == labels


def test_codebook_parameters_change_vectors(cb):
    base = cb.get("x")
    for variant in (hv.Codebook("items", DIM, seed=8), hv.Codebook("other", DIM, seed=7),
                    hv.Codebook("items", DIM, seed=7, version=1)):
        assert abs(float(hv.similarity(base, variant.get("x")))) < 0.1
    assert abs(float(hv.similarity(cb.get("x"), cb.get("y")))) < 0.1


def test_codebook_get_returns_copy(cb):
    v = cb.get("z")
    v.mul_(0)
    assert bool((cb.get("z").abs() == 1).all())


def test_codebook_seed_unambiguous_with_separator_characters():
    # S1-HVMEM-6: with the old f"{name}|{seed}|{version}|{label}" seed text
    # these two different (name, seed, version, label) tuples hashed the same
    # string and returned identical vectors.
    a = hv.Codebook("ent", 512).get("x|1|0|y")
    b = hv.Codebook("ent|0|0|x", 512, seed=1).get("y")
    assert not torch.equal(a, b)
    assert abs(float(hv.similarity(a, b))) < 0.25
    # the same holds for JSON-looking labels and names
    c = hv.Codebook('ent",0,0,"x', 512).get("y")
    d = hv.Codebook("ent", 512).get('x",0,0,"y')
    assert not torch.equal(c, d)
    assert hv.CODEBOOK_FORMAT >= 2
    text = hv.codebook_seed_text("ent", 1, 0, "x|y")
    assert json.loads(text) == ["ucm.hv.codebook", hv.CODEBOOK_FORMAT, "ent", 1, 0, "x|y"]
    expect = hv._random_vector(hv._seed_from(text), 512, "bipolar")
    assert torch.equal(hv.Codebook("ent", 512, seed=1).get("x|y"), expect)


def _vector_digest_script() -> str:
    return (
        "import hashlib, sys\n"
        "from ucm import hv\n"
        "v = hv.Codebook('items', 512, seed=3, version=2).get('alpha')\n"
        "print(hashlib.sha256(v.numpy().tobytes()).hexdigest())\n"
    )


def test_codebook_determinism_across_processes():
    here = hashlib.sha256(hv.Codebook("items", 512, seed=3, version=2).get("alpha").numpy().tobytes()).hexdigest()
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run([sys.executable, "-c", _vector_digest_script()], cwd=root,
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == here


def test_codebook_kinds():
    bip = hv.Codebook("k", DIM, kind="bipolar").get("a")
    assert set(bip.unique().tolist()) == {-1.0, 1.0}
    real = hv.Codebook("k", DIM, kind="real").get("a")
    assert abs(float(real.norm()) - 1.0) < 0.05
    assert len(real.unique()) > DIM // 2
    with pytest.raises(ValueError):
        hv.Codebook("k", DIM, kind="ternary")


def test_bind_self_inverse_and_dissimilar(cb):
    a, b = cb.get("a"), cb.get("b")
    ab = hv.bind(a, b)
    assert torch.equal(hv.bind(ab, b), a)
    assert torch.equal(hv.unbind(ab, b), a)
    assert torch.equal(hv.bind(a, b), hv.bind(b, a))
    assert abs(float(hv.similarity(ab, a))) < 0.1
    assert abs(float(hv.similarity(ab, b))) < 0.1


def test_bind_preserves_similarity(cb):
    # binding both sides with the same key keeps their similarity
    a = cb.get("a")
    noisy = a.clone()
    noisy[: DIM // 4] *= -1
    key = cb.get("key")
    before = float(hv.similarity(a, noisy))
    after = float(hv.similarity(hv.bind(a, key), hv.bind(noisy, key)))
    assert before == pytest.approx(0.5, abs=1e-6)
    assert after == pytest.approx(before, abs=1e-6)


def test_bundle_similar_to_members(cb):
    members = cb.get_many([f"m{i}" for i in range(5)])
    s = hv.bundle(members)
    assert set(s.unique().tolist()) == {-1.0, 1.0}
    for m in members:
        assert float(hv.similarity(s, m)) > 0.25          # expected 0.375 for 5 members
    assert abs(float(hv.similarity(s, cb.get("outsider")))) < 0.1


def test_bundle_weights_shift_similarity(cb):
    members = cb.get_many(["p", "q", "r"])
    s = hv.bundle(members, weights=[3.0, 1.0, 1.0])
    # weight 3 beats 1+1 everywhere, so the bundle equals the heavy member
    assert torch.equal(s, members[0])
    real = hv.bundle(members, weights=[2.0, 1.0, 0.5], kind="real")
    assert torch.allclose(real, 2 * members[0] + members[1] + 0.5 * members[2])


def test_bundle_tie_break_is_fixed_vector(cb):
    a = cb.get("a")
    tied = hv.bundle(torch.stack([a, -a]))
    assert torch.equal(tied, hv.tiebreak_vector(DIM))
    assert torch.equal(tied, hv.bundle(torch.stack([cb.get("b"), -cb.get("b")])))
    # tie-break vector itself is a deterministic bipolar vector, not a member
    assert set(tied.unique().tolist()) == {-1.0, 1.0}
    assert abs(float(hv.similarity(tied, a))) < 0.1


def test_permute_invertible_and_decorrelating(cb):
    v = cb.get("v")
    for k in (1, 5, -3, 100):
        p = hv.permute(v, k)
        assert torch.equal(hv.permute(p, -k), v)
        assert abs(float(hv.similarity(p, v))) < 0.1
    assert torch.equal(hv.permute(v, DIM), v)
    assert torch.equal(hv.permute(v, 1)[1:], v[:-1])


def test_similarity_batched(cb):
    a = cb.get_many(["a", "b", "c"])
    sims = hv.similarity(a, a)
    assert sims.shape == (3,)
    assert torch.allclose(sims, torch.ones(3))
    assert float(hv.similarity(a[0], -a[0])) == pytest.approx(-1.0)
    assert hv.similarity(a, a[0]).shape == (3,)
    mat = hv.similarity_matrix(a, a)
    assert mat.shape == (3, 3)
    assert torch.allclose(mat.diagonal(), torch.ones(3))
    assert float(mat[0, 1]) == pytest.approx(float(hv.similarity(a[0], a[1])), abs=1e-6)


def test_cleanup_finds_nearest(cb):
    items = cb.get_many([f"i{n}" for n in range(200)])
    q = items[42].clone()
    q[: DIM // 3] *= -1        # 1/3 of the bits flipped -> cosine 1/3
    idx, score = hv.cleanup(q, items, k=3)
    assert int(idx[0]) == 42
    assert float(score[0]) == pytest.approx(1 / 3, abs=1e-3)
    assert bool((score[:-1] >= score[1:]).all())
    batch_idx, batch_score = hv.cleanup(items[[3, 7]], items, k=1)
    assert batch_idx.flatten().tolist() == [3, 7]
    assert batch_score.shape == (2, 1)


@pytest.mark.parametrize("dim", [1024, 1001])
def test_bits_round_trip_and_cosine_consistency(dim):
    cbd = hv.Codebook("bits", dim, seed=1)
    vs = cbd.get_many([f"b{i}" for i in range(10)])
    bits = hv.to_bits(vs)
    assert bits.dtype == np.uint8 and bits.shape == (10, (dim + 7) // 8)
    assert torch.equal(hv.from_bits(bits, dim), vs)
    cos = hv.similarity_matrix(vs, vs).numpy()
    for i in range(10):
        ham = hv.hamming_similarity(bits[i], bits, dim=dim)
        assert np.allclose(ham, cos[i], atol=1e-6)
        dist = hv.hamming_distance(bits[i], bits)
        assert np.array_equal(dist, np.round((1 - cos[i]) * dim / 2).astype(np.int64))
    assert hv.hamming_distance(bits[0], bits[0]) == 0


def test_hamming_similarity_default_dim():
    # S1-HVMEM-7: the default dim (8 * n_bytes) is exact when dim % 8 == 0,
    # which is how edge devices call it (no dim argument).
    dim = 1024
    cbd = hv.Codebook("bits", dim, seed=4)
    vs = cbd.get_many([f"d{i}" for i in range(10)])
    bits = hv.to_bits(vs)
    cos = hv.similarity_matrix(vs, vs).numpy()
    for i in range(10):
        assert np.allclose(hv.hamming_similarity(bits[i], bits), cos[i], atol=1e-6)
    assert float(hv.hamming_similarity(bits[0], bits[0])) == 1.0
    assert float(hv.hamming_similarity(bits[0], ~bits[0])) == -1.0


def test_fact_decode_accuracy():
    items = hv.Codebook("entities", DIM, seed=11)
    rels = hv.Codebook("relations", DIM, seed=12)
    roles = hv.Codebook("roles", DIM, seed=13)
    labels = [f"e{i}" for i in range(1000)]
    item_matrix = items.get_many(labels)
    rel_matrix = rels.get_many([f"r{i}" for i in range(20)])
    rng = np.random.default_rng(0)
    correct = 0
    wrong_roles_correct = 0
    other_roles = hv.Codebook("roles", DIM, seed=99)
    for _ in range(200):
        s, o = rng.integers(0, 1000, size=2)
        r = rng.integers(0, 20)
        fact = hv.fact_code(item_matrix[s], rel_matrix[r], item_matrix[o], roles)
        idx, score = hv.query_object(fact, item_matrix[s], rel_matrix[r], roles, candidates=item_matrix)
        correct += int(idx == o)
        widx, _ = hv.query_object(fact, item_matrix[s], rel_matrix[r], other_roles, candidates=item_matrix)
        wrong_roles_correct += int(widx == o)
    assert correct / 200 >= 0.95
    # decoding depends on the role vectors: the wrong role codebook is at chance
    assert wrong_roles_correct / 200 < 0.05


def test_fact_code_contains_bound_parts():
    items = hv.Codebook("entities", DIM, seed=1)
    roles = hv.Codebook("roles", DIM, seed=2)
    s, r, o = items.get("s"), items.get("r"), items.get("o")
    fact = hv.fact_code(s, r, o, roles)
    for role, part in (("subject", s), ("relation", r), ("object", o)):
        assert float(hv.similarity(fact, hv.bind(roles.get(role), part))) == pytest.approx(0.5, abs=0.05)
    est = hv.query_object(fact, s, r, roles)
    assert est.shape == (DIM,)
    assert float(hv.similarity(est, o)) > 0.4
