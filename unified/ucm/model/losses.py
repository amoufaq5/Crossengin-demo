"""Loss terms of the Stage 1.1 objective (owner: MODEL).

    total = lambda_byte * byte_ce
          + lambda_lat  * sum_l latent_mse_l      (targets stop-gradient)
          + lambda_vc   * vc                      (variance/covariance anti-collapse)
          + lambda_phys * phys_obs_mse
          + lambda_val  * value_mse
          + lambda_bind * bind_cos
          + lambda_bal  * router_balance

Every function returns an unweighted float32 scalar tensor (computed with
autocast disabled) and returns 0 (a scalar tensor with grad-safe zero) when
its mask selects nothing. ``total_loss`` applies the weights. Term names
(the keys of ``ModelOutput.losses``) are fixed by ``LOSS_KEYS``.
"""

from __future__ import annotations

import torch

from .config import ModelConfig

#: Active micro-batch reduction of contingency K2 (PREREG.md section 10, Amendment 2), or None. Set only by
#: ``ucm.train.micro.BatchSplit`` around the forward passes of one micro-batched optimizer step; while it is
#: set, ``_masked_mean``, ``phys_obs_mse``, ``binding_cosine``, ``vc_loss`` and ``router_balance`` reduce
#: over the whole batch (statistics collected from every micro-batch first), so the summed micro-batch losses
#: and their gradients equal the full-batch ones. None (always, outside K2) leaves every function unchanged.
_SPLIT = None

#: Keys of ``ModelOutput.losses`` and their weight field in ``ModelConfig``.
LOSS_KEYS: dict[str, str] = {
    "byte_ce": "lambda_byte",
    "latent": "lambda_lat",
    "vc": "lambda_vc",
    "phys": "lambda_phys",
    "value": "lambda_val",
    "bind": "lambda_bind",
    "bal": "lambda_bal",
}


def _no_autocast(t: torch.Tensor):
    """Context manager that disables autocast on ``t``'s device type."""
    return torch.autocast(device_type=t.device.type, enabled=False)


def _zero(like: torch.Tensor) -> torch.Tensor:
    """Grad-safe float32 zero scalar on ``like``'s device (keeps the graph)."""
    return (like.float().sum() * 0.0) if like.requires_grad else torch.zeros((), device=like.device)


def _masked_mean(x: torch.Tensor, valid: torch.Tensor | None) -> torch.Tensor:
    """Mean of x ``[B, T, ...]`` over positions where valid ``[B, T]`` is True
    (all trailing dims averaged too). Zero (grad-safe) when nothing is valid."""
    if _SPLIT is not None:
        return _SPLIT.masked_mean(x, valid)
    if valid is None:
        return x.mean() if x.numel() else _zero(x)
    v = valid.to(x.device).bool()
    w = v.to(x.dtype).reshape(*v.shape, *([1] * (x.dim() - v.dim())))
    denom = w.sum() * (x[0, 0].numel() if x.dim() > 2 else 1)
    if float(denom) == 0.0:
        return _zero(x)
    return (x * w).sum() / denom


def byte_ce(logits: torch.Tensor, target: torch.Tensor, valid: torch.Tensor | None = None) -> torch.Tensor:
    """Mean cross entropy in nats per byte.

    logits ``[B, T, P, 256]``, target ``[B, T, P]`` long, valid ``[B, T]``
    bool (None = all). Bits per byte = value / ln 2.
    """
    with _no_autocast(logits):
        ce = torch.nn.functional.cross_entropy(logits.float().reshape(-1, logits.shape[-1]),
                                               target.reshape(-1), reduction="none")
        return _masked_mean(ce.view(target.shape), valid)


def latent_mse(pred: list[torch.Tensor], target: list[torch.Tensor],
               valid: torch.Tensor | None = None) -> torch.Tensor:
    """Sum over levels of the mean squared error ``mean((pred_l - sg(target_l))^2)``.

    pred, target: L x ``[B, T, Dl]``; valid ``[B, T]`` bool selects the
    positions that count (e.g. not the first step after a reset, not padding).
    """
    total = None
    for p, t in zip(pred, target):
        with _no_autocast(p):
            term = _masked_mean((p.float() - t.detach().float()) ** 2, valid)
        total = term if total is None else total + term
    if total is None:
        raise ValueError("latent_mse needs at least one level")
    return total


def vc_loss(z: torch.Tensor, gamma: float = 1.0, cov_weight: float = 0.04,
            eps: float = 1e-4) -> torch.Tensor:
    """VICReg-style variance/covariance term on latents z ``[n, d]`` (rows = samples).

    ``mean_j relu(gamma - sqrt(var_j + eps)) + cov_weight * sum_{i != j} cov_ij^2 / d``.
    Returns 0 when n < 2.
    """
    if _SPLIT is not None:
        return _SPLIT.vc_loss(z, gamma, cov_weight, eps)
    n, d = z.shape
    if n < 2:
        return _zero(z)
    with _no_autocast(z):
        z = z.float()
        zc = z - z.mean(dim=0, keepdim=True)
        var = (zc ** 2).sum(dim=0) / (n - 1)
        std_term = torch.relu(gamma - torch.sqrt(var + eps)).mean()
        cov = zc.T @ zc / (n - 1)
        off = cov - torch.diag(torch.diagonal(cov))
        return std_term + cov_weight * (off ** 2).sum() / d


