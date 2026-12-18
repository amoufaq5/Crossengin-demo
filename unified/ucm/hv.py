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


class PackedCodes:
    """A read-only ``(n, dim)`` matrix of bipolar (+1/-1) codes stored as
    packed bits (1 bit per element; PREREG.md Amendment 3).

    ``to(torch.float32)`` / ``to(torch.int8)`` (and ``float()``) unpack it
    to a new tensor with exactly the +1/-1 values of the float32 matrix it
    stands for; ``similarity_matrix`` and ``cleanup`` accept it in place of
    that matrix and give the same results. ``appended(vec)`` returns a new
    matrix with one more row."""

    def __init__(self, bits: np.ndarray, dim: int):
        """``bits``: uint8 ``(n, ceil(dim / 8))`` rows as ``to_bits`` packs them."""
        bits = np.ascontiguousarray(bits, dtype=np.uint8)
        if bits.ndim != 2 or bits.shape[1] != (int(dim) + 7) // 8:
            raise ValueError(f"packed rows of shape {bits.shape} do not hold codes of length {dim}")
        self.bits, self.dim = bits, int(dim)

    @property
    def shape(self) -> torch.Size:
        """``(n, dim)`` of the matrix it stands for."""
        return torch.Size((self.bits.shape[0], self.dim))

    @property
    def dtype(self) -> torch.dtype:
        """dtype of the matrix it stands for (float32)."""
        return torch.float32

    def __len__(self) -> int:
        return self.bits.shape[0]

    def to(self, dtype: torch.dtype = torch.float32) -> torch.Tensor:
        """The codes as a new ``(n, dim)`` tensor (float32 or int8)."""
        return unpack_bits(self.bits, self.dim, dtype=dtype)

    def float(self) -> torch.Tensor:
        """The codes as a new float32 tensor."""
        return self.to(torch.float32)

    def appended(self, vec: torch.Tensor) -> "PackedCodes":
        """A new matrix: these rows, then the bipolar vector ``vec``."""
        return PackedCodes(np.concatenate([self.bits, to_bits(vec).reshape(1, -1)]), self.dim)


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
        self._vectors: dict[str, torch.Tensor | bytes] = {}
        self._matrix_cache: tuple[list[str], torch.Tensor | PackedCodes] | None = None

    def _stored(self, label: str) -> "torch.Tensor | bytes":
        """The cached form of ``label``'s vector, generated on first use:
        packed bits (``bytes``, 1 bit per element) for a bipolar codebook,
        whose vectors are exactly +1/-1 and unpack to the identical float32
        vector (an eighth of the RAM of int8, PREREG.md Amendment 3); the
        float32 vector for a real one."""
        vec = self._vectors.get(label)
        if vec is None:
            seed = _seed_from(codebook_seed_text(self.name, self.seed, self.version, label))
            vec = _random_vector(seed, self.dim, self.kind)
            if self.kind == "bipolar":
                vec = to_bits(vec).tobytes()
            self._vectors[label] = vec
        return vec

    def get(self, label: str) -> torch.Tensor:
        """Return the (cached) vector for ``label``, shape ``(dim,)``, float32.

        The returned tensor is a copy, so callers may modify it freely.
        """
        vec = self._stored(label)
        if isinstance(vec, bytes):
            return unpack_bits(np.frombuffer(vec, dtype=np.uint8)[None, :], self.dim)[0]
        return vec.clone()

    def get_many(self, labels: Iterable[str], dtype: torch.dtype = torch.float32) -> torch.Tensor:
        """Return the vectors for ``labels`` stacked into shape ``(n, dim)``
        (filled row by row into one tensor). ``dtype`` int8 (bipolar
        codebooks only) gives the same +1/-1 codes in a quarter of the RAM."""
        labels = list(labels)
        if dtype != torch.float32 and self.kind != "bipolar":
            raise ValueError("only a bipolar codebook has int8 codes")
        if not labels:
            return torch.zeros(0, self.dim, dtype=dtype)
        out = torch.empty(len(labels), self.dim, dtype=dtype)
        if self.kind != "bipolar":
            for i, lbl in enumerate(labels):
                out[i] = self._stored(lbl)
            return out
        w = (self.dim + 7) // 8
        rows = np.empty((min(len(labels), 16384), w), dtype=np.uint8)
        for s0 in range(0, len(labels), rows.shape[0]):
            part = labels[s0:s0 + rows.shape[0]]
            for j, lbl in enumerate(part):
                rows[j] = np.frombuffer(self._stored(lbl), dtype=np.uint8)
            unpack_bits(rows[:len(part)], self.dim, dtype=dtype, out=out[s0:s0 + len(part)])
        return out

    def code_matrix(self, labels: Iterable[str]) -> "torch.Tensor | PackedCodes":
        """``get_many(labels)`` in the smallest exact form -- ``PackedCodes``
        (1 bit per element) for a bipolar codebook, the float32 tensor for a
        real one -- cached for the last ``labels`` list asked for, so
        reasoners over the same labels share one matrix (PREREG.md Amendment
        3). Treat it as read-only. ``similarity_matrix`` / ``cleanup``
        accept it as it is and give the same results as with the float32
        matrix."""
        labels = list(labels)
        cached = self._matrix_cache
        if cached is not None and cached[0] == labels:
            return cached[1]
        self._matrix_cache = None                    # free the old matrix before building the new one
        if self.kind == "bipolar":
            w = (self.dim + 7) // 8
            bits = np.empty((len(labels), w), dtype=np.uint8)
            for i, lbl in enumerate(labels):
                bits[i] = np.frombuffer(self._stored(lbl), dtype=np.uint8)
            m: "torch.Tensor | PackedCodes" = PackedCodes(bits, self.dim)
        else:
            m = self.get_many(labels)
        self._matrix_cache = (labels, m)
        return m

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


