from __future__ import annotations

import datetime as dt
import math
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

from .parallel_pool import DriverWorkerPool
from .smile import BlendedSurface
from .util import ROOT, append_jsonl, atomic_write_json, clean_json, load_json

_STORE_LOCK = threading.RLock()


def _add_months(d: dt.date, months: int) -> dt.date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    import calendar
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def commodity_carry_q(spot: float, forward: float, T: float, r: float) -> float:
    if spot <= 0 or forward <= 0 or T <= 1e-8:
        return 0.0
    return float(r - math.log(forward / spot) / T)


def _dupire_rows_for_block(surface: BlendedSurface, expirations: np.ndarray, strikes: np.ndarray,
                           r: float, row_indices: list[int]) -> tuple[np.ndarray, int, int]:
    lv_rows = np.zeros((len(row_indices), len(strikes)))
    neg_denom = 0
    neg_numer = 0
    dk = np.log(strikes[1] / strikes[0]) if len(strikes) > 1 else 0.01
    w_cache: dict[int, np.ndarray] = {}

    def w_row(j: int) -> np.ndarray:
        j = int(np.clip(j, 0, len(expirations) - 1))
        if j not in w_cache:
            w_cache[j] = surface.iv(float(expirations[j]), strikes) ** 2 * float(expirations[j])
        return w_cache[j]

    for out_i, i in enumerate(row_indices):
        i = int(i)
        T = float(expirations[i])
        wi_raw = w_row(i)
        wi = np.maximum(wi_raw, 1e-8)
        wp = np.gradient(wi_raw, dk)
        wpp = np.gradient(wp, dk)
        jm, jp = max(0, i - 1), min(len(expirations) - 1, i + 1)
        span = max(float(expirations[jp] - expirations[jm]), 1e-5)
        wt = (w_row(jp) - w_row(jm)) / span if i != 0 and i != len(expirations) - 1 else (
            (w_row(1) - w_row(0)) / max(float(expirations[1] - expirations[0]), 1e-5) if i == 0
            else (w_row(-1) - w_row(-2)) / max(float(expirations[-1] - expirations[-2]), 1e-5))
        wt = np.maximum(wt, 1e-8)
        k = np.log(strikes / max(surface.forward_at(T), 1e-12))
        denom = 1.0 - (k / wi) * wp + 0.25 * (0.25 + 1.0 / wi) * wp * wp + 0.5 * wpp
        neg_denom += int(np.sum(denom <= 0.05))
        neg_numer += int(np.sum(wt <= 0.0))
        raw = np.where(denom > 0.05, wt / np.maximum(denom, 0.05), wt)
        lv_rows[out_i] = np.clip(raw, 0.02 ** 2, 2.5 ** 2)
    return np.sqrt(lv_rows), neg_denom, neg_numer


def dupire_local_vol_grid(surface: BlendedSurface, expirations: np.ndarray, strikes: np.ndarray,
                          r: float) -> tuple[np.ndarray, dict[str, Any]]:
    lv, nd, nn = _dupire_rows_for_block(surface, expirations, strikes, r, list(range(len(expirations))))
    diag = {"negative_or_small_denominator_points": nd, "nonpositive_variance_rate_points": nn,
            "clipped_to_vol_range": [0.02, 2.5], "formula": "Own finite-difference Dupire on blended total variance",
            "execution": "serial_block"}
    return lv, diag


def worker_dupire_block(payload: dict[str, Any]) -> dict[str, Any]:
    surface = BlendedSurface.from_dict(payload["surface_grid"])
    expirations = np.asarray(payload["expirations"], dtype=float)
    strikes = np.asarray(payload["strikes"], dtype=float)
    rows = list(payload["row_indices"])
    lv, nd, nn = _dupire_rows_for_block(surface, expirations, strikes, float(payload["r"]), rows)
    return {"row_indices": rows, "lv": lv.tolist(), "neg_denom": nd, "neg_numer": nn, "pid": __import__("os").getpid()}


