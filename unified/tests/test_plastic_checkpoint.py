"""Tests of PREREG.md Amendment 6: arm D's plastic loop is recomputed in segments during backward.

``PlasticLayer.forward`` (``ucm.model.core``) with ``plastic_grad_through_F`` and the gradient enabled runs the loop
over T in segments of ``config.PLASTIC_CHECKPOINT_SEGMENT`` steps under ``torch.utils.checkpoint`` (non-reentrant):
only each segment's starting F and its inputs and outputs are kept, and every segment is recomputed in backward
with the same ops in the same order. These tests check that the values and every gradient are bit-identical to
the full-storage loop (segment 0) on CPU, that far fewer bytes are saved for backward, that nothing else uses
the recompute, that no config hash changes, and the D-only probe re-time and the plan check.

Synthetic data only (``test_train.make_data_dir`` in ``tmp_path``); tiny / smoke presets and s1-like *shapes* of
the plastic layer alone (never the s1 model, never real data); dev seeds >= 900 (PREREG.md HARD RULE). Every
number printed here is a dev measurement: dev/smoke, not study.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import torch
from torch import nn

from test_train import make_data_dir
from ucm import experiments_s1 as X
from ucm import probe as PR
from ucm.model import config as MC
from ucm.model import core as C
from ucm.model.config import ModelConfig
from ucm.model.model import UnifiedModel
from ucm.reason import make_codebooks
from ucm.train import local_rules as LR
from ucm.train import train_bp as TB
from ucm.train import train_hybrid as H

SEED = 900
UNIFIED = Path(__file__).resolve().parents[1]
LOCAL = UNIFIED / "scripts" / "local_s1.sh"
DEV = "[dev/smoke, not study]"


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return make_data_dir(tmp_path / "data")


def _d_configs(**train):
    """Arm D's tiny configs with T not divisible by 16 (text 37 patches, physics 20 steps)."""
    t = dict(steps=4, seed=SEED, text_batch=2, text_seq_patches=37, phys_batch=2, phys_seq_len=20,
             phys_episode_steps=40, phys_train_episodes=3, align_batch=4, align_max_bytes=48, log_every=1,
             ckpt_every=100, warmup_steps=1, val_every=0)
    t.update(train)
    return H.hybrid_model_config(ModelConfig.preset("tiny")), TB.TrainConfig.preset("tiny", **t)


def _d_setup(data_dir: Path, tmp_path: Path, **train):
    """Arm D's model (W_slow drawn away from 0 so that F moves from the first step), bank, batch and configs."""
    m, t = _d_configs(**train)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    with torch.no_grad():
        for level in model.core.levels:
            nn.init.normal_(level.plastic.W_slow, std=0.3)
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    bank = TB.build_training_bank(data_dir, cb)
    batcher = TB.build_batcher(m, t, data_dir, tmp_path / "cache", cb)
    return model, bank, batcher.next_batch(), t


def _ctx(model, bank, tcfg):
    return LR.StepContext(model=model, bank=bank, device=torch.device("cpu"), amp_on=False, scaler=None, tcfg=tcfg,
                          rule_config={}, step=0)


def _d_step(model, bank, batch, tcfg, segment: int, micro: int = 1, carry=None):
    """One arm-D backprop step (``bp_step``, or its K2 micro-batched form) with the given segment: (loss,
    {name: grad}, the returned carry)."""
    model.zero_grad(set_to_none=True)
    with C.plastic_checkpoint_segment(segment):
        res = X.step_fn_for("hybrid", micro)(_ctx(model, bank, tcfg), batch, carry, False)
    grads = {n: p.grad.clone() for n, p in model.named_parameters() if p.grad is not None}
    return res.loss.clone(), grads, res.state


def _assert_same(a, b):
    la, ga, _ = a
    lb, gb, _ = b
    assert torch.equal(la, lb), (float(la), float(lb))
    assert set(ga) == set(gb) and ga
    bad = [n for n in ga if not torch.equal(ga[n], gb[n])]
    assert not bad, bad


# =========================================================================== exactness

def test_segment_setting_is_recorded_and_restored():
    assert MC.PLASTIC_CHECKPOINT_SEGMENT == 16
    assert C.plastic_checkpoint_mode() == {"amendment": 6, "segment": 16}
    with C.plastic_checkpoint_segment(0):
        assert C.plastic_checkpoint_mode() == {"amendment": 6, "segment": 0}
    assert MC.PLASTIC_CHECKPOINT_SEGMENT == 16
    with pytest.raises(ValueError):
        with C.plastic_checkpoint_segment(-1):
            pass


