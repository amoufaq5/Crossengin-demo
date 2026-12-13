"""Tests for the deterministic 2-D ball simulator (ucm.sim.physics2d)."""

from __future__ import annotations

import warnings

import numpy as np
import pytest

from ucm.sim.physics2d import (
    DEFAULT_RANGES,
    TUNNEL_SAFE_FRACTION,
    PhysicsParams,
    TunnellingWarning,
    World,
    generate_dataset,
    params_from_dataset,
    sample_params,
)

DENSE = {
    "n_balls": (6, 9),
    "radius": (0.3, 0.6),
    "width": (5.0, 7.0),
    "height": (5.0, 7.0),
    "init_speed": 5.0,
}


def _random_actions(rng: np.random.Generator, n_balls: int, steps: int, prob: float, scale: float):
    """Return a list of actions (None or (index, ix, iy)) for ``steps`` steps."""
    out = []
    for _ in range(steps):
        if rng.random() < prob:
            out.append((int(rng.integers(0, n_balls)), *rng.uniform(-scale, scale, size=2)))
        else:
            out.append(None)
    return out


def _rollout(world: World, actions) -> np.ndarray:
    """Step ``world`` through ``actions``; return obs history (T+1, n, 4)."""
    hist = [world.obs()]
    for a in actions:
        hist.append(world.step(a))
    return np.stack(hist)


def _max_overlap(world: World) -> float:
    """Largest pairwise overlap (m) between balls; <= 0 means no overlap."""
    d = world.pos[:, None, :] - world.pos[None, :, :]
    dist = np.hypot(d[..., 0], d[..., 1])
    rsum = world.params.radius[:, None] + world.params.radius[None, :]
    np.fill_diagonal(dist, np.inf)
    return float(np.max(rsum - dist))


# --------------------------------------------------------------------------- determinism


def test_same_seed_same_actions_bitwise_identical():
    params = sample_params(np.random.default_rng(1), DENSE)
    actions = _random_actions(np.random.default_rng(2), params.n_balls, 150, 0.3, 3.0)
    a = _rollout(World(params, seed=7), actions)
    b = _rollout(World(params, seed=7), actions)
    assert a.dtype == np.float64
    assert a.tobytes() == b.tobytes()


def test_different_seeds_differ():
    params = sample_params(np.random.default_rng(1))
    actions = [None] * 50
    a = _rollout(World(params, seed=0), actions)
    b = _rollout(World(params, seed=1), actions)
    assert not np.array_equal(a[0], b[0])
    assert not np.allclose(a[-1], b[-1])


def test_different_actions_differ():
    params = sample_params(np.random.default_rng(3))
    a = _rollout(World(params, seed=0), [None] * 20)
    b = _rollout(World(params, seed=0), [(0, 1.0, 0.0)] + [None] * 19)
    assert not np.allclose(a[-1], b[-1])


# --------------------------------------------------------------------------- box


@pytest.mark.parametrize("seed", [0, 1, 2])
@pytest.mark.parametrize("ranges", [None, DENSE], ids=["default", "dense"])
def test_balls_never_leave_the_box(seed, ranges):
    params = sample_params(np.random.default_rng(seed), ranges)
    world = World(params, seed=seed)
    actions = _random_actions(np.random.default_rng(100 + seed), params.n_balls, 200, 0.5, 20.0)
    r = params.radius
    tol = 1e-9
    for a in actions:
        with warnings.catch_warnings():
            # deliberately huge impulses: the box clamp must hold even above the speed bound
            warnings.simplefilter("ignore", TunnellingWarning)
            obs = world.step(a)
        x, y = obs[:, 0], obs[:, 1]
        assert np.all(x >= r - tol) and np.all(x <= params.width - r + tol)
        assert np.all(y >= r - tol) and np.all(y <= params.height - r + tol)


# --------------------------------------------------------------------------- conservation