def dupire_local_vol_grid_parallel(surface: BlendedSurface, expirations: np.ndarray, strikes: np.ndarray,
                                   r: float, pool: DriverWorkerPool | None = None, block_size: int = 6) -> tuple[np.ndarray, dict[str, Any]]:
    if pool is None or len(expirations) <= 3:
        return dupire_local_vol_grid(surface, expirations, strikes, r)
    n = len(expirations)
    blocks = [list(range(a, min(n, a + block_size))) for a in range(0, n, block_size)]
    payloads = [{"surface_grid": surface.to_dict(), "expirations": expirations.tolist(),
                 "strikes": strikes.tolist(), "r": r, "row_indices": b} for b in blocks]
    res = pool.map(worker_dupire_block, payloads, return_exceptions=False)
    mat = np.zeros((n, len(strikes)))
    nd, nn = 0, 0
    for r0 in res:
        for row_idx, vals in zip(r0["row_indices"], r0["lv"]):
            mat[row_idx] = vals
        nd += r0["neg_denom"]; nn += r0["neg_numer"]
    return mat, {"negative_or_small_denominator_points": nd, "nonpositive_variance_rate_points": nn,
                 "clipped_to_vol_range": [0.02, 2.5], "formula": "Own finite-difference Dupire on blended total variance",
                 "execution": "process_worker_blocks", "blocks": len(blocks), "worker_pids": sorted({x["pid"] for x in res})}


def autocall_probability(s0: float, s: float, knockout: float, dates: list[dt.date], lock_months: int,
                         tenor_months: int, r: float, q: float, vol: float, n_paths: int, seed: int,
                         as_of: dt.date) -> tuple[float, float]:
    p, se, _ = autocall_probability_parallel(s0, s, knockout, dates, lock_months, tenor_months, r, q, vol,
                                             n_paths, seed, as_of, pool=None, se_target=None, max_paths=n_paths)
    return p, se


def worker_mc_path_block(payload: dict[str, Any]) -> dict[str, Any]:
    times = np.asarray(payload["times"], dtype=float)
    steps_t = np.diff(np.concatenate([[0.0], times]))
    vol, r, q = float(payload["vol"]), float(payload["r"]), float(payload["q"])
    knockout = float(payload["knockout"])
    half = int(payload["half_paths"])
    seed = int(payload["seed"])
    rng = np.random.default_rng(seed)
    z = rng.standard_normal((half, len(times)))
    log_base = (r - q - 0.5 * vol * vol) * steps_t
    la = math.log(max(payload["s"], 1e-9))
    inc = np.sqrt(steps_t)[None, :] * vol
    log_incs = log_base[None, :] + inc * z
    log_a = la + np.cumsum(log_incs, axis=1)
    log_b = la + np.cumsum(log_base[None, :] - inc * z, axis=1)
    hit_a = np.any(np.exp(log_a) >= knockout, axis=1).astype(np.int64)
    hit_b = np.any(np.exp(log_b) >= knockout, axis=1).astype(np.int64)
    sum_a, sum_b, sum_ab = int(np.sum(hit_a)), int(np.sum(hit_b)), int(np.sum(hit_a * hit_b))
    return {"block_index": payload["block_index"], "n_paths": half * 2, "n_pairs": half,
            "sum_a": sum_a, "sum_b": sum_b, "sum_ab": sum_ab, "pid": __import__("os").getpid()}