@pytest.mark.parametrize("T", [37, 16, 5, 1])
def test_plastic_layer_values_and_gradients_are_bit_identical(T: int):
    """The layer alone: post, F_T, the norms and the gradients of pre, F0, W_slow, eta and lambda are equal for
    segments 16, 5 and the full loop, with T divisible by S, not divisible, shorter than S and 1."""
    torch.manual_seed(SEED)
    cfg = H.hybrid_model_config(ModelConfig.preset("tiny"))
    layer = C.PlasticLayer(cfg)
    with torch.no_grad():
        layer.W_slow.normal_(0, 0.3)
    B, M, Cw = 3, cfg.n_columns, cfg.column_width
    pre0, F00 = torch.randn(B, T, M * Cw), 0.1 * torch.randn(B, M, Cw, Cw)
    m, active = torch.rand(B, T), torch.rand(B, T, M) > 0.4
    w = torch.linspace(-1, 1, M * Cw)

    def run(segment: int):
        layer.zero_grad(set_to_none=True)
        pre, F0 = pre0.clone().requires_grad_(True), F00.clone().requires_grad_(True)
        with C.plastic_checkpoint_segment(segment):
            post, FT, norm = layer(pre, F0, m, active)
        loss = (post * w).sum() + (FT ** 2).sum() + norm.sum()
        loss.backward()
        return [loss, post, FT, norm, pre.grad, F0.grad, layer.W_slow.grad, layer.eta_raw.grad, layer.lambda_raw.grad]

    full = run(0)
    assert all(t is not None for t in full) and float(full[7].abs()) > 0 and float(full[8].abs()) > 0
    for segment in (16, 5):
        got = run(segment)
        assert all(torch.equal(a, b) for a, b in zip(full, got)), segment


def test_d_loss_and_every_parameter_gradient_are_bit_identical(data_dir: Path, tmp_path: Path):
    """The whole arm-D step (``bp_step``) on a batch with T = 37 and 20 (not divisible by 16): the loss and every
    parameter gradient, eta and lambda of every level included, are torch.equal for segment 16 and the full loop;
    also from a carried state (nonzero F0)."""
    model, bank, batch, t = _d_setup(data_dir, tmp_path)
    full = _d_step(model, bank, batch, t, 0)
    seg = _d_step(model, bank, batch, t, 16)
    _assert_same(full, seg)
    for level in range(len(model.core.levels)):
        for name in ("eta_raw", "lambda_raw"):
            g = full[1][f"core.levels.{level}.plastic.{name}"]
            assert float(g.abs()) > 0                                       # learnable rates get a gradient
    carry = {k: v.detach() for k, v in full[2].items()}
    assert any(float(F.abs().sum()) > 0 for st in carry.values() for F in st.F)
    _assert_same(_d_step(model, bank, batch, t, 0, carry=carry), _d_step(model, bank, batch, t, 16, carry=carry))


def test_d_step_with_two_micro_batches_is_bit_identical(data_dir: Path, tmp_path: Path):
    """Contingency K2: the micro-batched arm-D step gives the same loss and gradients with and without segments."""
    model, bank, batch, t = _d_setup(data_dir, tmp_path)
    _assert_same(_d_step(model, bank, batch, t, 0, micro=2), _d_step(model, bank, batch, t, 16, micro=2))


def test_d_training_steps_are_identical(data_dir: Path, tmp_path: Path):
    """Four arm-D training steps through the real trainer: the logged loss trace, the final parameters, the
    optimizer state and the carried F are equal with segment 16 and the full loop; the manifest records the
    segment ("plastic_checkpoint"), and no config, rule config or checkpoint field carries it."""
    m, t = _d_configs()
    runs = {}
    for segment in (0, 16):
        with C.plastic_checkpoint_segment(segment):
            runs[segment] = tmp_path / f"dev-hybrid-s{segment}"
            s = H.train(m, t, data_dir, runs[segment], argv=["test"], verbose=False)
        assert s["status"] == "completed" and s["step"] == 4

    def losses(run: Path):
        recs = [json.loads(x) for x in (run / "logs" / "train.jsonl").read_text().splitlines()]
        return [(r["step"], r["loss"], r.get("losses")) for r in recs if not r.get("header")]

    assert losses(runs[0]) == losses(runs[16]) and len(losses(runs[0])) == 4
    a = torch.load(runs[0] / "ckpt" / "last.pt", weights_only=False)
    b = torch.load(runs[16] / "ckpt" / "last.pt", weights_only=False)
    assert set(a["model_state"]) == set(b["model_state"])
    assert all(torch.equal(a["model_state"][k], b["model_state"][k]) for k in a["model_state"])
    for sa, sb in zip(a["optimizer"]["state"].values(), b["optimizer"]["state"].values()):
        assert all(torch.equal(sa[k], sb[k]) for k in sa if torch.is_tensor(sa[k]))
    for k in a["carry_state"]:
        for Fa, Fb in zip(a["carry_state"][k]["F"], b["carry_state"][k]["F"]):
            assert torch.equal(Fa, Fb)
    assert a["model_config"] == b["model_config"] and "segment" not in json.dumps(a["model_config"])
    assert not any("checkpoint_segment" in k or "plastic_checkpoint" in k for k in a["model_state"])
    for seg, run in runs.items():
        man = json.loads((run / "manifest.json").read_text())
        assert man["plastic_checkpoint"] == {"amendment": 6, "segment": seg, "applies": True}
        assert "plastic_checkpoint" not in json.loads((run / "config.json").read_text())["model"]
    assert (json.loads((runs[0] / "config.json").read_text())
            == json.loads((runs[16] / "config.json").read_text()))


