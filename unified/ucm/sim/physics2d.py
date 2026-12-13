"""Deterministic 2-D rigid-ball simulator (numpy float64).

The world is an axis-aligned box ``[0, width] x [0, height]`` holding ``n``
balls. Gravity points down (towards ``y = 0``). Units are SI-like and
consistent throughout:

* length in metres (m), time in seconds (s), mass in kilograms (kg)
* velocity in m/s, impulse in kg*m/s, energy in joules (kg*m^2/s^2)
* ``gravity`` in m/s^2 (a non-negative magnitude, acting along -y)
* ``friction`` is a linear drag rate in 1/s: ``dv/dt = -friction * v``
* ``restitution`` is dimensionless in [0, 1] and is used for both
  ball-ball and ball-wall contacts

Each call to :meth:`World.step` advances time by ``dt`` using ``substeps``
semi-implicit Euler sub-steps of length ``h = dt / substeps``. Every sub-step
does, in this order:

1. free flight: gravity and drag update the velocity, then the new velocity
   moves the position (semi-implicit Euler). For a constant field this step
   never raises kinetic + potential energy (it loses ``0.5 m g^2 h^2``);
2. wall contacts: each ball is clamped inside the box and its velocity
   component into the wall is reflected with restitution;
3. ball-ball contacts: an impulse along the contact normal (approaching pairs
   only) followed by a positional correction that removes the overlap;
4. wall contacts again, so every ball ends the sub-step inside the box.

Positional corrections are not physical forces, so they could create energy
when they lift a ball against gravity (a floor clamp, or a ball pushed up off
another ball that rests on a wall). Every such lift is paid for: first from the
lifted ball's own vertical kinetic energy, then from the energy the sub-step
has already lost ("slack": energy at the sub-step start minus the current
energy), then from the ball's own horizontal kinetic energy, then (for
ball-ball corrections) from the kinetic energy of the balls in the same
contact cluster. Spending the slack before horizontal motion means a ball
rolling or sliding along the floor is not braked by the floor clamp: with
``friction = 0`` its horizontal velocity is unchanged (no hidden floor
friction). A ball-ball correction that
cannot be paid for does not lift the ball; the partner moves instead. As a
result, with ``restitution <= 1`` and no actions the mechanical energy does
not increase (up to float rounding).

Speed bound (no continuous collision detection): contacts are detected from
end-of-sub-step positions only, and the contact normal comes from the current
centre offset. If two balls travel deep into each other within one sub-step
the normal is wrong, and once their centres have crossed they pass through
each other. Contacts are reliable while

    max relative speed * h <= TUNNEL_SAFE_FRACTION * min(r_i + r_j)

(``h = dt / substeps``; ``TUNNEL_SAFE_FRACTION = 0.5``). Measured with two
r = 0.2 m balls and small lateral offsets: no pass-through up to 0.7 of
``min(r_i + r_j) / h``, first pass-throughs at about 0.8, and head-on
pass-through is certain to be possible above 1.0. :meth:`World.step` and
:meth:`World.apply_impulse` emit a :class:`TunnellingWarning` (a warning, not
an error) when the bound is exceeded; raise ``substeps`` or lower the speeds.
The default dataset stays below 0.2 of the bound's speed limit.

Everything is deterministic: the only randomness is the initial state, drawn
from ``numpy.random.default_rng(seed)``, and collision pairs are processed in a
fixed order (bottom-up by height, ties by ball index).
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

Action = Optional[Tuple[float, float, float]]

__all__ = [
    "PhysicsParams",
    "TUNNEL_SAFE_FRACTION",
    "TunnellingWarning",
    "World",
    "DEFAULT_RANGES",
    "sample_params",
    "generate_dataset",
    "params_from_dataset",
]


#: Fraction of ``min(r_i + r_j)`` that the fastest pair may close in one
#: sub-step before contacts become unreliable (see the module docstring).
TUNNEL_SAFE_FRACTION = 0.5


class TunnellingWarning(RuntimeWarning):
    """Balls move fast enough to pass through each other within one sub-step."""


@dataclass
class PhysicsParams:
    """Physical constants and integration settings of one world.

    Attributes:
        radius: per-ball radius in m, shape (n,).
        mass: per-ball mass in kg, shape (n,).
        width: box width in m (x range is [0, width]).
        height: box height in m (y range is [0, height]).
        gravity: gravitational acceleration magnitude in m/s^2, acting along -y.
        restitution: coefficient of restitution in [0, 1] for ball-ball and
            ball-wall contacts (1 = elastic, 0 = perfectly inelastic).
        friction: linear drag rate in 1/s (0 = no drag).
        dt: duration of one :meth:`World.step` in s.
        substeps: number of integration sub-steps per step.
        init_speed: initial velocity components are drawn uniformly from
            [-init_speed, init_speed] m/s.
        collision_iters: maximum number of ball-ball resolution passes per
            sub-step (each pass re-detects overlaps).
    """

    radius: np.ndarray
    mass: np.ndarray
    width: float = 10.0
    height: float = 10.0
    gravity: float = 9.81
    restitution: float = 0.9
    friction: float = 0.0
    dt: float = 0.02
    substeps: int = 8
    init_speed: float = 2.0
    collision_iters: int = 4

    def __post_init__(self) -> None:
        """Coerce array fields to float64 and check that the values are valid."""
        self.radius = np.asarray(self.radius, dtype=np.float64).reshape(-1).copy()
        self.mass = np.asarray(self.mass, dtype=np.float64).reshape(-1).copy()
        self.width = float(self.width)
        self.height = float(self.height)
        self.gravity = float(self.gravity)
        self.restitution = float(self.restitution)
        self.friction = float(self.friction)
        self.dt = float(self.dt)
        self.substeps = int(self.substeps)
        self.init_speed = float(self.init_speed)
        self.collision_iters = int(self.collision_iters)
        if self.radius.shape != self.mass.shape:
            raise ValueError("radius and mass must have the same length")
        if self.radius.size < 1:
            raise ValueError("need at least one ball")
        if np.any(self.radius <= 0) or np.any(self.mass <= 0):
            raise ValueError("radii and masses must be positive")
        if np.any(2.0 * self.radius >= min(self.width, self.height)):
            raise ValueError("every ball must fit inside the box")
        if not 0.0 <= self.restitution <= 1.0:
            raise ValueError("restitution must be in [0, 1]")
        if self.gravity < 0 or self.friction < 0:
            raise ValueError("gravity and friction must be non-negative")
        if self.dt <= 0 or self.substeps < 1 or self.collision_iters < 1:
            raise ValueError("dt must be positive; substeps and collision_iters >= 1")

    @property
    def n_balls(self) -> int:
        """Number of balls in the world."""
        return int(self.radius.size)

    @classmethod
    def uniform(cls, n_balls: int, radius: float = 0.3, mass: float = 1.0, **kwargs: Any) -> "PhysicsParams":
        """Build params with ``n_balls`` identical balls (radius in m, mass in kg)."""
        return cls(radius=np.full(n_balls, radius), mass=np.full(n_balls, mass), **kwargs)


class World:
    """A box of balls that can be stepped forward and nudged with impulses.

    State is held in ``pos`` (n, 2) in m and ``vel`` (n, 2) in m/s, both float64.
    """

    def __init__(self, params: PhysicsParams, seed: int = 0) -> None:
        """Create a world and draw a non-overlapping random initial state from ``seed``."""
        self.params = params
        self.seed = int(seed)
        self.time = 0.0  # simulated seconds since creation
        self.step_count = 0
        rng = np.random.default_rng(self.seed)
        self.pos = self._place_balls(rng)
        s = params.init_speed
        self.vel = rng.uniform(-s, s, size=(params.n_balls, 2))
        self._inv_mass = 1.0 / params.mass
        self._energy_ref = 0.0  # J; energy at the start of the current sub-step

    # ------------------------------------------------------------------ setup
    def _place_balls(self, rng: np.random.Generator, max_tries: int = 10_000) -> np.ndarray:
        """Rejection-sample ball centres (m) inside the box with no overlaps."""
        p = self.params
        pos = np.zeros((p.n_balls, 2))
        for i in range(p.n_balls):
            r = p.radius[i]
            for _ in range(max_tries):
                c = np.array([rng.uniform(r, p.width - r), rng.uniform(r, p.height - r)])
                if i == 0 or np.all(np.hypot(*(pos[:i] - c).T) >= p.radius[:i] + r):
                    pos[i] = c
                    break
            else:
                raise ValueError("could not place balls without overlap; box too crowded")
        return pos

    def set_state(self, pos: np.ndarray, vel: np.ndarray) -> None:
        """Overwrite positions (m) and velocities (m/s); both shape (n, 2)."""
        pos = np.asarray(pos, dtype=np.float64)
        vel = np.asarray(vel, dtype=np.float64)
        shape = (self.params.n_balls, 2)
        if pos.shape != shape or vel.shape != shape:
            raise ValueError(f"pos and vel must have shape {shape}")
        self.pos = pos.copy()
        self.vel = vel.copy()

    def copy(self) -> "World":
        """Return an independent deep copy of this world (params, state, clock)."""
        other = World.__new__(World)
        other.params = self.params
        other.seed = self.seed
        other.time = self.time
        other.step_count = self.step_count
        other.pos = self.pos.copy()
        other.vel = self.vel.copy()
        other._inv_mass = self._inv_mass.copy()
        other._energy_ref = self._energy_ref
        return other

    # --------------------------------------------------------------- readouts
    def obs(self) -> np.ndarray:
        """Return the observation, shape (n, 4): x (m), y (m), vx (m/s), vy (m/s)."""
        return np.concatenate([self.pos, self.vel], axis=1)

    def kinetic_energy(self) -> float:
        """Total kinetic energy sum(0.5 m |v|^2) in J."""
        return float(0.5 * np.sum(self.params.mass * np.sum(self.vel**2, axis=1)))

    def potential_energy(self) -> float:
        """Total gravitational potential energy sum(m g y) in J (zero at the floor y=0)."""
        return float(self.params.gravity * np.sum(self.params.mass * self.pos[:, 1]))

    def energy(self) -> float:
        """Total mechanical energy (kinetic + potential) in J."""
        return self.kinetic_energy() + self.potential_energy()

    def momentum(self) -> np.ndarray:
        """Total linear momentum sum(m v), shape (2,), in kg*m/s."""
        return np.sum(self.params.mass[:, None] * self.vel, axis=0)

    # ---------------------------------------------------------------- control
    def apply_impulse(self, index: int, impulse_x: float, impulse_y: float) -> None:
        """Apply an instantaneous impulse (kg*m/s) to one ball: v += impulse / mass.

        Warns with :class:`TunnellingWarning` if the new velocities exceed the
        speed bound in the module docstring.
        """
        self._impulse(index, impulse_x, impulse_y)
        self.check_speed_bound()

    def _impulse(self, index: int, impulse_x: float, impulse_y: float) -> None:
        """Apply an impulse without the speed-bound check."""
        i = int(index)
        if not 0 <= i < self.params.n_balls:
            raise IndexError(f"ball index {i} out of range")
        self.vel[i, 0] += float(impulse_x) * self._inv_mass[i]
        self.vel[i, 1] += float(impulse_y) * self._inv_mass[i]

    def travel_fraction(self) -> float:
        """Largest pairwise relative speed times the sub-step length, divided
        by the smallest ``r_i + r_j`` (dimensionless; 0 for a single ball).
        Contacts are reliable while this is <= ``TUNNEL_SAFE_FRACTION``."""
        n = self.params.n_balls
        if n < 2:
            return 0.0
        iu = np.triu_indices(n, 1)
        d = self.vel[:, None, :] - self.vel[None, :, :]
        rel = np.hypot(d[..., 0], d[..., 1])[iu]
        rsum = (self.params.radius[:, None] + self.params.radius[None, :])[iu]
        h = self.params.dt / self.params.substeps
        return float(rel.max() * h / rsum.min())

    def check_speed_bound(self) -> bool:
        """Warn (TunnellingWarning) and return False when the current velocities
        exceed the speed bound; return True otherwise (raises only if the
        warning filter turns TunnellingWarning into an error)."""
        frac = self.travel_fraction()
        if frac > TUNNEL_SAFE_FRACTION:
            h = self.params.dt / self.params.substeps
            warnings.warn(
                f"max relative speed * h is {frac:.3g} x min(r_i + r_j) (h = {h:.3g} s), above the "
                f"safe {TUNNEL_SAFE_FRACTION}: balls may pass through each other; raise substeps "
                "or lower the speeds",
                TunnellingWarning,
                stacklevel=3,
            )
            return False
        return True

    def step(self, action: Action = None) -> np.ndarray:
        """Advance the world by ``dt`` seconds and return the new observation (n, 4).

        ``action`` is ``None`` or ``(ball_index, impulse_x, impulse_y)``; the
        impulse (kg*m/s) is applied before integration. A negative ball index
        means "no action", matching the dataset encoding. Warns with
        :class:`TunnellingWarning` (once per step) when the velocities at the
        start of the step exceed the speed bound in the module docstring.
        """
        if action is not None and int(action[0]) >= 0:
            self._impulse(int(action[0]), action[1], action[2])
        self.check_speed_bound()
        h = self.params.dt / self.params.substeps
        for _ in range(self.params.substeps):
            self._energy_ref = self.energy()  # J; budget for positional lifts this sub-step
            self._free_flight(h)
            self._resolve_walls()
            self._resolve_ball_contacts()
            self._resolve_walls()
        self.time += self.params.dt
        self.step_count += 1
        return self.obs()

    # -------------------------------------------------------------- internals
    def _free_flight(self, h: float) -> None:
        """Semi-implicit Euler over ``h`` seconds: gravity and drag on v, then x += h v."""
        p = self.params
        self.vel[:, 1] -= p.gravity * h
        if p.friction > 0.0:
            # Implicit (backward Euler) drag: unconditionally stable, never flips sign.
            self.vel *= 1.0 / (1.0 + p.friction * h)
        self.pos += h * self.vel

    def _overlapping_pairs(self) -> Tuple[np.ndarray, np.ndarray]:
        """Return index arrays (i, j), i < j, of overlapping ball pairs in row-major order."""
        d = self.pos[None, :, :] - self.pos[:, None, :]
        dist2 = np.sum(d * d, axis=2)
        rsum = self.params.radius[:, None] + self.params.radius[None, :]
        hit = np.triu(dist2 < rsum * rsum, k=1)
        return np.nonzero(hit)

    def _correction(
        self,
        i: int,
        j: int,
        normal: np.ndarray,
        overlap: float,
        no_lift: Tuple[bool, bool],
        no_drop: Tuple[bool, bool],
    ) -> Tuple[np.ndarray, np.ndarray, float, np.ndarray, np.ndarray]:
        """Plan how the overlapping pair (i, j) is pushed apart without crossing a wall.

        Ball i moves along ``-dir_i`` and ball j along ``+dir_j``; each is the
        contact ``normal`` with blocked axes set to zero. An axis is blocked
        for a ball when moving along it would take the ball past a wall (that
        wall then carries the load), via ``no_lift`` (flags for i, j) when it
        would lift the ball, and via ``no_drop`` when it would lower a ball
        that is already supported from below. Returns ``(dir_i, dir_j, w_eff, shift_i,
        shift_j)`` where ``w_eff = w_i |dir_i|^2 + w_j |dir_j|^2`` (1/kg, with
        ``w`` = 1/mass) and the shifts (m) remove the overlap ``overlap`` (m)
        along the normal, split by effective inverse mass.
        """
        p = self.params
        balls = (i, j)
        signs = (-1.0, 1.0)
        free = [np.ones(2), np.ones(2)]
        for b in range(2):
            if (no_lift[b] and signs[b] * normal[1] > 0.0) or (no_drop[b] and signs[b] * normal[1] < 0.0):
                free[b][1] = 0.0
        lo = np.stack([p.radius[[i, j]], p.radius[[i, j]]], axis=1)  # min x, y per ball
        hi = np.stack([p.width - p.radius[[i, j]], p.height - p.radius[[i, j]]], axis=1)
        for _ in range(5):  # each round blocks at least one more of the 4 axes, or stops
            dirs = [free[0] * normal, free[1] * normal]
            w_eff = sum(self._inv_mass[k] * float(d @ d) for k, d in zip(balls, dirs))
            if w_eff <= 0.0:
                zero = np.zeros(2)
                return dirs[0], dirs[1], 0.0, zero, zero
            shifts = [signs[b] * (overlap * self._inv_mass[balls[b]] / w_eff) * dirs[b] for b in range(2)]
            changed = False
            for b in range(2):
                new = self.pos[balls[b]] + shifts[b]
                for axis in range(2):
                    crosses = (shifts[b][axis] < 0.0 and new[axis] < lo[b, axis]) or (
                        shifts[b][axis] > 0.0 and new[axis] > hi[b, axis]
                    )
                    if crosses and free[b][axis] != 0.0:
                        free[b][axis] = 0.0
                        changed = True
            if not changed:
                break
        return dirs[0], dirs[1], w_eff, shifts[0], shifts[1]

    def _resolve_ball_contacts(self) -> None:
        """Apply contact impulses and positional corrections to overlapping ball pairs.

        Overlapping pairs are processed bottom-up (by the lower ball's height,
        ties in index order), up to ``collision_iters`` passes. For each pair,
        with unit normal ``n`` pointing from ball i to ball j:

        * a ball that the correction would push past a wall may not move
          along that wall's axis (the wall carries the load, see
          :meth:`_correction`). A ball lifted off such a blocked ball is
          itself marked as supported for the rest of the sub-step and is not
          pushed down by balls above it ("shock propagation"), so a resting
          stack is held up in one pass instead of sinking. The free directions are ``dir_i``/``dir_j``
          (``n`` with blocked axes zeroed) and the effective inverse mass of
          the pair along ``n`` is
          ``W = w_i |dir_i|^2 + w_j |dir_j|^2`` (``w`` = 1/mass, in 1/kg);
        * if the balls approach (``v_rel = v_j . dir_j - v_i . dir_i < 0``,
          m/s; this is ``(v_j - v_i) . n`` when no wall is involved) an impulse
          ``J = -(1+e) v_rel / W`` (kg*m/s) is applied:
          ``v_i -= J w_i dir_i``, ``v_j += J w_j dir_j``. This gives
          ``v_rel' = -e v_rel`` and changes kinetic energy by
          ``J (1-e) v_rel / 2 <= 0``; with no wall involved it conserves
          momentum exactly;
        * the overlap (m) is removed with the same weights. With no wall
          involved the centre of mass, and so the potential energy, is
          unchanged. If a ball is lifted, the potential energy gained is paid
          for (see :meth:`_pay_lift`; the ball's contact cluster this pass may
          contribute kinetic energy); if that is not affordable the ball's
          upward motion is blocked and the partner moves instead (if neither
          can move, the overlap is left for the next sub-step).
        """
        p = self.params
        e = p.restitution
        radius = p.radius
        supported = np.zeros(p.n_balls, dtype=bool)  # held up from below this sub-step
        for _ in range(p.collision_iters):
            ii, jj = self._overlapping_pairs()
            if ii.size == 0:
                return
            cluster = _clusters(p.n_balls, ii, jj)
            low = np.minimum(self.pos[ii, 1], self.pos[jj, 1])
            order = np.lexsort((jj, ii, low))  # bottom-up, ties by index: deterministic
            for i, j in zip(ii[order].tolist(), jj[order].tolist()):
                delta = self.pos[j] - self.pos[i]
                dist = float(np.hypot(delta[0], delta[1]))
                overlap = radius[i] + radius[j] - dist
                if overlap <= 0.0:
                    continue  # already separated by an earlier correction in this pass
                normal = delta / dist if dist > 0.0 else np.array([1.0, 0.0])
                wi, wj = self._inv_mass[i], self._inv_mass[j]

                no_drop = (bool(supported[i]), bool(supported[j]))
                dir_i, dir_j, w_eff, shift_i, shift_j = self._correction(
                    i, j, normal, overlap, (False, False), no_drop
                )
                if w_eff <= 0.0:
                    continue  # both balls jammed against walls; nothing can move
                # Approach speed along the free directions (m/s); equals (v_j - v_i) . n
                # when no wall is involved.
                v_rel = float(self.vel[j] @ dir_j - self.vel[i] @ dir_i)
                if v_rel < 0.0:  # approaching: exchange impulse along the normal
                    j_mag = -(1.0 + e) * v_rel / w_eff
                    self.vel[i] -= (j_mag * wi) * dir_i
                    self.vel[j] += (j_mag * wj) * dir_j

                # Potential energy gained by the correction (J); > 0 only next to a wall.
                lift = p.gravity * (p.mass[i] * shift_i[1] + p.mass[j] * shift_j[1])
                if lift > 0.0:
                    k = j if shift_j[1] > 0.0 else i
                    helpers = [b for b in range(p.n_balls) if cluster[b] == cluster[k] and b != k]
                    if lift > self._affordable(k, helpers):
                        no_lift = (k == i, k == j)
                        dir_i, dir_j, w_eff, shift_i, shift_j = self._correction(
                            i, j, normal, overlap, no_lift, no_drop
                        )
                        if w_eff <= 0.0:
                            continue
                        lift = p.gravity * (p.mass[i] * shift_i[1] + p.mass[j] * shift_j[1])
                    if lift > 0.0:
                        self._pay_lift(k, lift, helpers)
                self.pos[i] += shift_i
                self.pos[j] += shift_j
                # A ball pushed up off a partner that could not move down is supported.
                if normal[1] > 0.0 and dir_i[1] == 0.0 and shift_j[1] > 0.0:
                    supported[j] = True
                elif normal[1] < 0.0 and dir_j[1] == 0.0 and shift_i[1] > 0.0:
                    supported[i] = True

    def _slack(self) -> float:
        """Energy (J) already lost in this sub-step: start energy minus current energy, >= 0."""
        return max(0.0, self._energy_ref - self.energy())

    def _affordable(self, k: int, helpers: Sequence[int] = ()) -> float:
        """Largest lift energy (J) :meth:`_pay_lift` can cover for ball ``k`` right now."""
        ke = 0.5 * float(np.sum(self.params.mass[[k, *helpers]] * np.sum(self.vel[[k, *helpers]] ** 2, axis=1)))
        tol = 1e-12 * (abs(self._energy_ref) + 1.0)  # rounding allowance, J
        return self._slack() + ke + tol

    def _pay_lift(self, k: int, amount: float, helpers: Sequence[int] = ()) -> float:
        """Pay ``amount`` J of potential energy for lifting ball ``k``; return the unpaid part (J).

        Call before moving the ball. The payment comes, in order, from ball
        ``k``'s vertical kinetic energy, the sub-step slack (no state change),
        its horizontal kinetic energy (speeds shrink, signs kept), and finally
        the kinetic energy of ``helpers`` (balls in the same contact cluster,
        all velocities scaled by one factor). Spending the ball's vertical
        motion first is what lets a resting stack stay at rest: the bounce
        velocity a clamp or contact just gave the ball is used up by the lift.
        Spending the slack before the horizontal motion is what keeps a ball
        sliding along a frictionless floor at constant speed: the floor clamp
        lifts it by ``g h^2`` every sub-step, and that energy is already in the
        slack (lost by free flight and the floor reflection).
        """
        slack = self._slack()  # measured before any velocity is reduced here
        remaining = amount
        m = self.params.mass[k]

        def take_axis(axis: int, rem: float) -> float:
            ke_axis = 0.5 * m * self.vel[k, axis] ** 2
            take = min(ke_axis, rem)
            if take > 0.0:
                self.vel[k, axis] *= np.sqrt((ke_axis - take) / ke_axis)
            return rem - max(take, 0.0)

        remaining = take_axis(1, remaining)
        if remaining > 0.0:
            remaining -= min(remaining, slack)
        if remaining > 0.0:
            remaining = take_axis(0, remaining)
        if remaining > 0.0 and len(helpers) > 0:
            idx = list(helpers)
            ke_h = 0.5 * float(np.sum(self.params.mass[idx] * np.sum(self.vel[idx] ** 2, axis=1)))
            take = min(ke_h, remaining)
            if take > 0.0:
                self.vel[idx] *= np.sqrt((ke_h - take) / ke_h)
                remaining -= take
        return max(0.0, remaining)

    def _resolve_walls(self) -> None:
        """Clamp balls inside the box and reflect their velocity into the wall with restitution.

        A floor clamp lifts the ball against gravity by the penetration depth
        ``d`` (m); the ``m g d`` joules are paid for with :meth:`_pay_lift`.
        """
        p = self.params
        e = p.restitution
        r = p.radius
        x, y = self.pos[:, 0], self.pos[:, 1]
        vx, vy = self.vel[:, 0], self.vel[:, 1]

        left = x < r
        vx[left] = np.where(vx[left] < 0.0, -e * vx[left], vx[left])
        x[left] = r[left]

        right = x > p.width - r
        vx[right] = np.where(vx[right] > 0.0, -e * vx[right], vx[right])
        x[right] = p.width - r[right]

        top = y > p.height - r
        vy[top] = np.where(vy[top] > 0.0, -e * vy[top], vy[top])
        y[top] = p.height - r[top]

        for k in np.nonzero(y < r)[0].tolist():
            if vy[k] < 0.0:
                vy[k] = -e * vy[k]
            if p.gravity > 0.0:
                self._pay_lift(k, p.mass[k] * p.gravity * (r[k] - y[k]))
            y[k] = r[k]


def _clusters(n: int, ii: np.ndarray, jj: np.ndarray) -> list:
    """Label the connected components of the contact graph on ``n`` balls.

    ``ii``/``jj`` are the endpoints of contacting pairs. Returns a list of
    ``n`` ints; balls in the same component share a label (the smallest
    ball index in it), so the result is deterministic.
    """
    label = list(range(n))

    def root(a: int) -> int:
        while label[a] != a:
            a = label[a]
        return a

    for a, b in zip(ii.tolist(), jj.tolist()):
        ra, rb = root(a), root(b)
        if ra != rb:
            label[max(ra, rb)] = min(ra, rb)
    return [root(a) for a in range(n)]


# ---------------------------------------------------------------------------
# Domain randomisation and datasets
# ---------------------------------------------------------------------------

Range = Union[float, int, Tuple[float, float], Sequence[float]]

#: Default domain-randomisation ranges. A 2-sequence (lo, hi) is sampled
#: uniformly (inclusive integers for ``n_balls``); a scalar is used as is.
DEFAULT_RANGES: dict = {
    "n_balls": (2, 6),
    "radius": (0.2, 0.5),  # m
    "mass": (0.5, 2.0),  # kg
    "width": (8.0, 12.0),  # m
    "height": (8.0, 12.0),  # m
    "gravity": (0.0, 15.0),  # m/s^2
    "restitution": (0.5, 1.0),
    "friction": (0.0, 0.5),  # 1/s
    "dt": 0.02,  # s
    "substeps": 8,
    "init_speed": 2.0,  # m/s
}


def _draw(rng: np.random.Generator, spec: Range) -> float:
    """Draw a float uniformly from a (lo, hi) spec, or return a scalar spec unchanged."""
    if isinstance(spec, (tuple, list, np.ndarray)):
        lo, hi = float(spec[0]), float(spec[1])
        return float(rng.uniform(lo, hi)) if hi > lo else lo
    return float(spec)


def sample_params(rng: np.random.Generator, ranges: Optional[Mapping[str, Range]] = None) -> PhysicsParams:
    """Sample random :class:`PhysicsParams` for domain randomisation.

    ``ranges`` overrides entries of :data:`DEFAULT_RANGES` (same keys). Masses
    and radii are drawn independently per ball. Draw order is fixed, so the
    result depends only on the generator state.
    """
    spec = dict(DEFAULT_RANGES)
    if ranges:
        spec.update(ranges)
    nb = spec["n_balls"]
    if isinstance(nb, (tuple, list, np.ndarray)):
        n = int(rng.integers(int(nb[0]), int(nb[1]) + 1))
    else:
        n = int(nb)
    radius = np.array([_draw(rng, spec["radius"]) for _ in range(n)])
    mass = np.array([_draw(rng, spec["mass"]) for _ in range(n)])
    return PhysicsParams(
        radius=radius,
        mass=mass,
        width=_draw(rng, spec["width"]),
        height=_draw(rng, spec["height"]),
        gravity=_draw(rng, spec["gravity"]),
        restitution=min(1.0, max(0.0, _draw(rng, spec["restitution"]))),
        friction=_draw(rng, spec["friction"]),
        dt=_draw(rng, spec["dt"]),
        substeps=int(round(_draw(rng, spec["substeps"]))),
        init_speed=_draw(rng, spec["init_speed"]),
    )


def _max_balls(ranges: Mapping[str, Range]) -> int:
    """Largest ball count the ranges allow (the padded N dimension of a dataset)."""
    nb = ranges["n_balls"]
    return int(nb[1]) if isinstance(nb, (tuple, list, np.ndarray)) else int(nb)


def generate_dataset(
    n_episodes: int,
    steps: int,
    seed: int,
    action_prob: float,
    out_path: Optional[Union[str, Path]] = None,
    ranges: Optional[Mapping[str, Range]] = None,
    max_delta_v: float = 3.0,
) -> dict:
    """Simulate randomised episodes and return them as padded numpy arrays.

    At every step, with probability ``action_prob``, one random ball receives
    an impulse ``mass * dv`` (kg*m/s) with each ``dv`` component uniform in
    [-max_delta_v, max_delta_v] m/s; otherwise no action is taken.

    Returns a dict with (E = n_episodes, T = steps, N = max balls):
        obs [E, T+1, N, 4] float64: x, y, vx, vy; padded balls are all zeros.
        mask [E, N] bool: True where the ball exists.
        actions [E, T, 3] float64: (ball_index, impulse_x, impulse_y);
            ball_index -1 (and zero impulse) means no action.
        n_balls [E] int64, radius [E, N], mass [E, N] (zero padded),
        width, height, gravity, restitution, friction, dt, init_speed [E] float64,
        substeps [E] int64, world_seed [E] int64 (seed passed to World),
        seed: the dataset seed (0-d int64).
    When ``out_path`` is given, the same arrays are written with
    ``numpy.savez_compressed`` (an ``.npz`` file).
    """
    spec = dict(DEFAULT_RANGES)
    if ranges:
        spec.update(ranges)
    n_max = _max_balls(spec)
    rng = np.random.default_rng(seed)
    E, T = int(n_episodes), int(steps)

    data = {
        "obs": np.zeros((E, T + 1, n_max, 4)),
        "mask": np.zeros((E, n_max), dtype=bool),
        "actions": np.zeros((E, T, 3)),
        "n_balls": np.zeros(E, dtype=np.int64),
        "radius": np.zeros((E, n_max)),
        "mass": np.zeros((E, n_max)),
        "width": np.zeros(E),
        "height": np.zeros(E),
        "gravity": np.zeros(E),
        "restitution": np.zeros(E),
        "friction": np.zeros(E),
        "dt": np.zeros(E),
        "init_speed": np.zeros(E),
        "substeps": np.zeros(E, dtype=np.int64),
        "world_seed": np.zeros(E, dtype=np.int64),
        "seed": np.array(seed, dtype=np.int64),
    }
    data["actions"][:, :, 0] = -1.0

    for ep in range(E):
        params = sample_params(rng, spec)
        n = params.n_balls
        world_seed = int(rng.integers(0, 2**62))
        world = World(params, seed=world_seed)

        data["n_balls"][ep] = n
        data["mask"][ep, :n] = True
        data["radius"][ep, :n] = params.radius
        data["mass"][ep, :n] = params.mass
        for key in ("width", "height", "gravity", "restitution", "friction", "dt", "init_speed", "substeps"):
            data[key][ep] = getattr(params, key)
        data["world_seed"][ep] = world_seed

        data["obs"][ep, 0, :n] = world.obs()
        for t in range(T):
            action = None
            if rng.random() < action_prob:
                idx = int(rng.integers(0, n))
                dv = rng.uniform(-max_delta_v, max_delta_v, size=2)
                action = (idx, float(params.mass[idx] * dv[0]), float(params.mass[idx] * dv[1]))
                data["actions"][ep, t] = action
            data["obs"][ep, t + 1, :n] = world.step(action)

    if out_path is not None:
        np.savez_compressed(out_path, **data)
    return data


def params_from_dataset(data: Mapping[str, np.ndarray], episode: int) -> PhysicsParams:
    """Rebuild the :class:`PhysicsParams` of one episode stored by :func:`generate_dataset`."""
    n = int(data["n_balls"][episode])
    return PhysicsParams(
        radius=data["radius"][episode, :n],
        mass=data["mass"][episode, :n],
        width=float(data["width"][episode]),
        height=float(data["height"][episode]),
        gravity=float(data["gravity"][episode]),
        restitution=float(data["restitution"][episode]),
        friction=float(data["friction"][episode]),
        dt=float(data["dt"][episode]),
        substeps=int(data["substeps"][episode]),
        init_speed=float(data["init_speed"][episode]),
    )