def _open_space_world(pos, vel, radius, mass) -> World:
    """World with no gravity, no drag, elastic contacts and walls far away."""
    params = PhysicsParams(
        radius=np.asarray(radius, dtype=float),
        mass=np.asarray(mass, dtype=float),
        width=1000.0,
        height=1000.0,
        gravity=0.0,
        restitution=1.0,
        friction=0.0,
        dt=0.02,
        substeps=8,
    )
    world = World(params, seed=0)
    world.set_state(np.asarray(pos, dtype=float), np.asarray(vel, dtype=float))
    return world


@pytest.mark.parametrize(
    "pos, vel, radius, mass",
    [
        # Oblique two-ball hit, unequal masses.
        ([[500.0, 500.0], [503.0, 500.4]], [[1.5, 0.0], [-1.0, 0.1]], [0.5, 0.4], [1.0, 2.5]),
        # Five balls converging on a point: several simultaneous contacts.
        (
            [[500.0, 500.0], [503.0, 500.2], [497.0, 499.7], [500.3, 503.0], [499.8, 497.0]],
            [[0.0, 0.0], [-2.0, 0.0], [2.0, 0.1], [0.0, -2.0], [0.1, 2.0]],
            [0.5, 0.4, 0.6, 0.45, 0.5],
            [1.0, 0.7, 1.8, 1.2, 0.9],
        ),
    ],
    ids=["pair", "cluster"],
)
def test_elastic_collisions_conserve_momentum_and_kinetic_energy(pos, vel, radius, mass):
    world = _open_space_world(pos, vel, radius, mass)
    p0 = world.momentum()
    ke0 = world.kinetic_energy()
    p_scale = float(np.sum(world.params.mass * np.hypot(world.vel[:, 0], world.vel[:, 1])))
    v_start = world.vel.copy()
    for _ in range(150):
        world.step()
        # Walls must never be touched in this test.
        assert np.all(np.abs(world.pos - 500.0) < 100.0)
        assert np.all(np.abs(world.momentum() - p0) <= 1e-9 * p_scale)
        assert abs(world.kinetic_energy() - ke0) <= 1e-9 * ke0
        assert world.energy() == pytest.approx(world.kinetic_energy(), abs=0.0)  # g = 0: no PE
    # With no gravity, drag or walls, velocities change only through collisions.
    assert not np.allclose(world.vel, v_start), "no collision happened"


def _energy_trace(world: World, steps: int) -> np.ndarray:
    """Mechanical energy (J) before and after each of ``steps`` action-free steps."""
    energies = [world.energy()]
    for _ in range(steps):
        world.step()
        energies.append(world.energy())
    return np.array(energies)


@pytest.mark.parametrize("seed", [0, 1, 2, 3])
@pytest.mark.parametrize("ranges", ["sparse", "dense"])
def test_energy_never_increases_with_restitution_below_one(seed, ranges):
    spec = {"restitution": (0.0, 0.99), "gravity": (2.0, 15.0), "init_speed": 4.0}
    if ranges == "dense":
        spec.update(DENSE)
    params = sample_params(np.random.default_rng(seed), spec)
    assert params.restitution < 1.0
    energy = _energy_trace(World(params, seed=seed), 250)
    increase = np.diff(energy)
    assert np.all(increase <= 1e-9 * np.abs(energy[:-1])), float(np.max(increase / np.abs(energy[:-1])))
    assert energy[-1] < energy[0]  # something dissipated


def test_bouncing_ball_energy_never_increases_and_keeps_bouncing():
    params = PhysicsParams.uniform(1, 0.3, 1.0, gravity=9.81, restitution=0.95, width=4.0, height=10.0)
    world = World(params, seed=0)
    world.set_state([[2.0, 6.0]], [[0.3, 0.0]])
    energy = [world.energy()]
    heights = []
    for _ in range(400):
        world.step()
        energy.append(world.energy())
        heights.append(world.pos[0, 1])
    energy = np.array(energy)
    assert np.all(np.diff(energy) <= 1e-9 * energy[:-1])
    assert max(heights[-100:]) > 2.0  # still bouncing well above the floor (r = 0.3 m)