def autocall_probability_parallel(s0: float, s: float, knockout: float, dates: list[dt.date], lock_months: int,
                                  tenor_months: int, r: float, q: float, vol: float, n_paths: int, seed: int,
                                  as_of: dt.date, pool: DriverWorkerPool | None = None,
                                  se_target: float | None = None, max_paths: int | None = None) -> tuple[float, float, dict[str, Any]]:
    obs_dates = dates or [_add_months(as_of, m) for m in range(max(1, lock_months), tenor_months + 1)]
    obs_dates = sorted(set(d for d in obs_dates if d > as_of))
    if not obs_dates:
        return 0.0, 0.0, {"paths_used": 0, "note": "no_observation_dates"}
    if vol <= 0:
        return 1.0, 0.0, {"paths_used": 0, "note": "zero_vol_deterministic"}
    times = np.array([(d - as_of).days / 365.0 for d in obs_dates], dtype=float)
    se_target = float(se_target if se_target is not None else 0.02) if se_target != 0 else 0.02
    max_paths = int(max_paths or max(n_paths, int(n_paths) * 4))
    cur_paths = int(n_paths)
    bump_rounds = 0
    used_blocks = 0

    while True:
        block_pairs = 1024  # 2048 antithetic paths per process task
        total_pairs = max(1, cur_paths // 2)
        n_blocks = max(1, math.ceil(total_pairs / block_pairs))
        payloads = []
        rem = total_pairs
        for bi in range(n_blocks):
            hp = min(block_pairs, rem)
            rem -= hp
            if hp <= 0:
                break
            payloads.append({"times": times.tolist(), "vol": vol, "r": r, "q": q, "s": s, "knockout": knockout,
                             "half_paths": hp, "seed": int(seed) + bi * 100003, "block_index": bi})
        if pool is not None and len(payloads) > 1:
            blocks = pool.map(worker_mc_path_block, payloads, return_exceptions=False)
        else:
            blocks = [worker_mc_path_block(p) for p in payloads]
        used_blocks = len(blocks)
        n_pairs = sum(b["n_pairs"] for b in blocks)
        n_p = sum(b["n_paths"] for b in blocks)
        sum_m = 0.5 * sum(b["sum_a"] + b["sum_b"] for b in blocks)
        sum_m2 = 0.25 * sum(b["sum_a"] + b["sum_b"] + 2 * b["sum_ab"] for b in blocks)
        p = float(2.0 * sum_m / n_p)
        if n_pairs > 1:
            var_m = max(0.0, (sum_m2 - (sum_m ** 2) / n_pairs) / (n_pairs - 1))
            se_pair = math.sqrt(var_m / n_pairs)
        else:
            se_pair = math.sqrt(max(p * (1 - p), 0.0) / n_p)
        se_naive = math.sqrt(max(p * (1 - p), 0.0) / n_p)
        se_used = max(se_pair, se_naive * 0.5) if se_pair > 0 else se_naive
        # Report conservative pair-mean SE; variance reduction metric compares naive independent SE to pair SE.
        se_final = se_pair if se_pair > 0 else se_naive
        if se_final <= se_target or cur_paths >= max_paths or se_target <= 0 or bump_rounds >= 4:
            break
        cur_paths = min(int(max_paths), cur_paths * 2)
        bump_rounds += 1

    diag = {
        "paths_used": n_p, "path_blocks": used_blocks,
        "worker_pids": sorted({b["pid"] for b in blocks}) if pool is not None else [],
        "execution": "process_worker_path_blocks" if pool is not None else "local_blocks",
        "se_target": se_target, "se_converged": bool(se_final <= se_target),
        "se_auto_bump_rounds": bump_rounds, "max_paths_cap": max_paths,
        "antithetic_checked": True, "se_pair_antithetic": se_pair, "se_independent_reference": se_naive,
        "variance_reduction_ratio_vs_independent": float((se_naive ** 2) / max(se_pair ** 2, 1e-18)),
    }
    return p, float(se_final), diag


def worker_price_structure(payload: dict[str, Any]) -> dict[str, Any]:
    eng = StructuresEngine(payload["structures_cfg"], payload["budgets"], payload["products_cfg"])
    eng.entry_path = Path(payload["entry_path"]) if payload.get("entry_path") else eng.entry_path
    eng.switch_log_path = Path(payload["switch_log_path"]) if payload.get("switch_log_path") else eng.switch_log_path
    # Worker never writes entry or switch files.
    eng._writes_disabled = True
    item = payload["item"]
    as_of_iso = payload["as_of_iso"]
    entry_rec = dict(payload["entry_rec"]) if payload.get("entry_rec") else None
    surface_state = payload["surface_state"]
    spread_state = payload["spread_state"]
    try:
        row, new_entry = eng._price_one(item, surface_state, spread_state, as_of_iso, entry_rec, pool=None)
        return {"ok": True, "name": item["name"], "row": row, "entry_rec": new_entry, "worker_pid": __import__("os").getpid()}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "name": item.get("name"), "row": {
            "name": item.get("name"), "product": payload["product"], "underlying": payload["product"], "type": item.get("type"),
            "error": f"{type(exc).__name__}: {str(exc)[:220]}", "mode": item.get("mode", "free"),
            "engine_badge": "BSM approximation", "compute_ms": 0.0}, "entry_rec": None, "worker_pid": __import__("os").getpid()}