def test_resume_of_a_run_from_before_amendment_6(data_dir: Path, tmp_path: Path):
    """A checkpoint and a manifest without "plastic_checkpoint" (as written before the amendment) resume: the
    resumed run equals the uninterrupted one bit for bit and its manifest gains the record."""
    m, t = _d_configs()
    whole = tmp_path / "dev-whole"
    with C.plastic_checkpoint_segment(0):                                   # the loop of before the amendment
        H.train(m, t, data_dir, whole, argv=["test"], verbose=False)
    part = tmp_path / "dev-part"
    with C.plastic_checkpoint_segment(0):
        H.train(m, t, data_dir, part, argv=["test"], verbose=False, stop_after=2)
    man = json.loads((part / "manifest.json").read_text())
    man.pop("plastic_checkpoint")
    (part / "manifest.json").write_text(json.dumps(man))
    s = H.train(m, t, data_dir, part, argv=["test"], verbose=False, resume="last")
    assert s["status"] == "completed" and s["step"] == 4
    a = torch.load(whole / "ckpt" / "last.pt", weights_only=False)["model_state"]
    b = torch.load(part / "ckpt" / "last.pt", weights_only=False)["model_state"]
    assert all(torch.equal(a[k], b[k]) for k in a)
    assert json.loads((part / "manifest.json").read_text())["plastic_checkpoint"]["segment"] == 16
    model, _ = UnifiedModel.load_checkpoint(str(part / "ckpt" / "last.pt"))
    assert model.cfg.plastic_grad_through_F and model.cfg.to_dict() == m.to_dict()


#: config.json sha256 and shared-config sha256 of every arm and preset, recorded with the code of before
#: Amendment 6 (seed 900, ``build_plans``; s1 with amp): Amendment 6 changes no config and no config hash.
RECORDED = {
    ('tiny', False, 'A'): ('3de3bfacce38ae5849979d063299ad32ad233addd0a5c001ee03dfc0528a2867',
        'dbaea4bc6b64be645579e653df4df1c01f7bf6f1fd0f61e5456e99b6b09d98b6'),
    ('tiny', False, 'B'): ('cb2dd54c9ae991511e983286494213ff689c57bdb6a03ce70fd0de2b8dae617b',
        'dbaea4bc6b64be645579e653df4df1c01f7bf6f1fd0f61e5456e99b6b09d98b6'),
    ('tiny', False, 'C'): ('34626393906d947fb17f23b9db9fc956a29840bf1174e27971a54139c4db065a',
        'dbaea4bc6b64be645579e653df4df1c01f7bf6f1fd0f61e5456e99b6b09d98b6'),
    ('tiny', False, 'D'): ('9effa2adfef37eb369dee7b90301fd039778c14edf9726b3fa2be60b57bb06d6',
        'dbaea4bc6b64be645579e653df4df1c01f7bf6f1fd0f61e5456e99b6b09d98b6'),
    ('tiny', True, 'A'): ('1f43c98d1c0369abb293a84dc3c6f4bfb41af89cae69a09d2964839c7aa48a74',
        '673a66474ff2d968c52a773883ee519e00c3da33368579f2fe2ec79553ab4d5a'),
    ('tiny', True, 'B'): ('aebb0ea483848d0515c41165f0335baf3d3582b02107dfd99cf2035783eae8ed',
        '673a66474ff2d968c52a773883ee519e00c3da33368579f2fe2ec79553ab4d5a'),
    ('tiny', True, 'C'): ('95acaa611c6fa37f6c12395a30c8e186264dac71cd36c6c8ba41e0ba82a2b4e2',
        '673a66474ff2d968c52a773883ee519e00c3da33368579f2fe2ec79553ab4d5a'),
    ('tiny', True, 'D'): ('01be800b358be7a8a90119927739571875f5ba6510179756b154be1865058669',
        '673a66474ff2d968c52a773883ee519e00c3da33368579f2fe2ec79553ab4d5a'),
    ('smoke', False, 'A'): ('f5e1cbf504af734eed2017881012d99b4b4c9b99afc31171b2e19118a1f14332',
        '05800bf43a92b9e095ad615610e8b10d918fc5730be26c31aa433d86239f4250'),
    ('smoke', False, 'B'): ('00f8a8455003d16d21da768bc3d5558fb4c847248c516bcbcb09de119e984067',
        '05800bf43a92b9e095ad615610e8b10d918fc5730be26c31aa433d86239f4250'),
    ('smoke', False, 'C'): ('892aa911aeb02439bb7768460ed0db9ed7b528328f6afb89d311154ff9c51cf2',
        '05800bf43a92b9e095ad615610e8b10d918fc5730be26c31aa433d86239f4250'),
    ('smoke', False, 'D'): ('f8e0a9cc2e685d6657e945d7f064e44786868069a21b99ba3f3b293ddde89369',
        '05800bf43a92b9e095ad615610e8b10d918fc5730be26c31aa433d86239f4250'),
    ('smoke', True, 'A'): ('187a8ddd79313a645c4af0e9769104f16173db88db88d5ac7a75e409956a2956',
        '4941b4cc81b87ae5bb62708cc358ce6567f7e1fd05e66016fc3670488ebcf58e'),
    ('smoke', True, 'B'): ('865fd03b9f5f63ec8617c5133b8f6b6878a63fd4073640816da65c830787d545',
        '4941b4cc81b87ae5bb62708cc358ce6567f7e1fd05e66016fc3670488ebcf58e'),
    ('smoke', True, 'C'): ('3aa1c74738df66bbf629a4f0c45eeb81e711f9bc6aa324bb78fdb5f5e16705ec',
        '4941b4cc81b87ae5bb62708cc358ce6567f7e1fd05e66016fc3670488ebcf58e'),
    ('smoke', True, 'D'): ('71cdada8dbabac5e209a4a9fcb8f27c58530afdffe2db87f0e0befdf8aaf60f1',
        '4941b4cc81b87ae5bb62708cc358ce6567f7e1fd05e66016fc3670488ebcf58e'),
    ('s1', False, 'A'): ('fbb2fe7c69a8c2092e7b25237cd38b9a8c232f4219e725d69f0170179aa97b5f',
        '938df2cd5cd2fcdd7547fec8a21fda6b26151b0b99b644fa655f9360fd672545'),
    ('s1', False, 'B'): ('15f02c429f098ee06616083ef9aec27651b7c1411a59ca0d1dd34c6bae6846ca',
        '938df2cd5cd2fcdd7547fec8a21fda6b26151b0b99b644fa655f9360fd672545'),
    ('s1', False, 'C'): ('d341a083f6254b5350a300993fdc3acbff620a4d3983a6680e0f74a7d0052ea7',
        '938df2cd5cd2fcdd7547fec8a21fda6b26151b0b99b644fa655f9360fd672545'),
    ('s1', False, 'D'): ('1cf1a4c2bf642485bf547a6ec773b68d5cbcbae7593bf9349035c8789c11853d',
        '938df2cd5cd2fcdd7547fec8a21fda6b26151b0b99b644fa655f9360fd672545'),
    ('s1', True, 'A'): ('ef0b5ab30ca1ca2e338342494b53b32818c4f823731340fe4a4abde910303924',
        'fddca839d27b45f24c44fef551fb67c5f54c9ea4147384ce8f3445c487c51042'),
    ('s1', True, 'B'): ('9bd77a1dfc24e5e6cbb812fc135b1409fbf6745389c7a05024b07b2d79945ac3',
        'fddca839d27b45f24c44fef551fb67c5f54c9ea4147384ce8f3445c487c51042'),
    ('s1', True, 'C'): ('ed51c569cee9ca2850857e2990efa813cabd700436bc3c281b432d2f59aa0bf3',
        'fddca839d27b45f24c44fef551fb67c5f54c9ea4147384ce8f3445c487c51042'),
    ('s1', True, 'D'): ('d298078a9dfd806756b5771bed22ac0c1bbf561bd6fa6580013e1e83eb06abd2',
        'fddca839d27b45f24c44fef551fb67c5f54c9ea4147384ce8f3445c487c51042'),
}


