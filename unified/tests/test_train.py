"""Tests of ``ucm.train`` (loaders, split guard, trainer, resume).

Every test builds a small synthetic prepared-data directory in ``tmp_path``
(no network, no dependency on a real prepared data dir).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import torch

from ucm import reason
from ucm.train import data as D
from ucm.train import train_bp as TB

SEP = 0x1E
SECRET = "ADAPTSECRET"

# (qid, label) of train subjects and objects
TRAIN_FACTS = [
    ("Q1", "Alpha City", "P17", "Q3", "Gammaland"),
    ("Q2", "Beta Town", "P17", "Q3", "Gammaland"),
    ("Q3", "Gammaland", "P36", "Q1", "Alpha City"),
    ("Q3", "Gammaland", "P30", "Q4", "Deltinent"),
    ("Q10", "Person Ten", "P19", "Q2", "Beta Town"),
    ("Q10", "Person Ten", "P27", "Q3", "Gammaland"),
    ("Q11", "Person Eleven", "P19", "Q1", "Alpha City"),
    ("Q5", "Epsilon Village", "P17", "Q3", "Gammaland"),
]
HELDOUT_FACTS = [("Q20", "Heldland", "P30", "Q4", "Deltinent"), ("Q20", "Heldland", "P36", "Q21", "Held City")]
ADAPT_FACTS = [("Q30", "Adaptia", "P30", "Q4", "Deltinent")]
WITHHELD_FACTS = [("Q3", "Gammaland", "P47", "Q20", "Heldland")]


def _fact(t):
    s, sl, p, o, ol = t
    return {"subject": s, "subject_label": sl, "property": p, "object": o, "object_label": ol}


def _jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")


def make_data_dir(root: Path) -> Path:
    """Prepared-data layout with wiki shards, eval files, alignments and a manifest."""
    docs = [(f"Train Doc {i}", "train", f"Body of train document number {i}. " * (3 + i)) for i in range(6)]
    docs.insert(2, ("Adaptia", "train", f"{SECRET} adaptation article text. " * 5))
    docs += [("Val Doc A", "val", "Validation alpha text. " * 20), ("Val Doc B", "val", "Validation beta. " * 15)]
    (root / "wiki" / "shards").mkdir(parents=True)
    index, shards = [], {}
    for title, split, text in docs:
        name = f"{split}-00000.bin"
        buf = shards.setdefault(name, bytearray())
        body = f"{title}\n\n{text}".encode()
        index.append({"title": title, "split": split, "shard": name, "offset": len(buf), "length": len(body)})
        buf += body + bytes([SEP])
    for name, buf in shards.items():
        (root / "wiki" / "shards" / name).write_bytes(bytes(buf))
    _jsonl(root / "wiki" / "index.jsonl", index)

    ev = root / "eval"
    _jsonl(ev / "facts_train.jsonl", [_fact(t) for t in TRAIN_FACTS])
    _jsonl(ev / "facts_heldout.jsonl", [_fact(t) for t in HELDOUT_FACTS])
    _jsonl(ev / "facts_adaptation.jsonl", [_fact(t) for t in ADAPT_FACTS])
    _jsonl(ev / "facts_withheld.jsonl", [_fact(t) for t in WITHHELD_FACTS])
    (ev / "adaptation_exclude_titles.txt").write_text("Adaptia\n", encoding="utf-8")
    (ev / "marked_articles.tsv").write_text("title\tqid\trole\nHeldland\tQ20\theldout\nAdaptia\tQ30\tadaptation\n",
                                            encoding="utf-8")
    _jsonl(ev / "qa_1hop.jsonl", [{"id": "1", "question": "Which continent is Heldland on?", "answers": ["Deltinent"]}])
    _jsonl(ev / "qa_2hop.jsonl", [{"id": "2", "question": "In which country is the place where Person Ten was born?",
                                   "answers": ["Gammaland"]}])
    _jsonl(ev / "qa_unknown.jsonl", [{"id": "3", "question": "What is the capital of Beta Town?", "answers": ["unknown"]}])
    _jsonl(ev / "adaptation.jsonl", [{"id": "4", "question": "Which continent is Adaptia on?", "answers": ["Deltinent"]}])
    _jsonl(ev / "edit_pairs.jsonl", [{"id": "5", "question": "Which country is Alpha City in?"}])

    def rec(sentence, t, split="train", role="train"):
        s, sl, p, o, ol = t
        return {"sentence": sentence, "subject": s, "subject_label": sl, "property": p, "object": o,
                "object_label": ol, "split": split, "role": role, "article": sl, "wiki_split": "train"}

    _jsonl(root / "align" / "alignments.jsonl", [
        rec("Alpha City is a city in Gammaland.", TRAIN_FACTS[0]),
        rec("Beta Town lies in Gammaland.", TRAIN_FACTS[1]),
        rec("The capital of Gammaland is Alpha City.", TRAIN_FACTS[2]),
        rec("Person Ten was born in Beta Town.", TRAIN_FACTS[4]),
        rec("Heldland is on Deltinent.", HELDOUT_FACTS[0], role="heldout"),
        rec("Adaptia is on Deltinent.", ADAPT_FACTS[0], split="excluded", role="adaptation"),
        rec("Gammaland borders Heldland.", WITHHELD_FACTS[0]),
        rec("Epsilon Village is in Gammaland.", TRAIN_FACTS[7], split="val"),
    ])
    (root / "manifest.json").write_text(json.dumps({"files": {"wiki/index.jsonl": "0" * 64}, "small": True,
                                                    "steps": {"leakage_ok": True}}), encoding="utf-8")
    return root


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return make_data_dir(tmp_path / "data")


def _doc_table(root: Path, split: str, exclude: set[str]) -> list[bytes]:
    out = []
    for e in (json.loads(x) for x in (root / "wiki" / "index.jsonl").read_text().splitlines()):
        if e["split"] == split and e["title"] not in exclude:
            raw = (root / "wiki" / "shards" / e["shard"]).read_bytes()
            out.append(raw[e["offset"]:e["offset"] + e["length"]] + bytes([SEP]))
    return out


def _expected_row_stream(docs: list[bytes], seed: int, b: int, B: int, n: int) -> bytes:
    """Direct reconstruction of row b's byte stream (first n bytes)."""
    start, out, epoch = b * len(docs) // B, bytearray(), 0
    while len(out) < n:
        perm = D._perm(seed, epoch, len(docs))
        for j in range(len(docs)):
            out += docs[int(perm[(start + j) % len(docs)])]
        epoch += 1
    return bytes(out[:n])