def phys_obs_mse(pred: torch.Tensor, true: torch.Tensor, mask: torch.Tensor,
                 scale: tuple[float, float, float, float] = (1.0, 1.0, 1.0, 1.0),
                 valid: torch.Tensor | None = None) -> torch.Tensor:
    """MSE of next observations over existing balls.

    pred, true ``[B, T, N, 4]`` (m, m, m/s, m/s); mask ``[B, N]`` bool;
    each feature is divided by ``scale`` before squaring; valid ``[B, T]``.
    """
    if _SPLIT is not None:
        return _SPLIT.phys_obs_mse(pred, true, mask, scale, valid)
    with _no_autocast(pred):
        s = torch.as_tensor(scale, dtype=torch.float32, device=pred.device)
        se = (((pred.float() - true.float()) / s) ** 2).mean(dim=-1)            # [B,T,N]
        B, T, N = se.shape
        w = mask.to(pred.device).bool()[:, None, :].expand(B, T, N)
        if valid is not None:
            w = w & valid.to(pred.device).bool()[:, :, None]
        wf = w.float()
        if float(wf.sum()) == 0.0:
            return _zero(pred)
        return (se * wf).sum() / wf.sum()


def value_mse(pred: torch.Tensor, target: torch.Tensor, valid: torch.Tensor | None = None) -> torch.Tensor:
    """MSE of the value (m^2). pred, target ``[B, T]``; valid ``[B, T]``."""
    with _no_autocast(pred):
        return _masked_mean((pred.float() - target.float()) ** 2, valid)


def binding_cosine(pred: dict[str, torch.Tensor], target: dict[str, torch.Tensor],
                   weight: dict[str, torch.Tensor] | None = None) -> torch.Tensor:
    """Mean over slots of the weighted mean of ``1 - cos(pred[s], target[s])``.

    pred / target: slot -> ``[B, K]`` (slots present in both); weight: slot
    -> ``[B]`` float in {0, 1} (missing = all ones). A slot whose weights sum
    to 0 is left out of the mean.
    """
    if _SPLIT is not None:
        return _SPLIT.binding_cosine(pred, target, weight)
    weight = weight or {}
    terms = []
    anchor = None
    for slot in pred:
        if slot not in target:
            continue
        p = pred[slot]
        anchor = p
        with _no_autocast(p):
            cos = torch.nn.functional.cosine_similarity(p.float(), target[slot].to(p.device).float(),
                                                        dim=-1, eps=1e-8)
            w = weight.get(slot)
            w = torch.ones_like(cos) if w is None else w.to(p.device).float()
            if float(w.sum()) == 0.0:
                continue
            terms.append(((1.0 - cos) * w).sum() / w.sum())
    if not terms:
        if anchor is None:
            raise ValueError("binding_cosine: no slot present in both pred and target")
        return _zero(anchor)
    return torch.stack(terms).mean()


def router_balance(probs: torch.Tensor, gates: torch.Tensor, valid: torch.Tensor | None = None) -> torch.Tensor:
    """Switch-style load balance for one level: ``M * sum_c f_c * P_c``.

    probs, gates ``[B, T, M]``; f_c = fraction of selected (gate > 0) slots
    that went to column c (sums to 1 over c), P_c = mean router probability
    of column c. Equals 1 at perfect balance. Summed over levels by the caller.
    Gradient flows through P_c only (f_c is a count).
    """
    if _SPLIT is not None:
        return _SPLIT.router_balance(probs, gates, valid)
    with _no_autocast(probs):
        M = probs.shape[-1]
        p = probs.float().reshape(-1, M)
        sel = (gates > 0).float().reshape(-1, M)
        if valid is not None:
            v = valid.to(probs.device).bool().reshape(-1)
            p, sel = p[v], sel[v]
        if p.shape[0] == 0 or float(sel.sum()) == 0.0:
            return _zero(probs)
        f = sel.sum(dim=0) / sel.sum()
        P = p.mean(dim=0)
        return M * (f.detach() * P).sum()


def total_loss(parts: dict[str, torch.Tensor], cfg: ModelConfig) -> torch.Tensor:
    """``sum_key cfg.<LOSS_KEYS[key]> * parts[key]`` over the keys present."""
    total = None
    for key, field_name in LOSS_KEYS.items():
        if key not in parts:
            continue
        term = float(getattr(cfg, field_name)) * parts[key].float()
        total = term if total is None else total + term
    if total is None:
        raise ValueError("total_loss: no loss term present")
    return total