def test_config_hashes_of_every_arm_are_unchanged(tmp_path: Path):
    """No ModelConfig or TrainConfig field was added: config.json and the shared-config hash of every arm and
    preset are those recorded before Amendment 6, whatever the segment."""
    for segment in (16, 0, 5):
        with C.plastic_checkpoint_segment(segment):
            for (cfg, study, arm), (full, shared) in RECORDED.items():
                p = X.build_plans(cfg, [arm], [SEED], tmp_path, amp=(cfg == "s1"), study=study)[0]
                assert X.canonical_sha256(p.config_dict()) == full, (cfg, study, arm, segment)
                assert X.shared_config_sha256(p.config_dict()) == shared, (cfg, study, arm, segment)
    assert "plastic_checkpoint_segment" not in {f for f in ModelConfig().to_dict()}


def test_mutation_of_the_recompute_is_caught(data_dir: Path, tmp_path: Path, monkeypatch):
    """Sensitivity of the equality tests: a recompute that starts a segment from a wrong F (shifted by 0.01; the
    forward is untouched) leaves the loss equal but changes gradients, and the equality check fails."""
    model, bank, batch, t = _d_setup(data_dir, tmp_path)
    full = _d_step(model, bank, batch, t, 0)
    real = C.PlasticLayer._steps

    def broken(self, pre, F, m, active):
        if torch._C._current_graph_task_id() != -1:                         # inside backward: the recompute
            F = F + 0.01
        return real(self, pre, F, m, active)

    monkeypatch.setattr(C.PlasticLayer, "_steps", broken)
    seg = _d_step(model, bank, batch, t, 16)
    assert torch.equal(full[0], seg[0])                                      # the forward is unchanged
    with pytest.raises(AssertionError):
        _assert_same(full, seg)


# =========================================================================== memory