# --------------------------------------------------------------------------- text loader

def test_byte_loader_shapes_continuity_and_overlap(data_dir: Path):
    B, T, P, seed = 3, 5, 4, 7
    ld = D.ByteStreamLoader(data_dir, "train", B, T, P, seed)
    batches = [ld.next_batch() for _ in range(40)]  # several epochs of the 6 train docs
    for i, bt in enumerate(batches):
        assert bt["bytes"].shape == (B, (T + 1) * P) and bt["bytes"].dtype == torch.long
        assert bt["reset"].shape == (B,) and bt["reset"].dtype == torch.bool
        assert bool(bt["reset"].all()) == (i == 0) and bool(bt["reset"].any()) == (i == 0)
        assert int(bt["bytes"].min()) >= 0 and int(bt["bytes"].max()) <= 255
    for a, b in zip(batches, batches[1:]):  # one-patch overlap
        assert torch.equal(a["bytes"][:, -P:], b["bytes"][:, :P])
    docs = _doc_table(data_dir, "train", {"Adaptia"})
    assert ld.n_docs == len(docs) == 6 and ld.n_bytes == sum(len(d) for d in docs)
    for b in range(B):
        stream = bytes(batches[0]["bytes"][b].tolist()) + b"".join(
            bytes(bt["bytes"][b, P:].tolist()) for bt in batches[1:])
        assert stream == _expected_row_stream(docs, seed, b, B, len(stream))


def test_excluded_titles_never_appear(data_dir: Path):
    assert D.load_exclude_titles(data_dir) == {"Adaptia"}
    ld = D.ByteStreamLoader(data_dir, "train", 2, 8, 4, 0)
    assert "Adaptia" not in ld.titles and ld.n_excluded == 1
    text = b"".join(bytes(ld.next_batch()["bytes"].flatten().tolist()) for _ in range(60))
    assert SECRET.encode() not in text and b"Train Doc" in text
    # the val split reads only val documents
    val = D.ByteStreamLoader(data_dir, "val", 1, 8, 4, 0)
    vtext = b"".join(bytes(val.next_batch()["bytes"].flatten().tolist()) for _ in range(20))
    assert b"Validation" in vtext and b"Train Doc" not in vtext
    # without the exclusion list the article is there (the filter is what removes it)
    raw = D.ByteStreamLoader(data_dir, "train", 1, 8, 4, 0, exclude_titles=set())
    assert "Adaptia" in raw.titles


def test_loader_state_roundtrip(data_dir: Path):
    cb = reason.make_codebooks(128)
    arrays = D.load_physics_split("train", 3, 8, data_dir / "cache")

    def make():
        return D.MixedBatcher(text=D.ByteStreamLoader(data_dir, "train", 2, 4, 4, 11),
                              phys=D.PhysicsEpisodeLoader(arrays, 2, 4, 22, 0.9),
                              align=D.AlignmentLoader(data_dir, cb, 3, 4, 64, 33))

    a = make()
    for _ in range(5):
        a.next_batch()
    state = json.loads(json.dumps(a.state_dict()))  # JSON-serialisable
    want = [a.next_batch() for _ in range(4)]
    b = make()
    b.load_state_dict(state)
    got = [b.next_batch() for _ in range(4)]

    def same(x, y):
        if isinstance(x, torch.Tensor):
            return torch.equal(x, y)
        if isinstance(x, dict):
            return x.keys() == y.keys() and all(same(x[k], y[k]) for k in x)
        return x == y
    assert all(same(w, g) for w, g in zip(want, got))
    # a fresh state gives reset rows again
    c = make()
    c.load_state_dict(json.loads(json.dumps(make().state_dict())))
    assert bool(c.next_batch()["text"]["reset"].all())
    with pytest.raises(ValueError):
        D.ByteStreamLoader(data_dir, "train", 3, 4, 4, 11).load_state_dict(state["text"])


