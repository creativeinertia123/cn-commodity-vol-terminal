"""Delta dynamic hedge backtest on daily underlying prices (ported from DeltaLab pricing/hedge_backtest)."""
from __future__ import annotations

import copy
import math
from typing import Any

import numpy as np

from .option_vanilla import ANNUAL_DAYS, OptionVanilla


class HedgeStrategy:
    name = "base"

    def should_hedge(self, ctx: dict[str, Any]) -> bool:
        raise NotImplementedError


class FixedFreqStrategy(HedgeStrategy):
    name = "fixed_freq"

    def __init__(self, hedge_freq: int = 1) -> None:
        self.hedge_freq = max(1, int(hedge_freq))

    def should_hedge(self, ctx: dict[str, Any]) -> bool:
        return (int(ctx["i"]) % self.hedge_freq) == 0


class SigmaBandStrategy(HedgeStrategy):
    name = "sigma_band"

    def __init__(self, k: float = 0.5, sigma_source: str = "implied", window_days: int = 20) -> None:
        self.k = float(k)
        self.sigma_source = str(sigma_source).lower()
        self.window_days = int(window_days)
        self._last_trigger_i = 0

    def _sigma_ref(self, ctx: dict[str, Any]) -> float:
        if self.sigma_source == "implied":
            return float(ctx["sigma_impl"])
        lr = ctx.get("log_ret_hist")
        if lr is None or len(lr) < 3:
            return float(ctx["sigma_impl"])
        mask = np.ones(len(lr), dtype=bool)
        i_trig = int(self._last_trigger_i)
        if 0 < i_trig <= len(lr):
            mask[i_trig - 1] = False
        clean = lr[mask]
        tail = clean[-self.window_days:]
        if len(tail) < 2:
            return float(ctx["sigma_impl"])
        std = float(np.std(tail, ddof=1))
        return std * math.sqrt(ANNUAL_DAYS) if np.isfinite(std) and std > 0 else float(ctx["sigma_impl"])

    def should_hedge(self, ctx: dict[str, Any]) -> bool:
        sigma_ref = self._sigma_ref(ctx)
        if sigma_ref <= 0:
            return False
        bars_since = max(1, int(ctx["i"]) - int(ctx["i_last"]))
        threshold = self.k * sigma_ref * math.sqrt(bars_since * float(ctx["dt_bar"]))
        s_last = float(ctx["S_last"])
        if s_last <= 0:
            return False
        triggered = abs(math.log(float(ctx["S"]) / s_last)) >= threshold
        if triggered:
            self._last_trigger_i = int(ctx["i"])
        return triggered


