"""Hypervector (HDC / VSA) algebra on torch tensors.

This module is the shared code of the unified network: every symbol (entity,
relation, role, predicate) is a high-dimensional vector, and structure is
built with three operations:

* ``bind``    -- elementwise product; associates two vectors into one that is
                 dissimilar to both. Self-inverse for bipolar (+1/-1) vectors.
* ``bundle``  -- (weighted) superposition; the result stays similar to every
                 member, so a bundle behaves like a set.
* ``permute`` -- cyclic shift; encodes order / position and is invertible.

Two vector kinds are supported:

* ``"bipolar"`` -- entries in {-1.0, +1.0} (MAP-B). Storage form is one bit per
  dimension (``to_bits`` / ``from_bits``), and cosine similarity equals
  ``1 - 2 * hamming / dim``.
* ``"real"``    -- i.i.d. Gaussian entries scaled by ``1/sqrt(dim)`` so the
  expected L2 norm is 1 (MAP-C). Binding by elementwise product is only
  approximately invertible for this kind.

Units: vectors are float32 tensors of length ``dim`` (dimensionless).
Similarities are cosines in [-1, 1]. All randomness is derived from SHA-256
of explicit strings, so results are identical across runs and processes.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from typing import Iterable, Sequence

import numpy as np
import torch

KINDS = ("bipolar", "real")

# Fixed seed string for the bundle tie-break vector. Changing it changes every
# bipolar bundle with an even number of members, so it is a constant.
_TIEBREAK_SEED = "ucm.hv|bundle-tiebreak|v1"

# Format of the Codebook seed text. Format 1 joined the fields with "|" and no
# escaping, so labels containing "|" could collide with another namespace or
# version. Format 2 JSON-encodes the fields (see ``codebook_seed_text``).
# Bumping it changes every codebook vector: memories holding codes of an
# older format must be re-encoded (``AssociativeMemory.reencode``).
CODEBOOK_FORMAT = 2


def codebook_seed_text(name: str, seed: int, version: int, label: str) -> str:
    """Return the unambiguous text hashed to seed one codebook vector.

    The fields are JSON-encoded as one array together with ``CODEBOOK_FORMAT``,
    so no choice of name or label can make two different (name, seed,
    version, label) tuples produce the same text.
    """
    return json.dumps(["ucm.hv.codebook", CODEBOOK_FORMAT, name, int(seed), int(version), label],
                      ensure_ascii=False, separators=(",", ":"))


def _seed_from(text: str) -> int:
    """Return a 64-bit integer seed taken from the SHA-256 digest of ``text``.

    The digest is stable across Python processes (unlike ``hash()``), so the
    same text always yields the same seed.
    """
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "little")


def _random_vector(seed: int, dim: int, kind: str) -> torch.Tensor:
    """Draw one deterministic vector of length ``dim`` from integer ``seed``.

    bipolar: uniform {-1, +1}; real: N(0, 1/dim) per entry (expected norm 1).
    Uses numpy's PCG64 generator so the stream depends only on the seed.
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    rng = np.random.Generator(np.random.PCG64(seed))
    if kind == "bipolar":
        bits = rng.integers(0, 2, size=dim, dtype=np.int8)
        arr = bits.astype(np.float32) * 2.0 - 1.0
    else:
        arr = (rng.standard_normal(dim) / np.sqrt(dim)).astype(np.float32)
    return torch.from_numpy(arr)


class Codebook:
    """A named, versioned map from labels to deterministic hypervectors.

    The vector for ``label`` is drawn from a generator seeded with the
    SHA-256 of ``codebook_seed_text(name, seed, version, label)`` (a JSON
    array, so names and labels may contain any character without colliding;
    format ``CODEBOOK_FORMAT``), so two Codebook instances
    built with the same (name, dim, seed, kind, version) agree exactly, in
    this process or any other. Bumping ``version`` re-draws every vector
    (used when a code layout changes and stored entries must be re-encoded).
    """

    def __init__(self, name: str, dim: int, seed: int = 0, kind: str = "bipolar", version: int = 0):
        """Create an empty codebook; vectors are generated lazily on ``get``.

        name: namespace string; dim: vector length (> 0); seed: integer seed;
        kind: "bipolar" or "real"; version: integer code version.
        """
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
        if dim <= 0:
            raise ValueError("dim must be positive")
        self.name = name
        self.dim = int(dim)
        self.seed = int(seed)
        self.kind = kind
        self.version = int(version)
        self._vectors: dict[str, torch.Tensor] = {}

    def get(self, label: str) -> torch.Tensor:
        """Return the (cached) vector for ``label``, shape ``(dim,)``, float32.

        The returned tensor is a copy, so callers may modify it freely.
        """
        vec = self._vectors.get(label)
        if vec is None:
            seed = _seed_from(codebook_seed_text(self.name, self.seed, self.version, label))
            vec = _random_vector(seed, self.dim, self.kind)
            self._vectors[label] = vec
        return vec.clone()

    def get_many(self, labels: Iterable[str]) -> torch.Tensor:
        """Return the vectors for ``labels`` stacked into shape ``(n, dim)``."""
        labels = list(labels)
        if not labels:
            return torch.zeros(0, self.dim)
        return torch.stack([self.get(lbl) for lbl in labels])

    def labels(self) -> list[str]:
        """Return the labels generated so far, in first-request order."""
        return list(self._vectors.keys())

    def __len__(self) -> int:
        """Number of labels generated so far."""
        return len(self._vectors)

    def __contains__(self, label: object) -> bool:
        """True when ``label`` has already been generated."""
        return label in self._vectors

    def __repr__(self) -> str:
        return (f"Codebook(name={self.name!r}, dim={self.dim}, seed={self.seed}, "
                f"kind={self.kind!r}, version={self.version}, size={len(self)})")