# --------------------------------------------------------------------------- physics

def test_physics_cache_and_split_seeds(tmp_path: Path, monkeypatch):
    assert len(set(D.PHYSICS_SPLIT_SEEDS.values())) == 3
    a = D.load_physics_split("val", 2, 6, tmp_path / "c", base_seed=5)
    assert int(a["seed"]) == 5 + D.PHYSICS_SPLIT_SEEDS["val"]
    files = list((tmp_path / "c").glob("physics_val_*.npz"))
    assert len(files) == 1 and len(files[0].stem.split("_")[-1]) == 12

    import ucm.sim.physics2d as phys

    def no_sim(*args, **kwargs):
        raise AssertionError("cache hit expected")
    monkeypatch.setattr(phys, "generate_dataset", no_sim)
    b = D.load_physics_split("val", 2, 6, tmp_path / "c", base_seed=5)
    assert a.keys() == b.keys() and all(np.array_equal(a[k], b[k]) for k in a)
    with pytest.raises(AssertionError):  # other arguments -> other key -> simulate
        D.load_physics_split("test", 2, 6, tmp_path / "c", base_seed=5)


def test_physics_windows_reset_and_value_targets(tmp_path: Path):
    arrays = D.load_physics_split("train", 3, 8, None, action_prob=0.5)
    gamma, T, B = 0.8, 4, 2
    ld = D.PhysicsEpisodeLoader(arrays, B, T, seed=3, value_gamma=gamma, max_balls=7)
    obs = arrays["obs"]
    # direct value targets
    E, S = obs.shape[0], obs.shape[1] - 1
    vt = np.zeros((E, S))
    for e in range(E):
        c = np.array([arrays["width"][e] / 2, arrays["height"][e] / 2])
        r = [-np.linalg.norm(obs[e, t, 0, :2] - c) for t in range(S + 1)]
        for t in range(S):
            vt[e, t] = (1 - gamma) * sum(gamma ** k * r[t + 1 + k] for k in range(S - t))
    assert np.allclose(D.physics_value_targets(obs, arrays["width"], arrays["height"], gamma), vt, atol=1e-5)
    seen_windows = {b: [] for b in range(B)}
    for _ in range(8):
        bt = ld.next_batch()
        assert bt["obs"].shape == (B, T + 1, 7, 4) and bt["obs"].dtype == torch.float32
        assert bt["actions"].shape == (B, T, 3) and bt["mask"].shape == (B, 7)
        assert bt["value_target"].shape == (B, T) and bool(bt["valid"].all())
        assert bt["params"]["box"].shape == (B, 2) and bt["params"]["radius"].shape == (B, 7)
        assert not bool(bt["mask"][:, 6].any()) and float(bt["obs"][:, :, 6].abs().sum()) == 0.0
        for b in range(B):
            e = int(bt["episode"][b])
            seen_windows[b].append((e, bool(bt["reset"][b])))
            # locate the window from the reset pattern: reset -> window 0, else window 1 (2 windows / episode)
            win = 0 if bool(bt["reset"][b]) else 1
            s0 = win * T
            assert np.allclose(bt["obs"][b, :, :6].numpy(), obs[e, s0:s0 + T + 1].astype(np.float32))
            assert np.allclose(bt["actions"][b].numpy(), arrays["actions"][e, s0:s0 + T].astype(np.float32))
            assert np.allclose(bt["value_target"][b].numpy(), vt[e, s0:s0 + T], atol=1e-5)
            assert np.allclose(bt["params"]["box"][b].numpy(), [arrays["width"][e], arrays["height"][e]])
    for b in range(B):
        flags = [r for _, r in seen_windows[b]]
        assert flags == [True, False] * 4  # reset exactly on each new episode
        eps = [e for e, _ in seen_windows[b]]
        assert all(eps[2 * i] == eps[2 * i + 1] for i in range(4))
        assert sorted(set(eps[:6])) == [0, 1, 2]  # one epoch visits every episode once
    with pytest.raises(ValueError):
        D.PhysicsEpisodeLoader(arrays, 2, 3, 0, 0.9)  # 8 % 3 != 0


# --------------------------------------------------------------------------- align

