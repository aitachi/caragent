"""Losses for response tokens. Rollout and reference log-probabilities are frozen."""
import math
import torch
import torch.nn.functional as F


def masked_mean(values, mask):
    if values.shape != mask.shape or not mask.any():
        raise ValueError("Expected aligned values and a nonempty token mask")
    return values.masked_select(mask.bool()).mean()


def dpo_loss(chosen, rejected, ref_chosen, ref_rejected, beta=0.1):
    """Inputs are per-response sums of log-probabilities over completion tokens."""
    margin = chosen - rejected - (ref_chosen - ref_rejected).detach()
    return -F.logsigmoid(beta * margin).mean()


def grouped_advantages(rewards, eps=1e-6):
    """Rows are prompts, columns are independent samples of that prompt."""
    if rewards.ndim != 2 or rewards.shape[1] < 2:
        raise ValueError("Each prompt requires at least two sampled responses")
    return ((rewards - rewards.mean(1, keepdim=True)) /
            (rewards.std(1, keepdim=True, unbiased=False) + eps)).detach()


def gapo_hdi_advantages(rewards, mass=0.5, eps=1e-6):
    """Group Adaptive Policy Optimization, arXiv:2510.21830v1, Eq. 5."""
    if rewards.ndim != 2 or rewards.shape[1] < 2 or not 0 < mass <= 1:
        raise ValueError("Expected groups of two or more and mass in (0, 1]")
    size = rewards.shape[1]
    width = math.ceil(size * mass)
    windows = rewards.sort(dim=1).values.unfold(1, width, 1)
    index = (windows[..., -1] - windows[..., 0]).argmin(1)
    interval = windows[torch.arange(len(index), device=index.device), index]
    center = (interval[:, (width - 1) // 2] + interval[:, width // 2]) / 2
    residual = rewards - center.unsqueeze(1)
    scale = (residual.square().sum(1, keepdim=True) / (size - 1)).sqrt()
    return (residual / scale.clamp_min(eps)).detach()


def clipped_policy_loss(logp, old_logp, advantages, mask, clip=0.2):
    ratio = torch.exp(logp - old_logp.detach())
    adv = advantages.detach()
    return -masked_mean(torch.minimum(ratio * adv, ratio.clamp(1 - clip, 1 + clip) * adv), mask)


def ppo_loss(logp, old_logp, advantages, values, returns, mask, clip=0.2, value_weight=0.5):
    actor = clipped_policy_loss(logp, old_logp, advantages, mask, clip)
    critic = masked_mean((values - returns.detach()).square(), mask)
    return actor + value_weight * critic


def grpo_loss(logp, old_logp, ref_logp, rewards, mask, beta=0.04, clip=0.2,
              advantage_fn=grouped_advantages):
    """Shapes are [prompt, response, token], except rewards [prompt, response]."""
    if logp.ndim != 3 or rewards.shape != logp.shape[:2] or not mask.any(-1).all():
        raise ValueError("Each grouped response requires a reward and completion tokens")
    adv = advantage_fn(rewards).unsqueeze(-1)
    ratio = (logp - old_logp.detach()).exp()
    delta = ref_logp.detach() - logp
    kl = torch.expm1(delta) - delta
    loss = -torch.minimum(ratio * adv, ratio.clamp(1 - clip, 1 + clip) * adv) + beta * kl
    return ((loss.masked_fill(~mask.bool(), 0).sum(-1)) / mask.sum(-1)).mean()


def preference_objective(algorithm, pair, good_logp, beta=0.1):
    chosen, rejected, ref_chosen, ref_rejected = pair
    if algorithm == "IPO":
        margin = chosen - rejected - (ref_chosen - ref_rejected).detach()
        return (margin - 0.5 / beta).square().mean()
    if algorithm not in {"DPO", "DPO-NLL"}:
        raise ValueError(f"Unknown preference objective: {algorithm}")
    loss = dpo_loss(*pair, beta=beta)
    if algorithm == "DPO-NLL":
        loss = loss - 0.25 * good_logp.mean()
    return loss


def loo_advantages(rewards):
    if rewards.ndim != 2 or rewards.shape[1] < 2:
        raise ValueError("Leave-one-out requires at least two samples per group")
    others = (rewards.sum(1, keepdim=True) - rewards) / (rewards.shape[1] - 1)
    return (rewards - others).detach()