@pytest.mark.parametrize("restitution", [0.0, 0.5, 0.9])
def test_resting_stack_stays_at_rest_without_overlap(restitution):
    n = 4
    params = PhysicsParams.uniform(n, 0.5, 1.0, gravity=9.81, restitution=restitution, width=1.2, height=10.0)
    world = World(params, seed=0)
    start = np.array([[0.6, 0.5 + 1.0 * k] for k in range(n)])
    world.set_state(start, np.zeros((n, 2)))
    e0 = world.energy()
    for _ in range(200):
        world.step()
        assert _max_overlap(world) <= 1e-9
        assert world.energy() <= e0 * (1 + 1e-9)
    assert np.allclose(world.pos, start, atol=1e-6)


# --------------------------------------------------------------------------- actions


def test_apply_impulse_changes_only_target_velocity_by_impulse_over_mass():
    params = sample_params(np.random.default_rng(4), {"n_balls": 4})
    world = World(params, seed=4)
    before = world.obs()
    k, ix, iy = 2, 1.7, -0.6
    world.apply_impulse(k, ix, iy)
    after = world.obs()
    expected = before.copy()
    expected[k, 2] += ix / params.mass[k]
    expected[k, 3] += iy / params.mass[k]
    assert np.array_equal(after, expected)
    assert np.allclose(after[k, 2:] - before[k, 2:], np.array([ix, iy]) / params.mass[k], rtol=0, atol=1e-15)


def test_step_action_changes_only_target_velocity():
    # Isolated balls, no gravity, no drag: the only velocity change is the impulse.
    pos = [[100.0, 100.0], [200.0, 200.0], [300.0, 100.0]]
    vel = [[0.5, -0.2], [0.0, 0.0], [-0.3, 0.1]]
    base = _open_space_world(pos, vel, [0.5, 0.4, 0.3], [1.0, 2.0, 0.5])
    acted = base.copy()
    k, ix, iy = 1, 3.0, -1.0
    plain = base.step(None)
    pushed = acted.step((k, ix, iy))
    mass = base.params.mass
    assert np.allclose(pushed[k, 2:] - plain[k, 2:], np.array([ix, iy]) / mass[k], rtol=0, atol=1e-12)
    others = [b for b in range(3) if b != k]
    assert np.array_equal(pushed[others], plain[others])


def test_negative_index_means_no_action():
    params = sample_params(np.random.default_rng(5))
    a, b = World(params, seed=5), World(params, seed=5)
    assert np.array_equal(a.step(None), b.step((-1, 0.0, 0.0)))


# --------------------------------------------------------------------------- overlap


@pytest.mark.parametrize("gravity", [0.0, 9.81])
def test_no_overlap_after_collision_step(gravity):
    params = PhysicsParams(
        radius=np.array([0.5, 0.5, 0.4, 0.6]),
        mass=np.array([1.0, 1.0, 0.5, 2.0]),
        width=40.0,
        height=40.0,
        gravity=gravity,
        restitution=0.8,
        friction=0.1,
        dt=0.02,
        substeps=4,
    )
    world = World(params, seed=0)
    # Two head-on pairs high above the floor, fast enough to overlap deeply within
    # one sub-step if contacts were not corrected.
    world.set_state(
        [[18.0, 30.0], [22.0, 30.0], [18.0, 25.0], [22.0, 25.2]],
        [[6.0, 0.0], [-6.0, 0.0], [5.0, 0.0], [-5.0, 0.0]],
    )
    collided = False
    for _ in range(40):
        vx_before = world.vel[:, 0].copy()
        world.step()
        assert _max_overlap(world) <= 1e-9
        collided |= bool(np.any(np.sign(world.vel[:, 0]) != np.sign(vx_before)))
    assert collided


# --------------------------------------------------------------------------- params / dataset


def test_sample_params_within_ranges():
    ranges = {"n_balls": (2, 5), "gravity": (1.0, 3.0), "restitution": (0.2, 0.4), "mass": (1.0, 2.0)}
    rng = np.random.default_rng(0)
    seen_n = set()
    for _ in range(50):
        p = sample_params(rng, ranges)
        seen_n.add(p.n_balls)
        assert 2 <= p.n_balls <= 5
        assert 1.0 <= p.gravity <= 3.0
        assert 0.2 <= p.restitution <= 0.4
        assert np.all((p.mass >= 1.0) & (p.mass <= 2.0))
    assert seen_n == {2, 3, 4, 5}