def test_alignment_filtering_and_targets(data_dir: Path):
    cb = reason.make_codebooks(128)
    ld = D.AlignmentLoader(data_dir, cb, 6, 4, 64, seed=1, question_ratio=0.5)
    train_subjects = {t[0] for t in TRAIN_FACTS}
    guard = D.guarded_subjects(data_dir)
    assert {"Q20", "Q30"} <= guard and not (guard & train_subjects)
    banned = D.eval_question_texts(data_dir)
    assert "Which country is Alpha City in?" in banned
    texts = [ex["text"] for ex in ld.sentences]
    assert sorted(texts) == sorted(["Alpha City is a city in Gammaland.", "Beta Town lies in Gammaland.",
                                    "The capital of Gammaland is Alpha City.", "Person Ten was born in Beta Town."])
    assert ld.stats["align_dropped_split"] == 3 and ld.stats["align_dropped_not_train_fact"] == 1
    for ex in ld.sentences + ld.questions:
        assert ex["s"] in train_subjects and ex["s"] not in guard and ex["text"] not in banned
    qtexts = {ex["text"] for ex in ld.questions}
    assert "Which country is Beta Town in?" in qtexts and "Which country is Alpha City in?" not in qtexts
    q2 = [ex for ex in ld.questions if ex["kind"] == "question2"]
    assert {tuple(ex["rels"]) for ex in q2} >= {("P19", "P17")}
    assert "In which country is the place where Person Ten was born?" not in qtexts  # eval text dropped
    assert "In which country is the place where Person Eleven was born?" in qtexts
    assert len(ld) == len(ld.sentences) + len(ld.questions)

    kinds = set()
    for _ in range(10):
        bt = ld.next_batch()
        B = len(bt["kind"])
        assert bt["patches"].shape[0] == B and bt["patches"].shape[2] == 4 and bt["patches"].shape[1] <= 16
        assert bt["n_patches"].shape == (B,) and int(bt["n_patches"].min()) >= 1
        for key in ("s_code", "r1_code", "r2_code", "o_code", "fact_code"):
            assert bt[key].shape == (B, 128) and bt[key].dtype == torch.float32
        for i, kind in enumerate(bt["kind"]):
            kinds.add(kind)
            sent = kind == "sentence"
            assert float(bt["o_mask"][i]) == float(sent) == float(bt["fact_mask"][i])
            if kind != "question2":
                assert torch.equal(bt["r2_code"][i], cb.relation.get(reason.NO_RELATION))
            if not sent:
                assert float(bt["fact_code"][i].abs().sum()) == 0.0
        for i in np.flatnonzero(bt["fact_mask"].numpy()):
            ex = next(e for e in ld.sentences if torch.equal(cb.entity.get(e["s"]), bt["s_code"][i])
                      and torch.equal(cb.entity.get(e["o"]), bt["o_code"][i])
                      and torch.equal(cb.relation.get(e["rels"][0]), bt["r1_code"][i]))
            assert torch.equal(bt["fact_code"][i], reason.fact_code(cb, ex["s"], ex["rels"][0], ex["o"]))
    assert kinds == {"sentence", "question1", "question2"}


def test_split_guard_rejects_leaks(data_dir: Path):
    cb = reason.make_codebooks(128)
    # a heldout subject that slipped into facts_train is refused
    rows = [_fact(t) for t in TRAIN_FACTS] + [_fact(HELDOUT_FACTS[0])]
    _jsonl(data_dir / "eval" / "facts_train.jsonl", rows)
    with pytest.raises(D.SplitGuardError):
        D.AlignmentLoader(data_dir, cb, 2, 4, 64, seed=0)
    with pytest.raises(D.SplitGuardError):  # and never enters the training memory bank
        TB.build_training_bank(data_dir, cb)
    # a data manifest that reports a leak is refused
    (data_dir / "manifest.json").write_text(json.dumps({"steps": {"leakage_ok": False}}))
    with pytest.raises(D.SplitGuardError):
        D.check_data_manifest(data_dir)


def test_batch_helpers():
    batch = {"text": {"bytes": torch.arange(12).view(3, 4), "reset": torch.tensor([True, False, True])},
             "align": {"n_patches": torch.tensor([1, 2, 3]), "kind": ["a", "b", "c"]},
             "phys": {"params": {"dt": torch.tensor([0.1, 0.2, 0.3])}}}
    sub = D.split_batch_rows(batch, [2, 0])
    assert torch.equal(sub["text"]["bytes"], torch.tensor([[8, 9, 10, 11], [0, 1, 2, 3]]))
    assert sub["align"]["kind"] == ["c", "a"] and torch.equal(sub["phys"]["params"]["dt"], torch.tensor([0.3, 0.1]))
    moved = D.batch_to_device(batch, "cpu")
    assert moved["align"]["kind"] == ["a", "b", "c"] and torch.equal(moved["text"]["bytes"], batch["text"]["bytes"])


# --------------------------------------------------------------------------- configs