#: Rows of a packed (bipolar) matrix unpacked and scored per block when the scores are exact
#: (``exact_bipolar_scores``; PREREG.md Amendment 3).
SCORE_BLOCK_ROWS = 16384


def exact_bipolar_scores(a: torch.Tensor) -> bool:
    """True when the cosines of the rows of ``a`` with any +1/-1 rows are
    exact float32 numbers whatever the order of the additions: every element
    of ``a`` is exactly +1 or -1 and the length K is a power of 4 (K <=
    2**24; the study's K = 1024 is one). Then both norms are exactly
    sqrt(K) = 2**j, every normalised element is exactly +-2**-j, every
    product exactly +-2**-2j, and every partial sum an integer multiple of
    2**-2j of magnitude <= 1, which float32 holds exactly. So a matrix
    product over row blocks gives bit for bit the scores of the one product
    over the whole matrix (any BLAS blocking, thread count or FMA), and the
    scores can be computed block by block without a float32 copy of the
    whole matrix (PREREG.md Amendment 3)."""
    k = int(a.shape[-1])
    if k <= 0 or k > 2 ** 24 or k & (k - 1) or (k.bit_length() - 1) % 2:
        return False
    return bool(((a == 1) | (a == -1)).all())


def normalized_rows(b: torch.Tensor, eps: float = 1e-8) -> torch.Tensor:
    """``b / b.norm(dim=-1, keepdim=True).clamp_min(eps)`` computed in place
    in the float32 tensor ``b`` (the caller's scratch block): the same
    element-wise division, so the same values."""
    return b.div_(b.norm(dim=-1, keepdim=True).clamp_min(eps))


def similarity_matrix(a: torch.Tensor, b: "torch.Tensor | PackedCodes", eps: float = 1e-8,
                      inplace: bool = False) -> torch.Tensor:
    """All-pairs cosine similarity: ``(n, dim)`` x ``(m, dim)`` -> ``(n, m)``.

    ``b`` may be stored compactly (int8 +1/-1 codes or ``PackedCodes``,
    PREREG.md Amendment 3): it is converted to float32 first, and that new float32
    copy is normalised in place, so a compact ``b`` costs one float32 copy
    instead of two. ``inplace=True`` normalises a float32 ``b`` in place too
    (the caller hands over a scratch tensor it no longer needs). Either way
    the normalised rows hold exactly the values of ``b / norm`` (the same
    element-wise division) and the result is the same ``an @ bn.T``. When
    ``b`` is ``PackedCodes`` and ``exact_bipolar_scores(a)`` (the reasoner's
    clean-up of retrieved +1/-1 values), ``b`` is unpacked and scored in
    blocks of ``SCORE_BLOCK_ROWS`` rows instead: no float32 copy of the
    whole matrix, and the same scores bit for bit (they are exact)."""
    a = a.to(torch.float32)
    if isinstance(b, PackedCodes) and exact_bipolar_scores(a):
        an = a / a.norm(dim=-1, keepdim=True).clamp_min(eps)
        out = torch.empty(a.shape[0], b.shape[0], dtype=torch.float32)
        for s0 in range(0, b.shape[0], SCORE_BLOCK_ROWS):
            out[:, s0:s0 + SCORE_BLOCK_ROWS] = an @ normalized_rows(unpack_bits(b.bits[s0:s0 + SCORE_BLOCK_ROWS],
                                                                                b.dim), eps).T
        return out
    own = inplace or isinstance(b, PackedCodes) or b.dtype != torch.float32
    b = b.to(torch.float32)
    an = a / a.norm(dim=-1, keepdim=True).clamp_min(eps)
    if own:
        bn = b.div_(b.norm(dim=-1, keepdim=True).clamp_min(eps))
    else:
        bn = b / b.norm(dim=-1, keepdim=True).clamp_min(eps)
    return an @ bn.T