DATA_KW = dict(n_episodes=5, steps=30, seed=11, action_prob=0.4, ranges={"n_balls": (1, 4)})


def test_dataset_shapes_and_mask():
    data = generate_dataset(**DATA_KW)
    E, T, N = 5, 30, 4
    assert data["obs"].shape == (E, T + 1, N, 4)
    assert data["actions"].shape == (E, T, 3)
    assert data["mask"].shape == (E, N) and data["mask"].dtype == bool
    for key in ("gravity", "restitution", "friction", "width", "height", "dt", "substeps", "world_seed"):
        assert data[key].shape == (E,)
    assert data["radius"].shape == (E, N) and data["mass"].shape == (E, N)
    for e in range(E):
        n = int(data["n_balls"][e])
        assert data["mask"][e].tolist() == [True] * n + [False] * (N - n)
        assert np.all(data["obs"][e, :, n:] == 0.0)
        assert np.all(data["radius"][e, n:] == 0.0) and np.all(data["radius"][e, :n] > 0.0)
        idx = data["actions"][e, :, 0]
        assert np.all((idx == -1) | ((idx >= 0) & (idx < n)))
        assert np.all(data["actions"][e, idx == -1, 1:] == 0.0)
    assert len(set(data["n_balls"].tolist())) > 1  # ball count really varies


def test_dataset_recorded_actions_equal_applied_actions():
    data = generate_dataset(**DATA_KW)
    assert np.sum(data["actions"][:, :, 0] >= 0) > 0
    for e in range(data["obs"].shape[0]):
        params = params_from_dataset(data, e)
        world = World(params, seed=int(data["world_seed"][e]))
        n = params.n_balls
        assert np.array_equal(world.obs(), data["obs"][e, 0, :n])
        for t, action in enumerate(data["actions"][e]):
            obs = world.step(None if action[0] < 0 else (int(action[0]), action[1], action[2]))
            assert np.array_equal(obs, data["obs"][e, t + 1, :n])
            if action[0] >= 0:
                k = int(action[0])
                assert np.array_equal(data["mass"][e, k], params.mass[k])


def test_dataset_deterministic_and_seed_dependent():
    a = generate_dataset(**DATA_KW)
    b = generate_dataset(**DATA_KW)
    c = generate_dataset(**{**DATA_KW, "seed": 12})
    for key in a:
        assert np.array_equal(a[key], b[key]), key
    assert not np.array_equal(a["obs"], c["obs"])


def test_dataset_saved_as_npz(tmp_path):
    path = tmp_path / "physics.npz"
    data = generate_dataset(**DATA_KW, out_path=path)
    assert path.exists()
    with np.load(path) as loaded:
        assert set(loaded.files) == set(data)
        for key in data:
            assert np.array_equal(loaded[key], data[key]), key


# --------------------------------------------------------------------------- floor friction (P1)


@pytest.mark.parametrize("substeps", [2, 8])
@pytest.mark.parametrize("restitution", [0.0, 0.9, 1.0])
def test_ball_sliding_on_frictionless_floor_keeps_its_speed(restitution, substeps):
    # The floor clamp lifts the ball by g h^2 every sub-step; paying that from
    # the ball's horizontal motion acted as hidden Coulomb friction.
    params = PhysicsParams.uniform(1, 0.3, 1.0, gravity=9.81, restitution=restitution, friction=0.0,
                                   width=1000.0, height=10.0, substeps=substeps)
    world = World(params, seed=0)
    world.set_state([[1.0, 0.3]], [[2.0, 0.0]])
    e0 = world.energy()
    for _ in range(500):  # 10 s
        world.step()
        assert world.energy() <= e0 * (1 + 1e-12)
    assert world.vel[0, 0] == pytest.approx(2.0, abs=1e-12)
    assert world.pos[0, 0] == pytest.approx(1.0 + 2.0 * 500 * params.dt, abs=1e-9)
    assert world.pos[0, 1] == pytest.approx(0.3, abs=1e-12)