def test_train_config_and_schedule(tmp_path: Path):
    t = TB.TrainConfig.preset("tiny", steps=7)
    assert t.name == "tiny" and t.steps == 7
    assert TB.TrainConfig.from_dict(json.loads(json.dumps(t.to_dict()))) == t
    with pytest.raises(ValueError):
        TB.TrainConfig.preset("huge")
    with pytest.raises(ValueError):
        TB.TrainConfig.from_dict({"nope": 1})
    with pytest.raises(ValueError):
        TB.TrainConfig.preset("tiny", phys_seq_len=5)  # 32 % 5 != 0
    with pytest.raises(ValueError):
        TB.TrainConfig.preset("tiny", amp="bf16")
    cfg = tmp_path / "run.json"
    cfg.write_text(json.dumps({"preset": "tiny", "model": {"d_model": 32}, "train": {"steps": 3}}))
    m, tc = TB.load_run_config(str(cfg), seed=9)
    assert m.d_model == 32 and tc.steps == 3 and tc.seed == 9 and tc.name == "tiny"
    yml = tmp_path / "run.yaml"
    yml.write_text("preset: tiny\ntrain:\n  steps: 4\n")
    assert TB.load_run_config(str(yml))[1].steps == 4
    s = TB.TrainConfig(steps=100, warmup_steps=10, min_lr_ratio=0.1)
    assert TB.lr_factor(0, s) == pytest.approx(0.1) and TB.lr_factor(9, s) == pytest.approx(1.0)
    assert TB.lr_factor(10, s) == pytest.approx(1.0) and TB.lr_factor(100, s) == pytest.approx(0.1)
    assert TB.lr_factor(55, s) == pytest.approx(0.55)
    seeds = TB.set_seeds(5)
    assert seeds == {"torch": 5, "numpy": 5, "python": 5, "text": 16, "phys": 27, "align": 38}


# --------------------------------------------------------------------------- trainer

def _tiny(**over):
    from ucm.model.config import ModelConfig
    t = dict(steps=4, text_batch=2, text_seq_patches=6, phys_batch=2, phys_seq_len=4, phys_episode_steps=8,
             phys_train_episodes=3, align_batch=3, align_max_bytes=48, log_every=1, ckpt_every=100,
             warmup_steps=1, val_every=0)
    t.update(over)
    return ModelConfig.preset("tiny"), TB.TrainConfig.preset("tiny", **t)


def _log(run: Path) -> list[dict]:
    return [json.loads(x) for x in (run / "logs" / "train.jsonl").read_text().splitlines()]


def test_trainer_writes_run_directory(data_dir: Path, tmp_path: Path):
    m, t = _tiny(steps=3, ckpt_every=2, keep_ckpts=1, val_every=3, val_bytes=64)
    run = tmp_path / "run"
    summary = TB.train(m, t, data_dir, run, device="cpu", argv=["test"], verbose=False)
    assert summary["status"] == "completed" and summary["step"] == 3 and np.isfinite(summary["loss"])
    man = json.loads((run / "manifest.json").read_text())
    for key in ("run", "created_utc", "updated_utc", "status", "command", "git", "config", "data", "seeds",
                "env", "resumed_from", "steps", "final"):
        assert key in man, key
    assert man["status"] == "completed" and man["command"] == ["test"] and man["steps"] == 3
    assert man["final"]["step"] == 3 and man["resumed_from"] is None
    assert set(man["git"]) == {"sha", "dirty"} and set(man["config"]) == {"model", "train"}
    assert set(man["data"]) == {"dir", "manifest_sha256", "files", "small"} and man["data"]["small"] is True
    assert set(man["seeds"]) == {"torch", "numpy", "python", "text", "phys", "align"}
    assert set(man["env"]) == {"python", "torch", "numpy", "device", "cuda_device_name", "amp", "memory_read"}
    assert set(man["env"]["memory_read"]) == {"presearch", "m", "on_this_device", "gemm_mode"}   # Amendment 4
    assert man["env"]["memory_read"]["on_this_device"] is False and man["env"]["memory_read"]["gemm_mode"] is None
    assert man["env"]["amp"] == "none" and man["streams"]["text"]["split"] == "train"
    assert man["memory_bank_entries"] == len(TRAIN_FACTS)  # facts_train only (no P47 inverses here)
    cfg = json.loads((run / "config.json").read_text())
    assert cfg["train"]["steps"] == 3 and cfg["model"]["name"] == "tiny"
    logs = _log(run)
    steps = [r for r in logs if "loss" in r]
    assert [r["step"] for r in steps] == [1, 2, 3]
    for r in steps:
        assert {"step", "lr", "loss", "losses", "diagnostics", "grad_norm", "bytes_per_s", "steps_per_s",
                "elapsed_s", "amp_scale"} <= set(r)
        assert {"byte_ce", "latent", "vc", "phys", "value", "bind", "bal"} == set(r["losses"])
        assert "text/bpb" in r["diagnostics"]
    val = [r for r in logs if "val_bpb" in r]
    assert len(val) == 1 and val[0]["step"] == 3 and val[0]["val_bytes"] >= 64
    moms = [json.loads(x) for x in (run / "logs" / "moments.jsonl").read_text().splitlines()]
    assert {r["stream"] for r in moms} == {"text", "phys", "align"}
    for r in moms:
        assert len(r["counts"]) == m.n_levels and all(len(c) == m.n_columns for c in r["counts"])
        assert max(max(c) for c in r["counts"]) <= r["steps"]
    ck = sorted(p.name for p in (run / "ckpt").glob("*.pt"))
    assert ck == ["last.pt", "step-0000003.pt"]  # keep_ckpts=1 pruned step 2
    assert list((run / "cache").glob("physics_train_*.npz"))
    payload = torch.load(run / "ckpt" / "last.pt", weights_only=False)
    for key in ("format", "format_version", "ucm_version", "model_config", "model_state", "train_config", "step",
                "optimizer", "scheduler", "scaler", "rng", "loaders", "carry_state", "git", "data", "created_utc"):
        assert key in payload, key
    assert payload["step"] == 3 and set(payload["carry_state"]) == {"text", "phys"}
    from ucm.model.model import UnifiedModel
    model, _ = UnifiedModel.load_checkpoint(str(run / "ckpt" / "last.pt"))
    assert model.cfg.name == "tiny"


