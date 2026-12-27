from __future__ import annotations

import multiprocessing as mp
import sys
import time
from concurrent.futures import Future, ProcessPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable
import queue
import threading


def call_with_timeout(fn: Callable[[], Any], timeout_s: float = 15.0) -> Any:
    q: queue.Queue = queue.Queue(maxsize=1)

    def runner() -> None:
        try:
            q.put((True, fn()))
        except BaseException as exc:  # noqa: BLE001
            q.put((False, exc))

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    try:
        ok, val = q.get(timeout=timeout_s)
    except queue.Empty as exc:
        raise TimeoutError(f"Call exceeded {timeout_s:.1f}s timeout") from exc
    if ok:
        return val
    raise val


def _init_worker(src_dir: str) -> None:
    if src_dir and src_dir not in sys.path:
        sys.path.insert(0, src_dir)


def partition_items(items: list[Any], chunk_size: int) -> list[list[Any]]:
    step = max(1, int(chunk_size))
    return [items[i:i + step] for i in range(0, len(items), step)]


class DriverWorkerPool:
    """PySpark-like flat driver-worker pool over non-daemon process workers.

    Top-level functions and JSON/pickle-safe payloads only. Workers spawn cleanly on
    Windows and never share a live TqApi handle; TqSdk IO workers open and close their
    own session inside the worker process. Orchestration may run on driver threads
    submitting tasks to one shared pool, avoiding nested process pools.
    """

    def __init__(self, max_workers: int | None = None, name: str = "cnvol") -> None:
        cpu = mp.cpu_count() or 2
        self.max_workers = max(1, min(int(max_workers or min(cpu, 6)), 16))
        self.name = name
        self._ctx = mp.get_context("spawn")
        self._executor: ProcessPoolExecutor | None = None
        self._src_dir = str(Path(__file__).resolve().parents[1])
        self.metrics = {"tasks_submitted": 0, "tasks_completed": 0, "tasks_failed": 0, "pool_wall_ms": 0.0}

    @property
    def executor(self) -> ProcessPoolExecutor:
        if self._executor is None:
            self._executor = ProcessPoolExecutor(
                max_workers=self.max_workers, mp_context=self._ctx,
                initializer=_init_worker, initargs=(self._src_dir,),
            )
        return self._executor

    def submit(self, fn: Callable[[Any], Any], payload: Any) -> Future:
        self.metrics["tasks_submitted"] += 1
        return self.executor.submit(fn, payload)

    def map(self, fn: Callable[[Any], Any], payloads: Iterable[Any], timeout_s: float | None = None,
            return_exceptions: bool = True) -> list[Any]:
        t0 = time.perf_counter()
        items = list(payloads)
        if not items:
            return []
        futs = [self.submit(fn, p) for p in items]
        out: list[Any] = []
        deadline = (t0 + float(timeout_s)) if timeout_s is not None else None
        for f in futs:
            try:
                rem = max(0.0, deadline - time.perf_counter()) if deadline is not None else None
                val = f.result(timeout=rem)
                self.metrics["tasks_completed"] += 1
                out.append(val)
            except Exception as exc:
                self.metrics["tasks_failed"] += 1
                if not return_exceptions:
                    raise
                out.append(exc)
        self.metrics["pool_wall_ms"] += (time.perf_counter() - t0) * 1000.0
        return out

    def map_partitions(self, fn: Callable[[Any], Any], items: list[Any], chunk_size: int = 1,
                       reduce_chunk: Callable[[list[Any]], Any] | None = None,
                       timeout_s: float | None = None) -> list[Any]:
        chunks = partition_items(items, chunk_size)
        payloads = [{"items": c, "partition_index": i} for i, c in enumerate(chunks)]
        res = self.map(fn, payloads, timeout_s=timeout_s)
        if reduce_chunk is not None:
            return [r for r in res if not isinstance(r, Exception) for r in reduce_chunk(r)]
        return res

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None

    def __enter__(self) -> "DriverWorkerPool":
        _ = self.executor
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