# --------------------------------------------------------------------------- restitution (T1)


def _world(pos, vel, radius, mass, **kw) -> World:
    base = dict(width=1000.0, height=1000.0, gravity=0.0, restitution=1.0, friction=0.0, dt=0.02, substeps=8)
    base.update(kw)
    params = PhysicsParams(radius=np.asarray(radius, dtype=float), mass=np.asarray(mass, dtype=float), **base)
    world = World(params, seed=0)
    world.set_state(np.asarray(pos, dtype=float), np.asarray(vel, dtype=float))
    return world


@pytest.mark.parametrize("e", [0.0, 0.5, 0.9])
def test_ball_ball_restitution_head_on_unequal_masses(e):
    m1, m2 = 1.0, 3.0
    v_before = np.array([[2.0, 0.0], [-1.0, 0.0]])
    world = _world([[500.0, 500.0], [501.5, 500.0]], v_before, [0.5, 0.4], [m1, m2], restitution=e)
    p0 = world.momentum()
    for _ in range(20):
        world.step()
    n = np.array([1.0, 0.0])
    rel_before = float((v_before[1] - v_before[0]) @ n)
    rel_after = float((world.vel[1] - world.vel[0]) @ n)
    assert rel_after == pytest.approx(-e * rel_before, abs=1e-12)
    assert np.allclose(world.momentum(), p0, rtol=0, atol=1e-12)
    # closed form for a 1-D collision with restitution e
    u1, u2 = v_before[0, 0], v_before[1, 0]
    v1 = (m1 * u1 + m2 * u2 + m2 * e * (u2 - u1)) / (m1 + m2)
    v2 = (m1 * u1 + m2 * u2 + m1 * e * (u1 - u2)) / (m1 + m2)
    assert world.vel[:, 0] == pytest.approx([v1, v2], abs=1e-12)
    assert np.all(world.vel[:, 1] == 0.0)


@pytest.mark.parametrize("e", [0.0, 0.5, 0.9, 1.0])
def test_wall_restitution_side_walls_and_ceiling(e):
    # g = 0: free flight leaves velocities alone, so each rebound is exactly -e * v.
    world = _world([[0.5, 5.0], [9.5, 5.0], [5.0, 9.5]], [[-3.0, 0.0], [2.5, 0.0], [0.0, 1.5]],
                   [0.3, 0.3, 0.3], [1.0, 2.0, 0.5], width=10.0, height=10.0, restitution=e)
    for _ in range(10):
        world.step()
    assert world.vel[0, 0] == pytest.approx(e * 3.0, abs=1e-15)   # left wall
    assert world.vel[1, 0] == pytest.approx(-e * 2.5, abs=1e-15)  # right wall
    assert world.vel[2, 1] == pytest.approx(-e * 1.5, abs=1e-15)  # ceiling
    assert world.vel[0, 1] == world.vel[1, 1] == world.vel[2, 0] == 0.0


def _bounce_apexes(e: float, n: int = 2):
    params = PhysicsParams.uniform(1, 0.3, 1.0, gravity=9.81, restitution=e, friction=0.0, width=4.0,
                                   height=20.0, dt=0.002, substeps=8)
    world = World(params, seed=0)
    world.set_state([[2.0, 10.3]], [[0.0, 0.0]])
    apexes, prev_vy = [10.3], 0.0
    for _ in range(20000):
        world.step()
        vy = world.vel[0, 1]
        if prev_vy > 0.0 >= vy:
            apexes.append(world.pos[0, 1])
            if len(apexes) > n:
                break
        prev_vy = vy
    return np.array(apexes) - 0.3  # drop heights above the resting height


@pytest.mark.parametrize("e", [0.5, 0.8])
def test_floor_restitution_bounce_apex_ratio(e):
    # apex height scales with the rebound speed squared: h_{k+1} / h_k = e^2
    h = _bounce_apexes(e)
    assert len(h) == 3
    assert h[1] / h[0] == pytest.approx(e * e, rel=0.01)
    assert h[2] / h[1] == pytest.approx(e * e, rel=0.02)


