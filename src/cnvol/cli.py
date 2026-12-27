from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from .pipeline import VolTerminalService, build_view_state
from .util import ROOT, TZ_SHANGHAI, atomic_write_json, iso_now, parse_ts, to_iso


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cnvol", description="China commodity volatility desk engine")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("baseline", help="Run minimum single-product SC baseline")
    b.add_argument("--as-of", default=None, help="ISO timestamp with timezone; default latest completed EOD")
    b.add_argument("--mode", default="eod", choices=["eod", "auto", "live"])

    rb = sub.add_parser("review-baseline")
    rb.add_argument("--reviewer", required=True)
    rb.add_argument("--approve", action="store_true")
    rb.add_argument("--notes", default="")
    rb.add_argument("--reviewer-type", choices=["automated", "human"], default=None)
    rh = sub.add_parser("review-human")
    rh.add_argument("--reviewer", required=True)
    rh.add_argument("--approve", action="store_true")
    rh.add_argument("--notes", default="")

    ro = sub.add_parser("run-once")
    ro.add_argument("--products", nargs="*", default=None)
    ro.add_argument("--mode", default="auto", choices=["eod", "auto", "live"])
    ro.add_argument("--as-of", default=None)
    ro.add_argument("--allow-unapproved-baseline", action="store_true")

    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--no-scheduler", action="store_true")

    tk = sub.add_parser("ticker")
    tk.add_argument("action", choices=["add", "remove", "validate", "select"])
    tk.add_argument("value")

    sub.add_parser("guide-sync")
    sub.add_parser("guide-check")
    ex = sub.add_parser("ex-post", help="Run cross-checks, private benchmark, stress cases and scorecard")
    ex.add_argument("--skip-network-seed", action="store_true")
    sub.add_parser("stress")
    sub.add_parser("cross-checks")
    rp = sub.add_parser("replay")
    rp.add_argument("--as-of", required=True)
    rp.add_argument("--out", default=None)

    args = p.parse_args(argv)
    svc = VolTerminalService()

    if args.cmd == "baseline":
        as_of = parse_ts(args.as_of) if args.as_of else None
        if as_of is None:
            td = svc.router.latest_completed_trade_date(datetime.now(TZ_SHANGHAI), svc.calendar)
            as_of = datetime.fromisoformat(f"{td.isoformat()}T23:15:00+08:00")
        res = svc.run_baseline(as_of, args.mode)
        print(json.dumps({"ok": res["ok"], "summary": res["baseline_summary"], "error": res.get("error")}, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 2
    if args.cmd == "review-baseline":
        try:
            print(json.dumps(svc.review_baseline(args.reviewer, args.approve, args.notes, reviewer_type=args.reviewer_type), ensure_ascii=False, indent=2))
            return 0
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False), file=sys.stderr)
            return 2
    if args.cmd == "review-human":
        try:
            rec = svc.record_human_review(args.reviewer, args.approve, args.notes)
            print(json.dumps({"record": rec, "release_gate": svc.release_approved_aggregate()}, ensure_ascii=False, indent=2))
            return 0
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False), file=sys.stderr)
            return 2
    if args.cmd == "run-once":
        as_of = parse_ts(args.as_of) if args.as_of else None
        res = svc.run_watchlist(args.products, args.mode, as_of, enforce_baseline_gate=not args.allow_unapproved_baseline)
        print(json.dumps(res["full_cycle"], ensure_ascii=False, indent=2))
        return 0 if not res["full_cycle"]["failed_products"] else 2
    if args.cmd == "serve":
        import asyncio
        from .server import run_server
        # P3: no dumped seed data files. Live market data flows from TqSdk after WebSocket connect.
        asyncio.run(run_server(args.host, args.port, run_scheduler=not args.no_scheduler, service=svc))
        return 0
    if args.cmd == "ticker":
        res = svc.ticker_request(args.value, args.action)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("approved") else 2
    if args.cmd in ("guide-sync", "guide-check"):
        from .guide import sync_guide, verify_guide
        if args.cmd == "guide-sync":
            sync_guide()
        out = verify_guide()
        print(json.dumps(out, indent=2))
        return 0 if out["ok"] else 2
    if args.cmd in ("ex-post", "stress", "cross-checks"):
        from .expost import run_cross_checks, run_stress_suite, run_private_benchmark, run_pareto_benchmark
        if args.cmd == "stress":
            out = run_stress_suite(svc)
        elif args.cmd == "cross-checks":
            out = run_cross_checks(svc)
        else:
            out = {"cross_checks": run_cross_checks(svc), "private_benchmark": run_private_benchmark(svc, skip_network_seed=args.skip_network_seed),
                   "stress": run_stress_suite(svc), "pareto": run_pareto_benchmark()}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "replay":
        from .expost import replay_from_snapshots
        st = replay_from_snapshots(svc, parse_ts(args.as_of))
        out_path = Path(args.out) if args.out else (svc.state_dir / f"replay_{args.as_of[:10]}.json")
        atomic_write_json(out_path, st)
        print(json.dumps({"ok": True, "products": list(st.get("products", {})), "out": str(out_path)}, indent=2))
        return 0
    return 1


def run_pareto_benchmark():
    from .expost import run_pareto_benchmark as f
    return f()


if __name__ == "__main__":
    raise SystemExit(main())
