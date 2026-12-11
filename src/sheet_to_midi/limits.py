"""How often one client may upload: a sliding window of an hour, kept in memory.

In memory suits the one server process per DATA_DIR the app already assumes; a restart forgets
every count.
"""

import math
import threading
import time
from collections import deque
from collections.abc import Callable

WINDOW_S = 3600


class RateLimiter:
    """At most `limit` uploads per client in any `window_s` seconds."""

    def __init__(
        self,
        limit: int,
        window_s: float = WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._lock = threading.Lock()
        self._uploads: dict[str, deque[float]] = {}
        self._last_sweep = clock()

    def hit(self, client: str) -> int | None:
        """Count an upload from `client`, or refuse it: None if it may go ahead, otherwise the
        whole seconds until it may (at least 1). A refused upload isn't counted."""
        now = self._clock()
        with self._lock:
            self._sweep(now)
            times = self._uploads.setdefault(client, deque())
            while times and times[0] <= now - self.window_s:
                times.popleft()
            if len(times) >= self.limit:
                return max(1, math.ceil(times[0] + self.window_s - now))
            times.append(now)
            return None

    def undo(self, client: str) -> None:
        """Stop counting `client`'s latest upload, which was turned away after all."""
        with self._lock:
            times = self._uploads.get(client)
            if times:
                times.pop()

    def _sweep(self, now: float) -> None:
        """Forget clients with nothing left in the window, at most once a window, so memory
        holds only the last hour's clients."""
        if now - self._last_sweep < self.window_s:
            return
        self._last_sweep = now
        for client in [
            c for c, times in self._uploads.items() if not times or times[-1] <= now - self.window_s
        ]:
            del self._uploads[client]


def client_address(peer: str | None, forwarded_for: list[str], trust_proxy: bool) -> str:
    """The address to count a request against.

    The direct peer, unless `trust_proxy`: then the last address in X-Forwarded-For, which is
    the one the proxy in front added. Earlier entries came from the client and can be anything.
    """
    if trust_proxy:
        entries = [entry.strip() for header in forwarded_for for entry in header.split(",")]
        entries = [entry for entry in entries if entry]
        if entries:
            return entries[-1]
    return peer or "unknown"
