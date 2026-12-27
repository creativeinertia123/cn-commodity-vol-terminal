"""European vanilla option with finite-difference Greeks (ported from DeltaLab pricing/Option_Vanilla + option_base)."""
from __future__ import annotations

import copy
import math

from scipy.stats import norm

ANNUAL_DAYS = 244


def blsprice(s: float, k: float, r: float, q: float, t: float, sigma: float, cp: int) -> float:
    if t <= 0 or sigma <= 0:
        return max(cp * (s - k), 0.0) if cp == 1 else max(k - s, 0.0)
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    c = s * math.exp(-q * t) * norm.cdf(d1) - k * math.exp(-r * t) * norm.cdf(d2)
    p = k * math.exp(-r * t) * norm.cdf(-d2) - s * math.exp(-q * t) * norm.cdf(-d1)
    return float(c if cp == 1 else p)


class OptionVanilla:
    """DeltaLab Option_Vanilla: European Black-Scholes price with central-difference Greeks."""

    def __init__(self, s0: float, k: float, t_days: int, sigma: float, cp: int = 1,
                 r: float = 0.02, q: float = 0.0, exe_mode: str = "Eu") -> None:
        self.s0 = float(s0)
        self.sr: list[float] = []
        self.K = float(k)
        self.T = int(t_days)
        self.sigma = float(sigma)
        self.cp = int(cp)
        self.r = float(r)
        self.q = float(q)
        self.exe_mode = exe_mode

    @property
    def _time_remaining(self) -> int:
        return self.T

    def get_price(self) -> float:
        t_eff = self.T - float(getattr(self, "_intraday_elapsed", 0.0))
        if t_eff <= 0:
            return max(self.cp * (self.s0 - self.K), 0.0)
        t_years = t_eff / ANNUAL_DAYS
        return blsprice(self.s0, self.K, self.r, self.q, t_years, self.sigma, self.cp)

    def _bumped_copy(self, **overrides):
        obj = copy.deepcopy(self)
        for key, val in overrides.items():
            setattr(obj, key, val)
        return obj

    def _theta_overrides(self, dt: int) -> dict:
        return {"sr": list(self.sr) + [self.s0], "T": self.T - dt}

    def _decrement_time(self) -> None:
        self.T -= 1

    def step_forward(self, new_price: float) -> None:
        self.sr = list(self.sr) + [self.s0]
        self.s0 = float(new_price)
        self._decrement_time()

    def get_greeks(self) -> list[float]:
        """Finite-difference [delta, gamma, vega, theta, rho] exactly as DeltaLab OptionBase.get_greeks."""
        if self._time_remaining <= 0:
            return [0.0, 0.0, 0.0, 0.0, 0.0]
        ds = min(20.0, self.s0 / 100.0)
        dz = 0.01
        dt = 1
        dr = 0.01
        p0 = self.get_price()
        pu = self._bumped_copy(s0=self.s0 + ds).get_price()
        pd = self._bumped_copy(s0=self.s0 - ds).get_price()
        delta = (pu - pd) / (2 * ds)
        pu2 = self._bumped_copy(s0=self.s0 + 2 * ds).get_price()
        pd2 = self._bumped_copy(s0=self.s0 - 2 * ds).get_price()
        gamma = (pu2 - 2 * p0 + pd2) / (4 * ds ** 2)
        vup = self._bumped_copy(sigma=self.sigma + dz).get_price()
        vdn = self._bumped_copy(sigma=self.sigma - dz).get_price()
        vega = (vup - vdn) / (2 * dz)
        p_theta = self._bumped_copy(**self._theta_overrides(dt)).get_price()
        theta = (p_theta - p0) / (dt / ANNUAL_DAYS)
        rup = self._bumped_copy(r=self.r + dr).get_price()
        rdn = self._bumped_copy(r=self.r - dr).get_price()
        rho = (rup - rdn) / 2
        return [float(delta), float(gamma), float(vega), float(theta), float(rho)]