def _saved_bytes(fn, monkeypatch) -> int:
    """Bytes of the distinct storages kept for backward while ``fn()`` runs: every tensor the autograd graph
    saves outside a checkpointed segment (``saved_tensors_hooks``) plus every tensor argument of a checkpointed
    segment (its starting F and inputs, kept for the recompute). Every counted tensor is kept alive until the
    end, so storage addresses are unique."""
    seen: dict[int, int] = {}
    keep: list[torch.Tensor] = []

    def pack(x):
        st = x.untyped_storage()
        seen[st.data_ptr()] = st.nbytes()
        keep.append(x)
        return x

    real = torch.utils.checkpoint.checkpoint

    def spy(f, *args, **kw):
        for a in args:
            if torch.is_tensor(a):
                pack(a)
        return real(f, *args, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(torch.utils.checkpoint, "checkpoint", spy)
        with torch.autograd.graph.saved_tensors_hooks(pack, lambda x: x):
            out = fn()
    del out, keep
    return sum(seen.values())


def _layer_saved(monkeypatch, M: int, Cw: int, B: int, T: int, segment: int) -> int:
    cfg = H.hybrid_model_config(ModelConfig.preset("tiny", n_columns=M, column_width=Cw, d_model=M * Cw))
    torch.manual_seed(SEED)
    layer = C.PlasticLayer(cfg)
    with torch.no_grad():
        layer.W_slow.normal_(0, 0.3)
    pre = torch.randn(B, T, M * Cw, requires_grad=True)
    F0 = torch.zeros(B, M, Cw, Cw)
    m, active = torch.rand(B, T), torch.rand(B, T, M) > 0.5
    with C.plastic_checkpoint_segment(segment):
        return _saved_bytes(lambda: layer(pre, F0, m, active), monkeypatch)


def test_segments_save_far_fewer_bytes_than_the_full_loop(data_dir: Path, tmp_path: Path, monkeypatch):
    """The plastic layer at T = 64 keeps at most 1/8 of the full loop's bytes for backward with segments of 16;
    the whole tiny arm-D forward keeps fewer bytes too."""
    full = _layer_saved(monkeypatch, 4, 16, 2, 64, 0)
    seg = _layer_saved(monkeypatch, 4, 16, 2, 64, 16)
    assert seg * 8 <= full, (seg, full)
    model, bank, batch, t = _d_setup(data_dir, tmp_path)

    def fwd(segment):
        with C.plastic_checkpoint_segment(segment):
            return _saved_bytes(lambda: model(batch, memory=bank).loss, monkeypatch)

    assert fwd(16) < fwd(0)


def test_dev_measurement_of_saved_bytes_at_smoke_and_s1_like_shapes(data_dir: Path, tmp_path: Path, monkeypatch,
                                                                    capsys):
    """Dev measurement (dev/smoke, not study; CPU, small batch): bytes kept for backward by the plastic layer
    alone at the smoke and s1 shapes (M x C, T of the text stream) and by the whole smoke arm-D forward on the
    synthetic test data, full loop against segments of 16. Printed (pytest -s); bounded loosely."""
    lines = []
    for name, (M, Cw, T) in {"smoke": (8, 32, 64), "s1": (16, 40, 256)}.items():
        full = _layer_saved(monkeypatch, M, Cw, 2, T, 0)
        seg = _layer_saved(monkeypatch, M, Cw, 2, T, 16)
        assert seg * 8 <= full
        lines.append(f"{DEV} plastic layer, {name} shape (B=2, T={T}, M={M}, C={Cw}), one level: full loop "
                     f"{full / 2 ** 20:.1f} MB, segments of 16 {seg / 2 ** 20:.1f} MB saved for backward "
                     f"({full / seg:.0f}x less)")
    m = H.hybrid_model_config(ModelConfig.preset("smoke"))
    t = TB.TrainConfig.preset("smoke", seed=SEED, text_batch=2, phys_batch=2, align_batch=2, phys_train_episodes=3,
                              val_every=0)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    with torch.no_grad():
        for level in model.core.levels:
            nn.init.normal_(level.plastic.W_slow, std=0.3)
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    bank = TB.build_training_bank(data_dir, cb)
    batch = TB.build_batcher(m, t, data_dir, tmp_path / "cache-smoke", cb).next_batch()
    got = {}
    for segment in (0, 16):
        with C.plastic_checkpoint_segment(segment):
            got[segment] = _saved_bytes(lambda: model(batch, memory=bank).loss, monkeypatch)
    assert got[16] < got[0]
    lines.append(f"{DEV} whole smoke arm-D forward (text 2 x 64 patches, physics 2 x 32 steps, align 2; synthetic "
                 f"test data): full loop {got[0] / 2 ** 20:.1f} MB, segments of 16 {got[16] / 2 ** 20:.1f} MB saved "
                 f"for backward ({got[0] / got[16]:.1f}x less)")
    with capsys.disabled():
        print("\n" + "\n".join(lines))


# =========================================================================== who uses the recompute

def test_only_the_training_time_backward_of_arm_d_uses_the_recompute(data_dir: Path, tmp_path: Path, monkeypatch):
    """Evaluation (no_grad, eval mode), the step / session mode and the training steps of arms A, B and C never
    call ``torch.utils.checkpoint``; arm D's training step does (once per segment and level)."""
    calls: list[int] = []
    real = torch.utils.checkpoint.checkpoint

    def spy(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(torch.utils.checkpoint, "checkpoint", spy)
    model, bank, batch, t = _d_setup(data_dir, tmp_path)
    model.eval()
    with torch.no_grad():
        model(batch, memory=bank, with_diagnostics=True)
    model.train()
    with torch.no_grad():
        model(batch, memory=bank)
    layer = model.core.levels[0].plastic
    B, H_ = 2, model.cfg.n_columns * model.cfg.column_width
    F = torch.zeros(B, model.cfg.n_columns, model.cfg.column_width, model.cfg.column_width)
    layer.step(torch.randn(B, H_), F, torch.rand(B), torch.ones(B, model.cfg.n_columns, dtype=torch.bool))
    state = model.core.init_state(B, torch.device("cpu"))
    model.core.step(state, torch.randn(B, model.cfg.d_model))
    assert calls == []
    for arm in ("A", "B", "C"):
        plan = X.build_plans("tiny", [arm], [SEED], tmp_path / "plans")[0]
        torch.manual_seed(SEED)
        am = UnifiedModel(plan.mcfg)
        cb = make_codebooks(plan.mcfg.hv_dim, seed=plan.mcfg.hv_seed, kind=plan.mcfg.hv_kind)
        ab = TB.build_training_bank(data_dir, cb)
        abatch = TB.build_batcher(plan.mcfg, plan.tcfg, data_dir, tmp_path / f"cache-{arm}", cb).next_batch()
        ctx = LR.StepContext(model=am, bank=ab, device=torch.device("cpu"), amp_on=False, scaler=None,
                             tcfg=plan.tcfg, rule_config=dict(plan.rule_config), step=0)
        X.step_fn_for(plan.rule)(ctx, abatch, None, True)
    assert calls == []
    _d_step(model, bank, batch, t, 16)
    levels, text_T = len(model.core.levels), t.text_seq_patches
    assert len(calls) >= levels * -(-text_T // 16)                          # text stream: ceil(37 / 16) per level


# =========================================================================== probe: re-time of arm D

def _stand_in_s1(monkeypatch) -> None:
    from test_amendment1 import _stand_in_s1 as stand_in
    stand_in(monkeypatch)
    monkeypatch.setattr(PR, "DEFAULT_STEPS", 4)
    monkeypatch.setattr(PR, "DEFAULT_WARMUP", 1)


def _a5_probe(gpu=None) -> dict:
    """A probe.json made with the code of Amendment 5 (no "plastic_checkpoint") on this CPU, 4/1 steps."""
    from test_amendment1 import _probe

    pr = _probe(gpu, {"A": 4.3, "B": {4: 31.4, 8: 53.7, 16: 99.0}, "C": 5.0, "D": 101.95})
    pr.pop("plastic_checkpoint")
    pr.update(steps=4, warmup=1, seed=SEED, total_mem_mb=None)
    return pr


def _study_manifest(tmp_path: Path) -> Path:
    study = tmp_path / "s1-data"
    study.mkdir(exist_ok=True)
    (study / "manifest.json").write_text(json.dumps({"small": False, "steps": {"evalsets": {"facts_train": 40}}}))
    return study


def _a5_probe_on(data_dir: Path, study: Path | None, gpu=None, **over) -> dict:
    """``_a5_probe`` with the conditions a CPU probe without amp records: device, amp, the dev data's manifest
    hash and the study fact count with its source (what ``--arms D`` must match); ``over`` replaces some."""
    pr = _a5_probe(gpu)
    n, src = PR.study_facts(study)
    pr.update(device="cpu", amp="none", data_manifest_sha256=X.sha256_file(data_dir / "manifest.json"),
              memory_bank={"study_facts_train": n, "source": src, "storage": "int8"})
    pr.update(over)
    return pr


def test_probe_arms_d_retimes_only_d_and_merges_it(tmp_path: Path, data_dir: Path, monkeypatch, capsys):
    _stand_in_s1(monkeypatch)
    real = X._step_fn
    rules: list[str] = []

    def spy(rule):
        fn = real(rule)

        def step(ctx, batch, carry, with_diag):
            rules.append(rule)
            assert ctx.model.cfg.plastic_grad_through_F
            return fn(ctx, batch, carry, with_diag)
        return step

    monkeypatch.setattr(X, "_step_fn", spy)
    out = tmp_path / "dev-probe-cpu"
    out.mkdir()
    study = _study_manifest(tmp_path)
    before = _a5_probe_on(data_dir, study)
    X.write_json(out / "probe.json", before)
    res = PR.run_probe(data_dir, out, device="cpu", amp=False, configs=("s1",), arms=["D"], steps=4, warmup=1,
                       study_data=study)
    assert rules == ["hybrid"] * 4                                           # only D's step was timed
    pj = json.loads((out / "probe.json").read_text())
    assert pj == json.loads(json.dumps(res))
    assert pj["plastic_checkpoint"] == {"s1": {"amendment": 6, "segment": 16}}
    assert pj["retimed"]["arms"] == ["D"] and pj["retimed"]["configs"] == ["s1"] and pj["retimed"]["amendment"] == 6
    # the conditions D was re-timed under are recorded (and equal the base's)
    assert {k: pj["retimed"][k] for k in ("device", "amp", "data_manifest_sha256", "study_facts_train")} == \
        {"device": "cpu", "amp": "none", "data_manifest_sha256": before["data_manifest_sha256"], "study_facts_train": 40}
    assert "study data manifest" in pj["retimed"]["study_facts_source"]
    d = pj["configs"]["s1"]["variants"]["D"]
    assert d["arm"] == "D" and d["steps_measured"] == 3 and d["s_per_step"] != 101.95 and d["micro_batches"] == 1
    # everything else is kept exactly as it was
    for k, v in before.items():
        if k != "configs":
            assert pj[k] == v, k
    assert pj["configs"]["smoke"] == before["configs"]["smoke"]
    for key, rec in before["configs"]["s1"]["variants"].items():
        if key != "D":
            assert pj["configs"]["s1"]["variants"][key] == rec, key
    assert {k for k in pj["configs"]["s1"]} == {k for k in before["configs"]["s1"]}
    printed = capsys.readouterr().out
    assert "re-timing arm D only" in printed and "arm D merged into" in printed and "Amendment 6" in printed
    assert "s1 B@" not in printed and "s1 A:" not in printed
    # with the real s1 preset back, the merged probe passes the plan's checks of Amendments 4, 5 and 6
    from ucm import budget as BU
    monkeypatch.undo()
    assert BU.probe_read_mode_issue(pj) is None
    assert "Amendment 6" in BU.probe_read_mode_issue(before)
    # but smoke's D was not re-timed (configs s1 only) and the tuning projection reads it: plan --local refuses the
    # probe until tuning is done, the RunPod plan warns (PREREG.md Amendment 6)
    assert "Amendment 6" in BU.probe_read_mode_issue(pj, "smoke")
    local = {**pj, "gpu_name": "NVIDIA GeForce RTX 2060 SUPER"}
    with pytest.raises(ValueError, match=r"smoke timings .*Amendment 6.*bash \$L probe --arms D"):
        BU.plan([local], {"RTX 2060": 0.075}, local=True)
    assert BU.plan([local], {"RTX 2060": 0.075}, local=True, tuning_done=True)["chosen"] is not None
    res = BU.plan([{**pj, "gpu_name": "NVIDIA A40"}], {"A40": 0.4})
    assert res["candidates"][0]["read_mode_warning"].startswith("smoke timings (the tuning projection)")
    assert "WARNING: smoke timings" in BU.format_plan(res)
    both = {**local, "plastic_checkpoint": {**pj["plastic_checkpoint"], "smoke": dict(pj["plastic_checkpoint"]["s1"])}}
    assert BU.plan([both], {"RTX 2060": 0.075}, local=True)["chosen"]["read_mode_warning"] is None


def test_probe_arms_d_through_the_harness_cli(tmp_path: Path, data_dir: Path, monkeypatch):
    """``python -m ucm.experiments_s1 --timing-probe --arms D`` merges as ``run_probe`` does (tiny preset)."""
    monkeypatch.setattr(PR, "DEFAULT_STEPS", 3)
    monkeypatch.setattr(PR, "DEFAULT_WARMUP", 1)
    out = tmp_path / "dev-probe-cpu"
    out.mkdir()
    base = _a5_probe_on(data_dir, None)                                       # no --amp, no --probe-study-data
    base.update(steps=3, configs={"tiny": base["configs"]["s1"]},
                memory_candidates={"tiny": {"amendment": 5, "m": 64}})
    X.write_json(out / "probe.json", base)
    rc = X.main(["--timing-probe", "--config", "tiny", "--arms", "D", "--data", str(data_dir), "--out", str(out),
                 "--seeds", "900", "--device", "cpu", "--probe-steps", "3"])
    assert rc == 0
    pj = json.loads((out / "probe.json").read_text())
    assert pj["plastic_checkpoint"] == {"tiny": {"amendment": 6, "segment": 16}}
    assert pj["configs"]["tiny"]["variants"]["C"] == base["configs"]["tiny"]["variants"]["C"]
    assert pj["configs"]["tiny"]["variants"]["D"]["steps_measured"] == 2


def test_probe_arms_d_refusals(tmp_path: Path, data_dir: Path, monkeypatch):
    """--arms D needs an existing probe.json of Amendment 5 or later, made on the same GPU and device with the
    same steps, warm-up, seed, amp, dev data and study fact count and holding the configs; the HARD RULE refusals
    of the probe apply unchanged; a refused re-time changes nothing."""
    _stand_in_s1(monkeypatch)
    study = _study_manifest(tmp_path)
    out = tmp_path / "dev-probe-cpu"

    def retime(**kw):
        args = dict(device="cpu", amp=False, configs=("s1",), arms=["D"], steps=4, warmup=1, study_data=study)
        args.update(kw)
        return PR.run_probe(data_dir, kw.pop("out", out), **{k: v for k, v in args.items() if k != "out"})

    with pytest.raises(ValueError, match="no .*probe.json; run the full timing probe first"):
        retime()
    assert not out.exists()
    out.mkdir()
    a4 = _a5_probe()
    a4.pop("memory_candidates")
    for bad, needle in ((a4, "predates Amendment 5"),
                        ({**_a5_probe(), "memory_candidates": {"s1": {"amendment": 5, "m": 32}}}, "Amendment 5"),
                        (_a5_probe("NVIDIA A40"), "was made on 'NVIDIA A40'"),
                        ({**_a5_probe(), "seed": 901}, "seed 901"),
                        ({**_a5_probe(), "configs": {"smoke": _a5_probe()["configs"]["smoke"]}}, "holds no timings"),
                        ({"label": "something else"}, "not a timing probe file"),
                        # conditions: D timed in fp32, on another device, on other dev data or with another bank
                        (_a5_probe_on(data_dir, study, amp="fp16"), "amp 'fp16'"),
                        (_a5_probe_on(data_dir, study, device="cuda"), "device 'cuda'"),
                        (_a5_probe_on(data_dir, study, data_manifest_sha256="0" * 64), "data_manifest_sha256"),
                        (_a5_probe_on(data_dir, None), "study_facts_train 100000"),
                        (_a5_probe(), "device None")):                       # a probe that records no conditions
        X.write_json(out / "probe.json", bad)
        text = (out / "probe.json").read_text()
        with pytest.raises(ValueError, match=needle):
            retime()
        assert (out / "probe.json").read_text() == text                      # untouched
    X.write_json(out / "probe.json", _a5_probe_on(data_dir, study))
    with pytest.raises(ValueError, match="study_facts_train 40, this re-time uses 100000"):
        retime(study_data=None)                                               # fallback bank: another size
    X.write_json(out / "probe.json", _a5_probe())
    text = (out / "probe.json").read_text()
    for kw, needle in ((dict(study=True), "refuses --study"), (dict(seed=101), "study seed"),
                       (dict(seed=899), "below 900"), (dict(steps=5), "exactly 4 steps"),
                       (dict(out=tmp_path / "probe-cpu"), "dev-probe-")):
        with pytest.raises(LR.HardRuleError, match=needle):
            retime(**kw)
        assert (out / "probe.json").read_text() == text
    with pytest.raises(LR.HardRuleError, match="dev data"):
        man = json.loads((data_dir / "manifest.json").read_text())
        (data_dir / "manifest.json").write_text(json.dumps({**man, "small": False}))
        retime()
    assert (out / "probe.json").read_text() == text


# =========================================================================== plan check

def test_plan_refuses_a_local_probe_without_the_amendment_6_record_and_warns_on_runpod():
    from test_amendment1 import _probe

    from ucm import budget as BU

    times = {"A": 4.3, "B": {4: 31.4, 8: 53.7, 16: 99.0}, "C": 5.0, "D": 41.2}
    good = _probe("NVIDIA GeForce RTX 2060 SUPER", times)
    assert BU.probe_read_mode_issue(good) is None
    a5 = {k: v for k, v in good.items() if k != "plastic_checkpoint"}          # an Amendment 5 probe
    s8 = {**good, "plastic_checkpoint": {"s1": {"amendment": 6, "segment": 8}}}
    for bad, needle in ((a5, "predates PREREG.md Amendment 6"), (s8, "PREREG.md Amendment 6")):
        assert needle in BU.probe_read_mode_issue(bad)
        with pytest.raises(ValueError, match=r"bash \$L probe --arms D"):
            BU.plan([bad], {"RTX 2060": 0.075}, local=True)
        res = BU.plan([{**bad, "gpu_name": "NVIDIA A40"}], {"A40": 0.4})          # RunPod: a warning, not a refusal
        assert "Amendment 6" in res["candidates"][0]["read_mode_warning"]
        assert "WARNING: the probe of 'NVIDIA A40'" in BU.format_plan(res)
    # an older probe (no Amendment 5 record) still asks for the full probe first
    a4 = {k: v for k, v in a5.items() if k != "memory_candidates"}
    with pytest.raises(ValueError, match="run the timing probe again"):
        BU.plan([a4], {"RTX 2060": 0.075}, local=True)
    assert BU.plan([good], {"RTX 2060": 0.075}, local=True)["chosen"] is not None
    with C.plastic_checkpoint_segment(8):                                     # this code with another segment
        assert "Amendment 6" in BU.probe_read_mode_issue(good)
        assert BU.probe_read_mode_issue(s8) is None


# =========================================================================== scripts

def _bash(args: list[str], env: dict):
    full = {**os.environ, **env}
    for k in ("UCM_LOCAL", "UCM_WORKSPACE", "UCM_HOST_WORD"):
        if k not in env:
            full.pop(k, None)
    return subprocess.run(["bash", *args], capture_output=True, text=True, env=full, timeout=300)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is needed")
def test_local_script_probe_arms_d(tmp_path: Path):
    env = {"UCM_WORKSPACE": str(tmp_path / "ws"), "UCM_CUDA_TAG": "", "HOME": str(tmp_path),
           "UCM_DRY_RUN_GPU": "DRY-RUN GPU", "UCM_USD_PER_HOUR": "0.075"}
    r = _bash([str(LOCAL), "probe", "--arms", "D", "--dry-run"], env)
    assert r.returncode == 0, r.stderr
    line = next(ln for ln in r.stdout.splitlines() if "--timing-probe" in ln)
    assert line.rstrip().endswith("--arms D") and "--seeds 900" in line and "--config s1" in line
    assert "--study" not in line
    assert "re-timing arm D only" in r.stdout and "ucm.budget plan" in r.stdout and "--local" in r.stdout
    r = _bash([str(LOCAL), "probe", "--dry-run"], env)
    assert r.returncode == 0 and "--arms" not in next(ln for ln in r.stdout.splitlines() if "--timing-probe" in ln)
    r = _bash([str(LOCAL), "probe", "--arms", "A", "--dry-run"], env)
    assert r.returncode == 2 and "--arms takes only D" in r.stderr
    r = _bash([str(LOCAL), "plan", "--arms", "D", "--dry-run"], env)
    assert r.returncode == 2 and "probe phase only" in r.stderr


# =========================================================================== PREREG.md

def test_prereg_amendment_6_is_an_addition():
    text = (UNIFIED / "experiments" / "s1" / "PREREG.md").read_text(encoding="utf-8")
    assert "fail" not in text.lower()
    head = "## Amendment 6 (registered before any study run, 2026-12-24)"
    assert text.count(head) == 1
    before, a6 = text.split(head, 1)
    assert "## Amendment 5 (registered before any study run, 2026-12-21)" in before
    flat = " ".join(a6.split())
    for needle in ("s1 D (2 micro-batches): step 150/150, 6182 s elapsed, 41.21 s/step so far",
                   "peak 14868 MB is above 90% of 8192 MB with 1 micro-batch", "bit-identical",
                   "tests/test_plastic_checkpoint.py", "bash $L probe --arms D", "dev/smoke, not study",
                   "segments of 16", "Nothing else changes"):
        assert needle in flat, needle