def test_resume_equals_uninterrupted_run(data_dir: Path, tmp_path: Path):
    m, t = _tiny(steps=4)
    full, part = tmp_path / "full", tmp_path / "part"
    TB.train(m, t, data_dir, full, verbose=False)
    first = TB.train(m, t, data_dir, part, stop_after=2, verbose=False)
    assert first["status"] == "interrupted" and first["step"] == 2
    assert json.loads((part / "manifest.json").read_text())["status"] == "interrupted"
    second = TB.train(m, t, data_dir, part, resume="", verbose=False)
    assert second["status"] == "completed" and second["step"] == 4
    man = json.loads((part / "manifest.json").read_text())
    assert man["resumed_from"].endswith("last.pt") and man["final"]["step"] == 4

    a = [(r["step"], r["loss"], r["losses"], r["lr"], r["grad_norm"]) for r in _log(full) if "loss" in r]
    b = [(r["step"], r["loss"], r["losses"], r["lr"], r["grad_norm"]) for r in _log(part) if "loss" in r]
    assert a == b and [x[0] for x in a] == [1, 2, 3, 4]  # bitwise equal losses (JSON repr round trip)
    pa = torch.load(full / "ckpt" / "last.pt", weights_only=False)
    pb = torch.load(part / "ckpt" / "last.pt", weights_only=False)
    assert pa["step"] == pb["step"] == 4
    assert pa["model_state"].keys() == pb["model_state"].keys()
    for k in pa["model_state"]:
        assert torch.equal(pa["model_state"][k], pb["model_state"][k]), k
    for k, sa in pa["optimizer"]["state"].items():
        for name, v in sa.items():
            assert torch.equal(torch.as_tensor(v), torch.as_tensor(pb["optimizer"]["state"][k][name]))
    assert pa["loaders"] == pb["loaders"] and pa["scheduler"] == pb["scheduler"]
    for s in ("text", "phys"):
        for x, y in zip(pa["carry_state"][s]["h"], pb["carry_state"][s]["h"]):
            assert torch.equal(x, y)


def test_cli_main_and_resume(data_dir: Path, tmp_path: Path):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"preset": "tiny", "train": {
        "text_batch": 1, "text_seq_patches": 4, "phys_batch": 1, "phys_seq_len": 4, "phys_episode_steps": 8,
        "phys_train_episodes": 2, "align_batch": 2, "align_max_bytes": 32, "warmup_steps": 1}}))
    run = tmp_path / "cli"
    base = ["--data", str(data_dir), "--out", str(run), "--device", "cpu"]
    assert TB.main(["--config", str(cfg), *base, "--steps", "2", "--seed", "3", "--log-every", "1"]) == 0
    assert json.loads((run / "manifest.json").read_text())["seeds"]["text"] == 3 + 11
    assert TB.main([*base, "--resume", "--steps", "3"]) == 0
    man = json.loads((run / "manifest.json").read_text())
    assert man["final"]["step"] == 3 and man["resumed_from"] and man["status"] == "completed"
    assert TB.main([*base]) == 2  # no --config and no --resume
    assert TB.main(["--config", "tiny", "--data", str(data_dir), "--out", str(tmp_path / "x"),
                    "--resume", str(tmp_path / "missing.pt")]) == 2


# --------------------------------------------------------------------------- review fixes (S1.1)

def _params_equal(pa, pb) -> None:
    assert pa["step"] == pb["step"]
    for k in pa["model_state"]:
        assert torch.equal(pa["model_state"][k], pb["model_state"][k]), k
    for k, sa in pa["optimizer"]["state"].items():
        for name, v in sa.items():
            assert torch.equal(torch.as_tensor(v), torch.as_tensor(pb["optimizer"]["state"][k][name]))
    assert pa["loaders"] == pb["loaders"] and pa["scheduler"] == pb["scheduler"]