# ---- core algebra -----------------------------------------------------------

def bind(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    """Bind two vectors by elementwise product (broadcasting over leading dims).

    For bipolar vectors ``bind(bind(a, b), b) == a`` exactly.
    """
    return a * b


def unbind(bound: torch.Tensor, key: torch.Tensor) -> torch.Tensor:
    """Undo ``bind(x, key)`` and return an estimate of ``x``.

    Implemented as an elementwise product with ``key``: exact for bipolar
    keys (key * key == 1); an approximate inverse for real keys, whose output
    is correlated with ``x`` but not equal to it.
    """
    return bound * key


@lru_cache(maxsize=32)
def _tiebreak(dim: int) -> torch.Tensor:
    """Deterministic bipolar vector used to break zero ties in bipolar bundles."""
    return _random_vector(_seed_from(f"{_TIEBREAK_SEED}|{dim}"), dim, "bipolar")


def tiebreak_vector(dim: int) -> torch.Tensor:
    """Return (a copy of) the fixed tie-break vector for length ``dim``."""
    return _tiebreak(int(dim)).clone()


def bundle(vectors: Sequence[torch.Tensor] | torch.Tensor,
           weights: Sequence[float] | torch.Tensor | None = None,
           kind: str = "bipolar") -> torch.Tensor:
    """Superpose vectors into one vector similar to every member.

    vectors: tensor ``(n, dim)`` or a sequence of ``(dim,)`` tensors.
    weights: optional per-vector weights (default all 1.0).
    kind "real": returns the weighted sum unchanged.
    kind "bipolar": returns ``sign(weighted sum)``; coordinates where the sum
    is exactly 0 take the value of a fixed tie-break vector, so the result is
    always strictly bipolar and deterministic.
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    stack = vectors if isinstance(vectors, torch.Tensor) else torch.stack(list(vectors))
    if stack.dim() != 2 or stack.shape[0] == 0:
        raise ValueError("bundle needs a non-empty (n, dim) collection")
    stack = stack.to(torch.float32)
    if weights is None:
        total = stack.sum(dim=0)
    else:
        w = torch.as_tensor(weights, dtype=torch.float32)
        if w.shape != (stack.shape[0],):
            raise ValueError("weights must have one entry per vector")
        total = (w[:, None] * stack).sum(dim=0)
    if kind == "real":
        return total
    out = torch.sign(total)
    zero = out == 0
    if bool(zero.any()):
        out = torch.where(zero, _tiebreak(stack.shape[1]), out)
    return out


def permute(v: torch.Tensor, k: int = 1) -> torch.Tensor:
    """Cyclically shift the last dimension of ``v`` by ``k`` places.

    ``permute(permute(v, k), -k) == v``. Permutation preserves norms and
    makes ``v`` nearly orthogonal to its shifted copies (for k != 0 mod dim).
    """
    return torch.roll(v, shifts=int(k), dims=-1)


def similarity(a: torch.Tensor, b: torch.Tensor, eps: float = 1e-8) -> torch.Tensor:
    """Cosine similarity along the last dimension, broadcasting leading dims.

    Two ``(dim,)`` inputs give a 0-d tensor; ``(n, dim)`` and ``(n, dim)`` give
    ``(n,)``; ``(n, dim)`` and ``(dim,)`` give ``(n,)``. Range [-1, 1].
    """
    a = a.to(torch.float32)
    b = b.to(torch.float32)
    return torch.nn.functional.cosine_similarity(a, b, dim=-1, eps=eps)


def similarity_matrix(a: torch.Tensor, b: torch.Tensor, eps: float = 1e-8) -> torch.Tensor:
    """All-pairs cosine similarity: ``(n, dim)`` x ``(m, dim)`` -> ``(n, m)``."""
    a = a.to(torch.float32)
    b = b.to(torch.float32)
    an = a / a.norm(dim=-1, keepdim=True).clamp_min(eps)
    bn = b / b.norm(dim=-1, keepdim=True).clamp_min(eps)
    return an @ bn.T


def cleanup(query: torch.Tensor, matrix: torch.Tensor, k: int = 1) -> tuple[torch.Tensor, torch.Tensor]:
    """Find the ``k`` rows of ``matrix`` most cosine-similar to ``query``.

    query: ``(dim,)`` or ``(q, dim)``; matrix: ``(m, dim)``.
    Returns ``(indices, scores)``: shape ``(k,)`` for a 1-D query, else
    ``(q, k)``; scores are cosines in descending order.
    """
    single = query.dim() == 1
    q = query[None, :] if single else query
    k = min(int(k), matrix.shape[0])
    scores = similarity_matrix(q, matrix)
    top_scores, top_idx = torch.topk(scores, k, dim=-1)
    if single:
        return top_idx[0], top_scores[0]
    return top_idx, top_scores


# ---- bit form (storage and edge devices) -----------------------------------

def to_bits(v: torch.Tensor | np.ndarray) -> np.ndarray:
    """Pack a bipolar vector (or ``(n, dim)`` batch) into uint8 bits.

    +1 maps to bit 1, -1 (any value <= 0) to bit 0. Output shape is
    ``(..., ceil(dim / 8))``; padding bits are 0.
    """
    arr = v.detach().cpu().numpy() if isinstance(v, torch.Tensor) else np.asarray(v)
    return np.packbits((arr > 0).astype(np.uint8), axis=-1)


def from_bits(bits: np.ndarray, dim: int) -> torch.Tensor:
    """Unpack ``to_bits`` output back to a float32 bipolar tensor of length ``dim``."""
    unpacked = np.unpackbits(np.asarray(bits, dtype=np.uint8), axis=-1, count=int(dim))
    return torch.from_numpy(unpacked.astype(np.float32) * 2.0 - 1.0)


def hamming_distance(bits_a: np.ndarray, bits_b: np.ndarray) -> np.ndarray:
    """Number of differing bits between packed vectors (popcount of XOR).

    Broadcasts over leading dimensions; returns an int64 array (or scalar).
    """
    x = np.bitwise_xor(np.asarray(bits_a, dtype=np.uint8), np.asarray(bits_b, dtype=np.uint8))
    return np.bitwise_count(x).sum(axis=-1, dtype=np.int64)


def hamming_similarity(bits_a: np.ndarray, bits_b: np.ndarray, dim: int | None = None) -> np.ndarray:
    """Similarity of packed bipolar vectors: ``1 - 2 * hamming / dim``.

    Equals the cosine of the unpacked bipolar vectors. ``dim`` defaults to
    ``8 * n_bytes`` (exact when dim is a multiple of 8; otherwise pass it).
    """
    if dim is None:
        dim = np.asarray(bits_a).shape[-1] * 8
    return 1.0 - 2.0 * hamming_distance(bits_a, bits_b) / float(dim)


# ---- role-filler facts ------------------------------------------------------

ROLE_SUBJECT = "subject"
ROLE_RELATION = "relation"
ROLE_OBJECT = "object"


def fact_code(subject: torch.Tensor, relation: torch.Tensor, obj: torch.Tensor, roles: Codebook) -> torch.Tensor:
    """Encode a (subject, relation, object) triple as one vector.

    ``bundle(bind(R_subj, subject), bind(R_rel, relation), bind(R_obj, obj))``
    with role vectors taken from ``roles`` (labels "subject", "relation",
    "object"). With three bipolar members the sign bundle never ties.
    """
    parts = torch.stack([
        bind(roles.get(ROLE_SUBJECT), subject),
        bind(roles.get(ROLE_RELATION), relation),
        bind(roles.get(ROLE_OBJECT), obj),
    ])
    return bundle(parts, kind=roles.kind)


def query_object(fact: torch.Tensor, subject: torch.Tensor, relation: torch.Tensor, roles: Codebook,
                 candidates: torch.Tensor | None = None):
    """Decode the object of ``fact`` given its subject and relation.

    Subtracts the known bound parts, then unbinds the object role:
    ``unbind(fact - bind(R_subj, subject) - bind(R_rel, relation), R_obj)``.
    Returns the noisy object estimate ``(dim,)``; when ``candidates``
    ``(m, dim)`` is given, returns ``(index, score)`` of the best cleanup match
    instead.
    """
    residual = (fact
                - bind(roles.get(ROLE_SUBJECT), subject)
                - bind(roles.get(ROLE_RELATION), relation))
    estimate = unbind(residual, roles.get(ROLE_OBJECT))
    if candidates is None:
        return estimate
    idx, score = cleanup(estimate, candidates, k=1)
    return int(idx[0]), float(score[0])
