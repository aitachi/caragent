"""Device smoke and gradient-direction tests for CarAgent RL objectives."""
import argparse
import math
import torch
from objectives import dpo_loss, grpo_loss, ppo_loss, gapo_hdi_advantages, clipped_policy_loss


def check(device):
    lp = torch.tensor([[-1., -1., -1.]], device=device, requires_grad=True)
    fixed = lp.detach().clone()
    loss = dpo_loss(lp[:, 0], lp[:, 1], fixed[:, 0], fixed[:, 1])
    torch.testing.assert_close(loss, torch.full_like(loss, math.log(2)))
    loss.backward()
    assert lp.grad[0, 0] < 0 < lp.grad[0, 1] and lp.grad[0, 2] == 0

    lp.grad = None
    mask = torch.tensor([[True, True, False]], device=device)
    adv = torch.tensor([[1., -1., 1000.]], device=device)
    values = torch.zeros_like(lp, requires_grad=True)
    ppo_loss(lp, fixed, adv, values, adv, mask).backward()
    assert lp.grad[0, 0] < 0 < lp.grad[0, 1] and lp.grad[0, 2] == 0
    assert values.grad[0, 0] < 0 < values.grad[0, 1] and values.grad[0, 2] == 0

    ratio = torch.tensor([[2., 0.5]], device=device)
    current = ratio.log().requires_grad_()
    signs = torch.tensor([[1., -1.]], device=device)
    clipped = clipped_policy_loss(current, torch.zeros_like(current), signs, signs.bool())
    torch.testing.assert_close(clipped, torch.full_like(clipped, -0.2))
    clipped.backward()
    assert not current.grad.any()

    grouped = torch.full((2, 2, 3), -1., device=device, requires_grad=True)
    old = grouped.detach().clone()
    masks = mask.expand_as(grouped)
    rewards = torch.tensor([[0., 1.], [5., 5.]], device=device)
    grpo_loss(grouped, old, old, rewards, masks).backward()
    assert (grouped.grad[0, 0, :2] > 0).all() and (grouped.grad[0, 1, :2] < 0).all()
    assert not grouped.grad[1].any() and not grouped.grad[:, :, 2].any()
    skew = torch.tensor([[0., 0.5, 0.5, 1.], [1., 1., 1., 1.]], device=device)
    expected = torch.tensor([[-math.sqrt(1.5), 0., 0., math.sqrt(1.5)], [0.]*4], device=device)
    torch.testing.assert_close(gapo_hdi_advantages(skew), expected)
    print(f"DPO/PPO/GRPO/GAPO-HDI-v1 gradient checks passed on {device}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", default="cpu")
    check(parser.parse_args().device)