def _losses(run: Path):
    return [(r["step"], r["loss"], r["losses"], r["lr"], r["grad_norm"]) for r in _log(run) if "loss" in r]


def _patch_forward(monkeypatch, on_call):
    """Wrap UnifiedModel.forward; ``on_call(n)`` runs before call n (1-based)
    and may raise or return a replacement loss multiplier."""
    from ucm.model.model import UnifiedModel
    real = UnifiedModel.forward
    calls = {"n": 0}

    def wrapped(self, *a, **k):
        calls["n"] += 1
        act = on_call(calls["n"])
        out = real(self, *a, **k)
        if act == "nan":
            out.loss = out.loss * float("nan")
        return out

    monkeypatch.setattr(UnifiedModel, "forward", wrapped)
    return calls


@pytest.fixture()
def full6(data_dir: Path, tmp_path: Path) -> Path:
    m, t = _tiny(steps=6, ckpt_every=2, keep_ckpts=5)
    run = tmp_path / "full6"
    TB.train(m, t, data_dir, run, verbose=False)
    return run


def test_keyboard_interrupt_mid_step_checkpoint_is_exact_resume_point(data_dir: Path, tmp_path: Path, full6: Path,
                                                                    monkeypatch):
    """T1: a KeyboardInterrupt inside step 4 (batch already drawn) rolls the
    loaders and RNG back, so the checkpoint at step 3 resumes bit-identically."""
    m, t = _tiny(steps=6, ckpt_every=2, keep_ckpts=5)
    run = tmp_path / "kbd"

    def boom(n):
        if n == 4:
            raise KeyboardInterrupt
    _patch_forward(monkeypatch, boom)
    s = TB.train(m, t, data_dir, run, verbose=False)
    monkeypatch.undo()
    assert s["status"] == "interrupted" and s["step"] == 3
    p3 = torch.load(run / "ckpt" / "last.pt", weights_only=False)
    assert p3["step"] == 3 and p3["loaders"]["batches"] == 3
    TB.train(m, t, data_dir, run, resume="", verbose=False)
    assert _losses(run) == _losses(full6)
    _params_equal(torch.load(full6 / "ckpt" / "last.pt", weights_only=False),
                  torch.load(run / "ckpt" / "last.pt", weights_only=False))


def test_sigint_stops_at_the_step_boundary_and_resumes_bit_identically(data_dir: Path, tmp_path: Path,
                                                                       full6: Path, monkeypatch):
    """T1: a real SIGINT during step 4 lets step 4 finish, writes the step-4
    checkpoint and the resumed run equals the uninterrupted one."""
    import os
    import signal
    m, t = _tiny(steps=6, ckpt_every=2, keep_ckpts=5)
    run = tmp_path / "sig"

    def ctrl_c(n):
        if n == 4:
            os.kill(os.getpid(), signal.SIGINT)
    _patch_forward(monkeypatch, ctrl_c)
    s = TB.train(m, t, data_dir, run, verbose=False)
    monkeypatch.undo()
    assert s["status"] == "interrupted" and s["step"] == 4
    assert json.loads((run / "manifest.json").read_text())["status"] == "interrupted"
    p4 = torch.load(run / "ckpt" / "last.pt", weights_only=False)
    _params_equal(torch.load(full6 / "ckpt" / "step-0000004.pt", weights_only=False), p4)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler   # handler restored
    TB.train(m, t, data_dir, run, resume="", verbose=False)
    assert _losses(run) == _losses(full6)
    _params_equal(torch.load(full6 / "ckpt" / "last.pt", weights_only=False),
                  torch.load(run / "ckpt" / "last.pt", weights_only=False))


def test_crash_marks_manifest_and_writes_emergency_checkpoint(data_dir: Path, tmp_path: Path, full6: Path,
                                                              monkeypatch):
    """T2: a non-finite loss at step 5 sets status "crashed" with the error,
    writes an exact step-4 emergency checkpoint and re-raises."""
    m, t = _tiny(steps=6, ckpt_every=3, keep_ckpts=5)
    run = tmp_path / "crash"
    _patch_forward(monkeypatch, lambda n: "nan" if n == 5 else None)
    with pytest.raises(FloatingPointError):
        TB.train(m, t, data_dir, run, verbose=False)
    monkeypatch.undo()
    man = json.loads((run / "manifest.json").read_text())
    assert man["status"] == "crashed" and "non-finite loss" in man["error"]
    assert man["final"]["step"] == 4 and man["emergency_ckpt"].endswith("step-0000004.pt")
    p4 = torch.load(run / "ckpt" / "last.pt", weights_only=False)
    _params_equal(torch.load(full6 / "ckpt" / "step-0000004.pt", weights_only=False), p4)
    # the emergency checkpoint is an exact resume point
    TB.train(m, t, data_dir, run, resume="", verbose=False)
    assert json.loads((run / "manifest.json").read_text())["status"] == "completed"
    _params_equal(torch.load(full6 / "ckpt" / "last.pt", weights_only=False),
                  torch.load(run / "ckpt" / "last.pt", weights_only=False))