def cleanup(query: torch.Tensor, matrix: "torch.Tensor | PackedCodes", k: int = 1) -> tuple[torch.Tensor, torch.Tensor]:
    """Find the ``k`` rows of ``matrix`` most cosine-similar to ``query``.

    query: ``(dim,)`` or ``(q, dim)``; matrix: ``(m, dim)`` (a tensor, or
    ``PackedCodes`` / int8 codes, see ``similarity_matrix``).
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


_BIT_TABLES: dict[str, np.ndarray] = {}
#: Rows unpacked per block by ``unpack_bits``.
_UNPACK_ROWS = 16384


def _bit_table(dtype: np.dtype) -> np.ndarray:
    """``[256, 8]`` table: byte -> its 8 bits (most significant first, as
    ``np.unpackbits``) as -1/+1 of ``dtype``."""
    key = np.dtype(dtype).str
    tab = _BIT_TABLES.get(key)
    if tab is None:
        bits = np.unpackbits(np.arange(256, dtype=np.uint8)[:, None], axis=1)
        tab = (bits.astype(np.float32) * 2.0 - 1.0).astype(dtype)
        _BIT_TABLES[key] = tab
    return tab


def unpack_bits(bits: np.ndarray, dim: int, dtype: torch.dtype = torch.float32,
                out: torch.Tensor | None = None) -> torch.Tensor:
    """``from_bits`` for a batch ``(n, ceil(dim / 8))`` of packed rows, as
    float32 (exactly the values ``from_bits`` gives) or int8 (+1/-1), via a
    byte table and without the uint8 / float temporaries of ``from_bits``.
    With ``out`` (a contiguous CPU tensor ``(n, dim)`` of ``dtype``) the
    codes are written into it."""
    npd = {torch.float32: np.float32, torch.int8: np.int8}[dtype]
    rows = np.asarray(bits, dtype=np.uint8)
    rows = rows.reshape(-1, rows.shape[-1]) if rows.ndim != 2 else rows
    n, w = rows.shape
    tab = _bit_table(npd)
    if out is None:
        out = torch.empty(n, int(dim), dtype=dtype)
    elif not out.is_contiguous() or out.device.type != "cpu" or out.dtype != dtype or out.shape != (n, int(dim)):
        raise ValueError("unpack_bits: out must be a contiguous CPU tensor (n, dim) of the given dtype")
    dst = out.numpy()
    for s0 in range(0, n, _UNPACK_ROWS):           # blocks: a partial-width table lookup needs a temporary
        s1 = min(n, s0 + _UNPACK_ROWS)
        if w * 8 == int(dim):
            # mode="clip": every byte indexes the 256-row table, so the result is that of mode="raise", but numpy
            # writes straight into ``out`` instead of through a buffer of the whole result
            np.take(tab, rows[s0:s1], axis=0, out=dst[s0:s1].reshape(s1 - s0, w, 8), mode="clip")
        else:
            dst[s0:s1] = tab[rows[s0:s1]].reshape(s1 - s0, w * 8)[:, :int(dim)]
    return out


def unpack_row(bits: np.ndarray, dim: int) -> torch.Tensor:
    """``from_bits`` of one packed row ``(ceil(dim / 8),)``: a new float32
    tensor ``(dim,)`` with exactly its values (a fast path for single rows)."""
    row = _bit_table(np.float32).take(np.asarray(bits, dtype=np.uint8), axis=0).reshape(-1)
    return torch.from_numpy(row if row.shape[0] == int(dim) else np.ascontiguousarray(row[:int(dim)]))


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