class StructuresEngine:
    """pricelib structures with parallel Dupire grids, MC path blocks and worker repricing."""

    version = "1.1.0"

    def __init__(self, structures_cfg: dict[str, Any], budgets: dict[str, Any], products_cfg: dict[str, dict[str, Any]]) -> None:
        self.cfg = structures_cfg
        self.budgets = budgets
        self.products = products_cfg
        self.entry_path = ROOT / self.cfg.get("entry_store", "state/structure_entries.json")
        self.switch_log_path = ROOT / self.cfg.get("switch_log", "state/model_switch_log.jsonl")
        if self.cfg.get("entry_store") and Path(str(self.cfg["entry_store"])).is_absolute():
            self.entry_path = Path(self.cfg["entry_store"])
        if self.cfg.get("switch_log") and Path(str(self.cfg["switch_log"])).is_absolute():
            self.switch_log_path = Path(self.cfg["switch_log"])
        self._writes_disabled = False

    def _build_lite(self, item: dict[str, Any], maturity: float, s: float, r: float, q: float, vol: float, as_of_date: dt.date):
        import pricelib as pl
        typ = str(item["type"]).lower()
        s0 = float(item.get("s0") or s)
        lock = int(item.get("lock_months", item.get("lock_term", 3)))
        ko = float(item.get("knockout", s0 * 1.03))
        ki = float(item.get("knockin", s0 * 0.8))
        coupon = float(item.get("coupon", 0.12))
        cb = item.get("coupon_barrier")
        if typ == "snowball":
            cls = {"standard": pl.StandardSnowball, "stepdown": pl.StepDownSnowball,
                   "floored": pl.FlooredSnowball, "early_profit": pl.EarlyProfitSnowball}.get(str(item.get("subtype", "standard")).lower(), pl.StandardSnowball)
            kw = dict(maturity=maturity, lock_term=lock, s0=s0, barrier_out=ko, barrier_in=ki, coupon_out=coupon,
                      s=s, r=r, q=q, vol=vol, start_date=as_of_date)
            if cb is not None and "coupon_div" in cls.__init__.__code__.co_varnames:
                kw["coupon_div"] = float(cb)
            return cls(**kw)
        if typ == "phoenix":
            return pl.Phoenix(maturity=maturity, lock_term=lock, s0=s0, barrier_out=ko, barrier_in=ki,
                              barrier_yield=float(item.get("barrier_yield", ki)), coupon=float(item.get("coupon", 0.008)),
                              s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "shark_fin":
            if item.get("shark_kind") == "single":
                return pl.BarrierOption(strike=float(item.get("strike", s0)), barrier=ko, rebate=float(item.get("rebate", 0.02)),
                                        callput=pl.CallPut.Call if item.get("direction", "up") == "up" else pl.CallPut.Put,
                                        inout=pl.InOut.Out, updown=pl.UpDown.Up if item.get("direction", "up") == "up" else pl.UpDown.Down,
                                        maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
            return pl.DoubleShark(maturity=maturity, strike=(float(item.get("strike_low", s0 * 0.95)), float(item.get("strike_high", s0 * 1.05))),
                                  bound=(ki, ko), rebate=(float(item.get("rebate_low", 0.03)), float(item.get("rebate_high", 0.03))),
                                  parti=(float(item.get("parti_low", 0.5)), float(item.get("parti_high", 0.5))),
                                  s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "vanilla":
            return pl.VanillaOption(strike=float(item.get("strike", s0)), callput=pl.CallPut.Call if item.get("option_type", "C") == "C" else pl.CallPut.Put,
                                    exercise_type=pl.ExerciseType.European, maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "asian":
            return pl.AsianOption(callput=pl.CallPut.Call if item.get("option_type", "C") == "C" else pl.CallPut.Put,
                                  ave_method=pl.AverageMethod.Arithmetic if hasattr(pl.AverageMethod, "Arithmetic") else list(pl.AverageMethod)[1],
                                  strike=float(item.get("strike", s0)), maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "digital":
            return pl.DigitalOption(strike=float(item.get("strike", s0)), rebate=float(item.get("rebate", 1.0)),
                                    callput=pl.CallPut.Call if item.get("option_type", "C") == "C" else pl.CallPut.Put,
                                    exercise_type=pl.ExerciseType.European, payment_type=pl.PaymentType.Expire,
                                    maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "accrual":
            return pl.Accumulator(s0=s0, barrier_out=float(item.get("knockout", s0 * 1.05)), strike=float(item.get("strike", s0 * 0.95)),
                                  leverage_ratio=float(item.get("leverage_ratio", 2.0)), maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "range_accrual":
            return pl.RangeAccural(s0=s0, upper_strike=ko, lower_strike=ki, payment=float(item.get("payment", 0.08)),
                                   maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        raise ValueError(f"Unsupported structure type {typ}")

    def _build_local_vol_option(self, item: dict[str, Any], maturity: float, s: float, r: float, q: float,
                                surface: BlendedSurface, as_of_date: dt.date, pool: DriverWorkerPool | None = None):
        import pricelib as pl
        pl.set_evaluation_date(as_of_date)
        expirations = np.array(sorted(set([max(x["T"], 1e-4) for x in surface_state_to_slices(surface)] + [maturity])), dtype=float)
        strikes = np.linspace(s * 0.5, s * 1.5, 51)
        volval, lv_diag = dupire_local_vol_grid_parallel(surface, expirations, strikes, r, pool=pool)
        lv = pl.LocalVolSurface(expirations=expirations, strikes=strikes, volval=volval)
        process = pl.GeneralizedBSMProcess(spot=pl.SimpleQuote(value=s, name="spot"), interest=pl.ConstantRate(value=r, name="r"),
                                           div=pl.ConstantRate(value=q, name="commodity_carry_q"), vol=lv)
        typ = str(item["type"]).lower()
        n_path = int(self.budgets.get("structure_mc_paths", 8192))
        use_mc = str(item.get("engine", "mc")).lower() == "mc"
        seed = int(self.budgets.get("structure_seed", 7))
        if typ == "snowball":
            opt = pl.StandardSnowball(maturity=maturity, lock_term=int(item.get("lock_months", 3)), s0=float(item.get("s0", s)),
                                      barrier_out=float(item["knockout"]), barrier_in=float(item["knockin"]),
                                      coupon_out=float(item["coupon"]), start_date=as_of_date)
            engine = pl.MCAutoCallableEngine(process, n_path=n_path, antithetic_variate=True, seed=seed) if use_mc else pl.FdmSnowBallEngine(process)
        elif typ == "phoenix":
            opt = pl.Phoenix(maturity=maturity, lock_term=int(item.get("lock_months", 1)), s0=float(item.get("s0", s)),
                             barrier_out=float(item["knockout"]), barrier_in=float(item["knockin"]),
                             barrier_yield=float(item.get("barrier_yield", item["knockin"])), coupon=float(item.get("coupon", 0.008)),
                             start_date=as_of_date)
            engine = pl.MCPhoenixEngine(process, n_path=n_path, antithetic_variate=True, seed=seed) if use_mc else pl.FdmPhoenixEngine(process)
        elif typ == "vanilla":
            opt = pl.VanillaOption(strike=float(item.get("strike", s)), callput=pl.CallPut.Call if item.get("option_type", "C") == "C" else pl.CallPut.Put,
                                   exercise_type=pl.ExerciseType.European, maturity=maturity, start_date=as_of_date)
            engine = pl.MCVanillaEngine(process, n_path=n_path, antithetic_variate=True, seed=seed) if use_mc else pl.FdmVanillaEngine(process)
        else:
            raise ValueError(f"Local-vol pricelib wiring supports snowball, phoenix and vanilla in this build; got {typ}")
        opt.set_pricing_engine(engine)
        return opt, lv_diag

    def _price_one(self, item: dict[str, Any], surface_state: dict[str, Any], spread_state: dict[str, Any],
                   as_of_iso: str, entry: dict[str, Any] | None, pool: DriverWorkerPool | None = None):
        t0 = time.perf_counter()
        import pricelib as pl
        as_of_date = dt.datetime.fromisoformat(as_of_iso).date()
        pl.set_evaluation_date(as_of_date)
        surface = BlendedSurface.from_dict(surface_state["surface_grid"])
        as_of_date = dt.datetime.fromisoformat(as_of_iso).date()
        name = item["name"]
        mode = str(item.get("mode", self.cfg.get("mode", "free"))).lower()
        spot_mkt = float(item.get("spot") or surface.forward_at(30.0 / 243.0))
        tenor_months = int(item.get("tenor_months", 12))
        maturity = max(0.05, float(item.get("maturity", tenor_months / 12.0)))
        lock_m = int(item.get("lock_months", 3))
        r = float(surface_state.get("r", 0.02))
        t_max = max(s["T"] for s in surface_state["slices"])
        F0 = surface.forward_at(min(maturity, t_max))
        q = commodity_carry_q(spot_mkt, F0, min(maturity, t_max), r)
        vol_atm = float(np.mean([s["atm_iv"] for s in surface_state["slices"][:2]]))
        lv_diag = None
        if mode == "local_vol":
            opt, lv_diag = self._build_local_vol_option(item, maturity, spot_mkt, r, q, surface, as_of_date, pool=pool)
            native_greeks = opt.pv_and_greeks()
        else:
            mode = "free"
            opt = self._build_lite(item, maturity, spot_mkt, r, q, vol_atm, as_of_date)
            native_greeks = opt.pv_and_greeks()
        pv_unit = float(native_greeks["pv"])
        s0 = float(item.get("s0") or spot_mkt)
        notional = float(item.get("notional", s0))
        scale = notional / s0
        pv_notional = pv_unit * scale
        pv_direct = float(opt.price())
        recon_diff = abs(pv_direct - pv_unit)
        ko = float(item.get("knockout", spot_mkt * 1.03))
        ki = float(item.get("knockin", spot_mkt * 0.8))
        dates = [dt.date.fromisoformat(str(d)[:10]) for d in item.get("dates", [])]
        future_autocall = sorted(d for d in dates if d >= as_of_date) if dates else [_add_months(as_of_date, m) for m in range(lock_m, tenor_months + 1)]
        next_ac = future_autocall[0] if future_autocall else None
        mc_diag = None
        if item["type"] in ("snowball", "phoenix"):
            p_ac, se_ac, mc_diag = autocall_probability_parallel(
                s0, spot_mkt, ko, future_autocall, lock_m, tenor_months, r, q, vol_atm,
                int(self.budgets.get("structure_mc_paths", 8192)), int(self.budgets.get("structure_seed", 7)), as_of_date,
                pool=pool, se_target=float(self.budgets.get("autocall_se_target", 0.015)),
                max_paths=int(self.budgets.get("autocall_max_paths", 65536)))
        else:
            p_ac, se_ac = None, None
        new_entry = None
        if entry is None:
            new_entry = {"entry_date": as_of_iso, "entry_pv_notional": pv_notional, "entry_spot": spot_mkt,
                         "mode": mode, "pricelib_version": getattr(pl, "__version__", "1.1.1")}
            entry = new_entry
        best_pair = min((p for p in spread_state.get("pairs", []) if p.get("z_ref") is not None), key=lambda p: abs(p.get("z_ref") or 0), default=None)
        cal_exposure = {"proxy_type": "spread_z_sensitivity_proxy", "pair": best_pair["pair"] if best_pair else None,
                        "pair_z_ref": best_pair.get("z_ref") if best_pair else None,
                        "proxy_value": (float(best_pair.get("z_ref") or 0.0) * 0.01 * notional * 0.1) if best_pair else None}
        scaled = {"delta": float(native_greeks.get("delta", 0.0)) * scale,
                  "gamma": float(native_greeks.get("gamma", 0.0)) * scale * spot_mkt / max(s0, 1e-9),
                  "vega": float(native_greeks.get("vega", 0.0)) * scale * 0.01,
                  "theta": float(native_greeks.get("theta", 0.0)) * scale,
                  "rho": float(native_greeks.get("rho", 0.0)) * scale * 0.01}
        prod_name = str(surface_state.get("product") or item.get("underlying", ""))
        row = {"name": name, "product": prod_name, "underlying": item.get("underlying", prod_name), "type": item["type"],
               "pv": pv_notional, "pv_per_unit": pv_unit, "entry_pv": float(entry["entry_pv_notional"]), "entry_date": entry.get("entry_date"),
               "live_vs_entry_pnl": pv_notional - float(entry["entry_pv_notional"]), **scaled,
               "pricelib_native_greeks": clean_json(native_greeks), "reconciliation_abs_diff": recon_diff,
               "barrier_proximity_knockin_pct": abs(spot_mkt - ki) / max(spot_mkt, 1e-9),
               "barrier_proximity_knockout_pct": abs(spot_mkt - ko) / max(spot_mkt, 1e-9),
               "next_autocall": next_ac.isoformat() if next_ac else None,
               "autocall_countdown_days": (next_ac - as_of_date).days if next_ac else None,
               "autocall_probability": p_ac, "autocall_probability_se": se_ac, "autocall_mc_diagnostics": mc_diag,
               "calendar_spread_exposure": cal_exposure, "mode": mode, "engine": item.get("engine", "default"),
               "engine_badge": ("BSM approximation" if mode == "free" else "LocalVolSurface"),
               "pricelib_version": getattr(pl, "__version__", "unknown"), "local_vol_diagnostics": lv_diag,
               "spot_used": spot_mkt, "carry_q": q, "atm_vol_used": vol_atm, "compute_ms": (time.perf_counter() - t0) * 1000.0}
        return clean_json(row), new_entry

    def run(self, product: str, surface_state: dict[str, Any], spread_state: dict[str, Any],
            as_of_iso: str, prior_structures: list[dict[str, Any]] | None = None,
            pool: DriverWorkerPool | None = None) -> list[dict[str, Any]]:
        items = [x for x in self.cfg.get("structures", []) if x.get("enabled", True) and str(x.get("underlying", "")).upper() == product.upper()]
        if not items:
            return []
        entries = load_json(self.entry_path, {})
        entries_changed = False
        prior_by_name = {x["name"]: x for x in (prior_structures or [])}
        out: list[dict[str, Any]] = []
        new_entries: dict[str, dict[str, Any]] = {}

        if pool is not None:
            payloads = [{"product": product, "item": item, "surface_state": surface_state, "spread_state": spread_state,
                         "as_of_iso": as_of_iso, "entry_rec": entries.get(item["name"]),
                         "structures_cfg": self.cfg, "budgets": self.budgets, "products_cfg": self.products,
                         "entry_path": str(self.entry_path), "switch_log_path": str(self.switch_log_path)} for item in items]
            results = pool.map(worker_price_structure, payloads, return_exceptions=False)
            ordered = {r["name"]: r for r in results}
        else:
            ordered = {}
            for item in items:
                t0 = time.perf_counter()
                try:
                    row, ne = self._price_one(item, surface_state, spread_state, as_of_iso, entries.get(item["name"]), pool=None)
                    ordered[item["name"]] = {"ok": True, "name": item["name"], "row": row, "entry_rec": ne}
                except Exception as exc:  # noqa: BLE001
                    ordered[item["name"]] = {"ok": False, "name": item["name"], "row": {
                        "name": item["name"], "product": product, "underlying": product, "type": item.get("type"),
                        "error": f"{type(exc).__name__}: {str(exc)[:220]}", "mode": item.get("mode", "free"),
                        "engine_badge": ("BSM approximation" if item.get("mode", "free") == "free" else "LocalVolSurface"),
                        "compute_ms": (time.perf_counter() - t0) * 1000.0}, "entry_rec": None}

        for item in items:
            res = ordered[item["name"]]
            row = dict(res["row"])
            if res.get("worker_pid") is not None:
                row["worker_pid"] = res["worker_pid"]
            if res.get("entry_rec"):
                new_entries[item["name"]] = res["entry_rec"]
                entries[item["name"]] = res["entry_rec"]
                entries_changed = True
            prior_st = prior_by_name.get(item["name"])
            mode_now = str(item.get("mode", self.cfg.get("mode", "free"))).lower()
            if prior_st and (prior_st.get("mode") != mode_now or prior_st.get("engine") != item.get("engine")) and not self._writes_disabled:
                append_jsonl(self.switch_log_path, {"at": as_of_iso, "structure": item["name"], "from_mode": prior_st.get("mode"),
                                                   "to_mode": mode_now, "from_engine": prior_st.get("engine"), "to_engine": item.get("engine"),
                                                   "before_pv": prior_st.get("pv"), "after_pv": row.get("pv"),
                                                   "human_review_required": True})
            out.append(row)
        if entries_changed and not self._writes_disabled:
            with _STORE_LOCK:
                atomic_write_json(self.entry_path, entries)
        return clean_json(out)


def surface_state_to_slices(surface: BlendedSurface) -> list[dict[str, Any]]:
    return [{"T": t, "F": f} for t, f in zip(surface.to_dict()["slice_T"], surface.to_dict()["slice_F"])]