def test_resume_from_older_checkpoint_refuses_or_branches(data_dir: Path, tmp_path: Path):
    """T3: resuming from step 6 of a run that reached step 10 never deletes or
    mixes checkpoints and logs: refused without a branch, a new run
    directory with one."""
    m, t = _tiny(steps=10, ckpt_every=2, keep_ckpts=3)
    run = tmp_path / "r"
    TB.train(m, t, data_dir, run, verbose=False)
    before = sorted(p.name for p in (run / "ckpt").glob("*.pt"))
    log_before = (run / "logs" / "train.jsonl").read_text()
    assert before == ["last.pt", "step-0000006.pt", "step-0000008.pt", "step-0000010.pt"]
    old = str(run / "ckpt" / "step-0000006.pt")
    m2, t2 = _tiny(steps=9, ckpt_every=2, keep_ckpts=3)
    with pytest.raises(ValueError, match="--branch"):
        TB.train(m2, t2, data_dir, run, resume=old, verbose=False)
    assert TB.main(["--data", str(data_dir), "--out", str(run), "--resume", old, "--steps", "9"]) == 2
    assert sorted(p.name for p in (run / "ckpt").glob("*.pt")) == before
    assert (run / "logs" / "train.jsonl").read_text() == log_before
    s = TB.train(m2, t2, data_dir, run, resume=old, verbose=False, branch="b9")
    br = run / "branches" / "b9"
    assert s["status"] == "completed" and s["step"] == 9 and Path(s["out"]) == br
    assert sorted(p.name for p in (run / "ckpt").glob("*.pt")) == before          # original run untouched
    assert (run / "logs" / "train.jsonl").read_text() == log_before
    assert [r["step"] for r in _log(br) if "loss" in r] == [7, 8, 9]
    assert json.loads((br / "manifest.json").read_text())["resumed_from"] == old
    assert torch.load(br / "ckpt" / "last.pt", weights_only=False)["step"] == 9
    with pytest.raises(ValueError):
        TB.train(m2, t2, data_dir, run, resume=old, verbose=False, branch="../x")


def test_resume_sets_aside_log_records_beyond_the_checkpoint(data_dir: Path, tmp_path: Path):
    """T3: log records written after the last checkpoint (a killed process)
    are moved aside, so the resumed log holds every step once."""
    import shutil
    m, t = _tiny(steps=4, ckpt_every=2, keep_ckpts=5)
    run = tmp_path / "killed"
    TB.train(m, t, data_dir, run, verbose=False)
    (run / "ckpt" / "step-0000004.pt").unlink()
    shutil.copyfile(run / "ckpt" / "step-0000002.pt", run / "ckpt" / "last.pt")   # as if killed before ckpt 4
    TB.train(m, t, data_dir, run, resume="", verbose=False)
    assert [r["step"] for r in _log(run) if "loss" in r] == [1, 2, 3, 4]
    stale = run / "logs" / "train.jsonl.stale-0000002"
    assert [json.loads(x)["step"] for x in stale.read_text().splitlines() if "loss" in json.loads(x)] == [3, 4]


def test_alignment_drops_sentences_whose_mentions_are_cut(data_dir: Path):
    """T5: a sentence whose object mention ends past align_max_bytes is not
    supervised; one whose mentions fit is kept even when its tail is cut."""
    t = TRAIN_FACTS[0]                                     # Alpha City, P17, Gammaland
    filler = " which is a rather long filler clause" * 3
    cut = "Alpha City" + filler + " lies in Gammaland."
    keep = "Alpha City lies in Gammaland" + filler + "."
    nospan = "Alpha City" + filler + " is in Gammaland!"
    rows = [json.loads(x) for x in (data_dir / "align" / "alignments.jsonl").read_text().splitlines()]

    def rec(sentence, spans=True):
        r = {"sentence": sentence, "subject": t[0], "subject_label": t[1], "property": t[2], "object": t[3],
             "object_label": t[4], "split": "train", "role": "train", "article": t[1], "wiki_split": "train"}
        if spans:
            o = sentence.index("Gammaland")
            r.update(subject_span=[0, 10], object_span=[o, o + len("Gammaland")])
        return r

    _jsonl(data_dir / "align" / "alignments.jsonl", rows + [rec(cut), rec(keep), rec(nospan, spans=False)])
    max_bytes = 64
    assert len(cut.encode()) > max_bytes and cut.index("Gammaland") + 9 > max_bytes
    assert keep.index("Gammaland") + 9 <= max_bytes < len(keep.encode())
    ld = D.AlignmentLoader(data_dir, reason.make_codebooks(128), 6, 4, max_bytes, seed=1)
    texts = {ex["text"] for ex in ld.sentences}
    assert keep in texts and cut not in texts and nospan not in texts
    assert ld.stats["align_dropped_truncated"] == 2
