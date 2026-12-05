"""Solana logsSubscribe with reconnect/backoff, plus polling fallback.

Public WS endpoints are often unstable or do not offer logsSubscribe. On
failure we mark the datasource unhealthy and rely on DexScreener/Gecko polling.
This module never signs or sends transactions.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from typing import Callable

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
RAYDIUM = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"

DEFAULT_WS = [
    "wss://api.mainnet-beta.solana.com",
    "wss://solana-rpc.publicnode.com",
]


class LogListener:
    def __init__(self, urls: list[str] | None = None, programs: list[str] | None = None, max_events: int = 500):
        self.urls = list(urls or DEFAULT_WS)
        self.programs = list(programs or (PUMP, PUMPSWAP, RAYDIUM))
        self.events: deque = deque(maxlen=max_events)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.connected = False
        self.last_error: str | None = None
        self.reconnects = 0
        self.mode = "idle"  # ws | fallback_poll
        self.last_event_at: float | None = None
        self.on_status: Callable | None = None

    def _status(self, ok: bool, err: str | None = None, latency_ms: float | None = None) -> None:
        self.last_error = err
        if self.on_status:
            try:
                self.on_status("solana_ws", ok, err, latency_ms)
            except Exception:
                pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="solana-ws", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        backoff = 2.0
        idx = 0
        while not self._stop.is_set():
            url = self.urls[idx % len(self.urls)]
            idx += 1
            try:
                self._listen(url)
                backoff = 2.0
            except Exception as e:
                self.connected = False
                self.mode = "fallback_poll"
                self.reconnects += 1
                self._status(False, f"{type(e).__name__}: {e}")
                self._stop.wait(backoff)
                backoff = min(60.0, backoff * 1.7)

    def _listen(self, url: str) -> None:
        try:
            import websockets
        except ImportError as e:
            self.mode = "fallback_poll"
            raise RuntimeError("websockets package not installed; using polling fallback") from e
        import asyncio

        async def runner():
            async with websockets.connect(url, open_timeout=10, close_timeout=5, ping_interval=20) as ws:
                self.connected = True
                self.mode = "ws"
                self._status(True, None)
                for i, prog in enumerate(self.programs, start=1):
                    sub = {"jsonrpc": "2.0", "id": i, "method": "logsSubscribe", "params": [{"mentions": [prog]}, {"commitment": "confirmed"}]}
                    await ws.send(json.dumps(sub))
                while not self._stop.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=15)
                    except asyncio.TimeoutError:
                        continue
                    self.last_event_at = time.time()
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    if msg.get("error"):
                        raise RuntimeError(str(msg["error"]))
                    result = (msg.get("params") or {}).get("result")
                    if result:
                        self.events.append({"ts": time.time(), "raw": result})

        asyncio.run(runner())

    def recent(self, n: int = 20) -> list[dict]:
        return list(self.events)[-n:]