# --------------------------------------------------------------------------- drag (T2)


@pytest.mark.parametrize("f", [0.1, 0.45])
def test_linear_drag_exact_decay_on_both_components(f):
    world = _world([[500.0, 500.0]], [[3.0, -2.0]], [0.3], [1.5], friction=f)
    v0 = world.vel.copy()
    h = world.params.dt / world.params.substeps
    world.step()
    expected = v0 / (1.0 + f * h) ** world.params.substeps
    assert np.allclose(world.vel, expected, rtol=1e-14, atol=0.0)
    for _ in range(9):
        world.step()
    assert np.allclose(world.vel, v0 / (1.0 + f * h) ** (10 * world.params.substeps), rtol=1e-13, atol=0.0)
    assert abs(world.vel[0, 0]) < abs(v0[0, 0]) and abs(world.vel[0, 1]) < abs(v0[0, 1])


# --------------------------------------------------------------------------- action semantics (T3)


def test_step_action_moves_position_within_the_same_step():
    # "applied before integration": the impulse already moves the ball during this step
    pos = [[100.0, 100.0], [200.0, 200.0], [300.0, 100.0]]
    vel = [[0.5, -0.2], [0.0, 0.0], [-0.3, 0.1]]
    base = _open_space_world(pos, vel, [0.5, 0.4, 0.3], [1.0, 2.0, 0.5])
    acted = base.copy()
    k, impulse = 1, np.array([3.0, -1.0])
    plain = base.step(None)
    pushed = acted.step((k, *impulse))
    dt, mass = base.params.dt, base.params.mass
    assert np.allclose(pushed[k, :2] - plain[k, :2], dt * impulse / mass[k], rtol=0, atol=1e-12)


def test_dataset_impulse_is_mass_times_dv():
    kw = dict(n_episodes=4, steps=40, seed=21, action_prob=0.6, ranges={"n_balls": (1, 4), "mass": (0.5, 2.0)})
    max_dv = 1.5
    data = generate_dataset(**kw, max_delta_v=max_dv)
    acted = data["actions"][:, :, 0] >= 0
    assert acted.sum() > 20
    # every recorded impulse divided by the target's mass lies in [-max_dv, max_dv]
    for ep, t in zip(*np.nonzero(acted)):
        k = int(data["actions"][ep, t, 0])
        dv = data["actions"][ep, t, 1:] / data["mass"][ep, k]
        assert np.all(np.abs(dv) <= max_dv + 1e-12)
    # replay the generator's draws: the recorded impulse is mass * dv exactly
    rng = np.random.default_rng(kw["seed"])
    spec = {**DEFAULT_RANGES, **kw["ranges"]}
    for ep in range(kw["n_episodes"]):
        params = sample_params(rng, spec)
        rng.integers(0, 2**62)  # world seed
        for t in range(kw["steps"]):
            if rng.random() < kw["action_prob"]:
                idx = int(rng.integers(0, params.n_balls))
                dv = rng.uniform(-max_dv, max_dv, size=2)
                assert data["actions"][ep, t].tolist() == [idx, params.mass[idx] * dv[0], params.mass[idx] * dv[1]]
            else:
                assert data["actions"][ep, t].tolist() == [-1.0, 0.0, 0.0]


# --------------------------------------------------------------------------- correction weights (T4)


def test_overlap_correction_keeps_centre_of_mass_and_splits_by_inverse_mass():
    m = np.array([1.0, 4.0])
    start = np.array([[500.0, 500.0], [500.6, 500.3]])  # overlap with r = 0.5 + 0.4
    world = _world(start, np.zeros((2, 2)), [0.5, 0.4], m)
    com0 = (m[:, None] * start).sum(axis=0) / m.sum()
    world.step()
    disp = world.pos - start
    com1 = (m[:, None] * world.pos).sum(axis=0) / m.sum()
    assert np.allclose(com1, com0, rtol=0, atol=1e-12)
    assert np.allclose(m[0] * disp[0], -m[1] * disp[1], rtol=0, atol=1e-12)   # displacement ~ 1/m
    assert np.linalg.norm(disp[0]) == pytest.approx(4.0 * np.linalg.norm(disp[1]), rel=1e-9)
    assert np.hypot(*(world.pos[1] - world.pos[0])) == pytest.approx(0.9, abs=1e-12)  # overlap removed
    assert np.all(world.vel == 0.0)  # at rest: no impulse


