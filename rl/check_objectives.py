"""Device smoke and gradient-direction tests for CarAgent RL objectives."""
import argparse
import math
import torch
from objectives import loo_advantages, preference_objective, dpo_loss, grpo_loss, ppo_loss, gapo_hdi_advantages, clipped_policy_loss


def check(device):
    lp = torch.tensor([[-1., -1., -1.]], device=device, requires_grad=True)
    fixed = lp.detach().clone()
    loss = dpo_loss(lp[:, 0], lp[:, 1], fixed[:, 0], fixed[:, 1])
    torch.testing.assert_close(loss, torch.full_like(loss, math.log(2)))
    loss.backward()
    assert lp.grad[0, 0] < 0 < lp.grad[0, 1] and lp.grad[0, 2] == 0

    pair = (lp[:, 0], lp[:, 1], fixed[:, 0], fixed[:, 1])
    for alg, expected in [("IPO", 25.0), ("DPO-NLL", math.log(2) + 0.25)]:
        lp.grad = None
        term = preference_objective(alg, pair, lp[:, :1])
        torch.testing.assert_close(term, torch.full_like(term, expected))
        term.backward()
        assert lp.grad[0, 0] < 0 < lp.grad[0, 1]
    overshoot = torch.tensor([6.], device=device, requires_grad=True)
    zero = torch.zeros_like(overshoot)
    preference_objective("IPO", (overshoot,zero,zero,zero), overshoot).backward()
    assert overshoot.grad.item() > 0
    group = torch.tensor([[1.,2.,3.],[4.,4.,4.]], device=device)
    torch.testing.assert_close(loo_advantages(group),torch.tensor([[-1.5,0.,1.5],[0.,0.,0.]],device=device))
    # A tied, capped reward can conceal a critical error. The extra cost breaks the tie.
    tied = torch.full((1,8), 1/3, device=device)
    shaped = tied.clone()
    shaped[0,0] -= .25
    assert not gapo_hdi_advantages(tied).any()
    assert gapo_hdi_advantages(shaped)[0,0] < 0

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
    print(f"Preference, clipped-policy, HDI and leave-one-out checks passed on {device}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", default="cpu")
    check(parser.parse_args().device)