class HedgeBacktest:
    """DeltaLab HedgeBacktest daily-price core: fixed-frequency or sigma-band delta rebalancing."""

    def __init__(self, option: OptionVanilla, prices: list[float] | np.ndarray, hedge_freq: int = 1,
                 tc_rate: float = 0.0, position: int = 1, quantity: float = 1.0, multiplier: float = 0.0,
                 strategy: HedgeStrategy | None = None, slippage_bps: float = 0.0) -> None:
        self.option_init = copy.deepcopy(option)
        self.prices = np.asarray(prices, dtype=float).reshape(-1)
        if len(self.prices) < 2:
            raise ValueError("price series needs at least 2 points")
        t_rem = int(option._time_remaining)
        need = t_rem + 1
        if len(self.prices) < need:
            raise ValueError(f"price series length {len(self.prices)} < required {need}")
        self.prices = self.prices[:need]
        self.hedge_freq = max(1, int(hedge_freq))
        self.tc_rate = float(tc_rate)
        self.position = int(position)
        self.quantity = float(quantity)
        self.multiplier = float(multiplier)
        self.slippage_bps = float(slippage_bps)
        self.strategy = strategy if strategy is not None else FixedFreqStrategy(self.hedge_freq)
        self._results: dict[str, Any] | None = None

    def _round_to_lots(self, target: float) -> float:
        mult = self.multiplier
        if mult <= 0:
            return target
        return (math.floor(target / mult) if target >= 0 else -math.floor(-target / mult)) * mult

    def run(self) -> dict[str, Any]:
        option = copy.deepcopy(self.option_init)
        S = self.prices
        n = len(S) - 1
        dt_bar = 1.0 / ANNUAL_DAYS
        pos = self.position
        qty = self.quantity
        sl_rate = self.slippage_bps * 1e-4
        V = np.zeros(n + 1)
        delta = np.zeros(n + 1)
        gamma = np.zeros(n + 1)
        vega = np.zeros(n + 1)
        theta = np.zeros(n + 1)
        rho = np.zeros(n + 1)
        H = np.zeros(n + 1)
        TC = np.zeros(n + 1)
        triggered = np.zeros(n + 1, dtype=bool)
        triggered[0] = True

        def _cost(units: float, price: float) -> float:
            if units == 0:
                return 0.0
            sign = 1.0 if units > 0 else -1.0
            s_exec = price * (1.0 + sign * sl_rate)
            return abs(units) * s_exec * self.tc_rate + abs(units) * price * sl_rate

        V[0] = option.get_price()
        delta[0], gamma[0], vega[0], theta[0], rho[0] = option.get_greeks()
        H[0] = self._round_to_lots(pos * delta[0] * qty)
        TC[0] = _cost(H[0], float(S[0]))
        i_last = 0
        S_last = float(S[0])

        for i in range(1, n + 1):
            option.step_forward(float(S[i]))
            if option._time_remaining > 0:
                V[i] = option.get_price()
                delta[i], gamma[i], vega[i], theta[i], rho[i] = option.get_greeks()
            else:
                V[i] = option.get_price()
                delta[i] = gamma[i] = vega[i] = theta[i] = rho[i] = 0.0
            H[i] = H[i - 1]
            if i == n:
                trade = -H[i]
                TC[i] = _cost(trade, float(S[i]))
                H[i] = 0.0
                triggered[i] = True
            else:
                ctx = {"i": i, "S": float(S[i]), "S_last": S_last, "i_last": i_last, "dt_bar": dt_bar,
                       "sigma_impl": float(option.sigma),
                       "log_ret_hist": np.log(S[1:i + 1] / S[0:i]) if i >= 1 else np.array([])}
                if self.strategy.should_hedge(ctx):
                    target = self._round_to_lots(pos * delta[i] * qty)
                    trade = target - H[i]
                    TC[i] = _cost(trade, float(S[i]))
                    H[i] = target
                    triggered[i] = True
                    i_last = i
                    S_last = float(S[i])

        hedge_daily = np.zeros(n + 1)
        option_daily = np.zeros(n + 1)
        for i in range(1, n + 1):
            hedge_daily[i] = H[i - 1] * (S[i] - S[i - 1])
            option_daily[i] = -pos * (V[i] - V[i - 1]) * qty
        net_daily = hedge_daily + option_daily - TC
        cum_pnl = np.cumsum(net_daily)
        hedging_error = pos * V[0] * qty + float(np.sum(hedge_daily)) - float(np.sum(TC)) - pos * V[-1] * qty
        log_ret = np.log(S[1:] / S[:-1])
        realized_vol = float(np.std(log_ret, ddof=1) * math.sqrt(ANNUAL_DAYS)) if n > 1 else 0.0
        running_max = np.maximum.accumulate(cum_pnl)
        self._results = {
            "n_days": n, "strategy_name": getattr(self.strategy, "name", "unknown"),
            "prices": S, "opt_value": V, "delta": delta, "gamma": gamma, "vega": vega, "theta": theta, "rho": rho,
            "shares": H, "hedge_daily": hedge_daily, "option_daily": option_daily, "tc_paid": TC,
            "net_daily": net_daily, "cumulative_pnl": cum_pnl, "hedging_error": float(hedging_error),
            "total_tc": float(np.sum(TC)), "implied_vol": float(option.sigma), "realized_vol": realized_vol,
            "total_pnl": float(cum_pnl[-1]) if n > 0 else 0.0,
            "max_drawdown": float(np.min(cum_pnl - running_max)),
            "hedge_count": int(np.sum(triggered[1:])),
            "option_pnl": float(np.sum(option_daily)), "hedge_pnl": float(np.sum(hedge_daily) - np.sum(TC)),
        }
        return self._results
