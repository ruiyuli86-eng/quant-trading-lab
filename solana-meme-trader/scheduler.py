"""Priority task scheduler: position exits outrank scan / strategy / AI work.

Network timeouts on DexScreener / RugCheck / quotes must not stall the
exit/monitor loop. Those loops run on their own thread and drain a high
priority queue first.
"""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

PRIORITY_EXIT = 0
PRIORITY_MONITOR = 1
PRIORITY_SCAN = 10
PRIORITY_STRATEGY = 20
PRIORITY_AI = 30

_counter = 0
_counter_lock = threading.Lock()


def _seq() -> int:
    global _counter
    with _counter_lock:
        _counter += 1
        return _counter


@dataclass(order=True)
class Task:
    priority: int
    seq: int = field(compare=True)
    name: str = field(compare=False, default="")
    fn: Callable[[], Any] = field(compare=False, default=lambda: None)
    timeout_s: float | None = field(compare=False, default=None)


class PriorityScheduler:
    """In-process priority queue. Lower number = higher priority."""

    def __init__(self):
        self._q: queue.PriorityQueue[Task] = queue.PriorityQueue()
        self._stop = threading.Event()
        self.results: list[dict] = []
        self._results_lock = threading.Lock()

    def submit(self, priority: int, fn: Callable[[], Any], name: str = "", timeout_s: float | None = None) -> Task:
        task = Task(priority=priority, seq=_seq(), name=name or getattr(fn, "__name__", "task"), fn=fn, timeout_s=timeout_s)
        self._q.put(task)
        return task

    def submit_exit(self, fn: Callable[[], Any], name: str = "exit") -> Task:
        return self.submit(PRIORITY_EXIT, fn, name=name)

    def submit_monitor(self, fn: Callable[[], Any], name: str = "monitor") -> Task:
        return self.submit(PRIORITY_MONITOR, fn, name=name)

    def submit_scan(self, fn: Callable[[], Any], name: str = "scan", timeout_s: float = 20) -> Task:
        return self.submit(PRIORITY_SCAN, fn, name=name, timeout_s=timeout_s)

    def submit_strategy(self, fn: Callable[[], Any], name: str = "strategy", timeout_s: float = 20) -> Task:
        return self.submit(PRIORITY_STRATEGY, fn, name=name, timeout_s=timeout_s)

    def pending(self) -> int:
        return self._q.qsize()

    def run_one(self, block_s: float = 0.1) -> dict | None:
        try:
            task = self._q.get(timeout=block_s)
        except queue.Empty:
            return None
        started = time.monotonic()
        error = None
        value = None
        try:
            if task.timeout_s:
                value, error = _call_with_timeout(task.fn, task.timeout_s)
            else:
                value = task.fn()
        except Exception as e:
            error = e
        rec = {
            "name": task.name,
            "priority": task.priority,
            "elapsed_s": time.monotonic() - started,
            "error": None if error is None else f"{type(error).__name__}: {error}",
            "value": value,
        }
        with self._results_lock:
            self.results.append(rec)
        self._q.task_done()
        return rec

    def run_until_idle(self, max_tasks: int = 100) -> list[dict]:
        out = []
        for _ in range(max_tasks):
            rec = self.run_one(block_s=0.0)
            if rec is None:
                break
            out.append(rec)
        return out

    def run_loop(self, idle_s: float = 0.05) -> None:
        while not self._stop.is_set():
            self.run_one(block_s=idle_s)

    def stop(self) -> None:
        self._stop.set()


def _call_with_timeout(fn: Callable[[], Any], timeout_s: float) -> tuple[Any, Exception | None]:
    """Run fn in a worker thread; if it overruns, return a TimeoutError and let it finish in the background.

    The monitor/exit loop is never blocked beyond timeout_s by a scan or strategy call.
    """
    box: dict[str, Any] = {}

    def runner():
        try:
            box["value"] = fn()
        except Exception as e:
            box["error"] = e

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        return None, TimeoutError(f"task exceeded {timeout_s}s")
    return box.get("value"), box.get("error")


class MonitorLoop:
    """Independent position-monitor loop. Runs even when scan work is blocked."""

    def __init__(self, check_fn: Callable[[], Any], interval_s: float = 30.0, name: str = "position_monitor"):
        self.check_fn = check_fn
        self.interval_s = interval_s
        self.name = name
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.cycles = 0
        self.last_error: str | None = None
        self.last_ok_at: float | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_fn()
                self.cycles += 1
                self.last_ok_at = time.time()
                self.last_error = None
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
            self._stop.wait(self.interval_s)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())