def test_separating_overlapped_pair_gets_no_impulse():
    v = np.array([[-1.0, 0.2], [1.5, 0.1]])  # already moving apart along the normal
    world = _world([[500.0, 500.0], [500.7, 500.0]], v, [0.5, 0.4], [1.0, 2.0], restitution=0.5)
    world.step()
    assert np.array_equal(world.vel, v)
    assert np.hypot(*(world.pos[1] - world.pos[0])) >= 0.9 - 1e-12


# --------------------------------------------------------------------------- speed bound (P2)


def _pair_at_fraction(frac: float, offset: float = 0.0, gap: float = 0.5) -> World:
    """Two r = 0.2 m balls closing at ``frac * min(r_i + r_j) / h``."""
    world = _world([[500.0, 500.0], [500.4 + gap, 500.0 + offset]], np.zeros((2, 2)), [0.2, 0.2], [1.0, 1.0])
    h = world.params.dt / world.params.substeps
    v = frac * 0.4 / h
    world.vel[:] = [[v / 2, 0.0], [-v / 2, 0.0]]
    return world


def test_speed_bound_warns_above_and_not_at_the_bound():
    below = _pair_at_fraction(TUNNEL_SAFE_FRACTION * 0.999)
    assert below.travel_fraction() == pytest.approx(TUNNEL_SAFE_FRACTION * 0.999)
    with warnings.catch_warnings():
        warnings.simplefilter("error", TunnellingWarning)
        assert below.check_speed_bound() is True
        below.step()
        below.apply_impulse(0, 0.0, 0.0)
    above = _pair_at_fraction(TUNNEL_SAFE_FRACTION * 1.001)
    with pytest.warns(TunnellingWarning):
        above.step()
    # the warning names the case of the review finding: travel > min(r_i + r_j)
    fast = _pair_at_fraction(1.05)
    with pytest.warns(TunnellingWarning, match="pass through"):
        fast.step()
    # an impulse that pushes a pair over the bound warns at once, in apply_impulse and in step
    slow = _pair_at_fraction(0.1)
    h = slow.params.dt / slow.params.substeps
    with pytest.warns(TunnellingWarning):
        slow.apply_impulse(0, 0.6 / h, 0.0)
    slow = _pair_at_fraction(0.1)
    with pytest.warns(TunnellingWarning):
        slow.step((0, 0.6 / h, 0.0))
    single = _world([[500.0, 500.0]], [[1e4, 0.0]], [0.2], [1.0])
    assert single.travel_fraction() == 0.0  # one ball cannot tunnel through another
    with warnings.catch_warnings():
        warnings.simplefilter("error", TunnellingWarning)
        single.step()


@pytest.mark.parametrize("offset", [0.0, 0.02, 0.05, 0.1])
def test_no_pass_through_at_the_speed_bound(offset):
    with warnings.catch_warnings():
        warnings.simplefilter("error", TunnellingWarning)
        for k in range(40):
            world = _pair_at_fraction(TUNNEL_SAFE_FRACTION * (1 - 1e-9), offset, gap=0.001 + k * 0.005)
            for _ in range(3):
                world.step()
            assert world.pos[0, 0] < world.pos[1, 0], (offset, k)
            assert world.vel[0, 0] < 0.0 < world.vel[1, 0]


def test_default_dataset_stays_below_the_speed_bound():
    with warnings.catch_warnings():
        warnings.simplefilter("error", TunnellingWarning)
        generate_dataset(n_episodes=3, steps=200, seed=3, action_prob=0.5)
