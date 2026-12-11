"""
Replay protection. A request's nonce (its client-side timestamp) is accepted only if it is fresh and
has never been used by ANY ProductionUtils instance on this machine: instances share the root key, so a
per-process memory would let a request captured on its way to one instance be replayed against another.

The shared memory is a small file holding one nonce per line, guarded by an exclusive flock. Only nonces
still young enough to be replayed are kept, so it stays tiny. Instances share it if they run with the same
HOME; it cannot protect instances on different machines.
"""
import os
import math
import time
import fcntl
from pathlib import Path


class NonceCache:
    def __init__(self, tolerance: float = 1.0, path: Path = None):
        self._tolerance = tolerance
        self._path = Path(path) if path is not None else Path.home() / ".argus" / "prod_nonces"

    def check(self, nonce: float) -> bool:
        """
        True exactly once per fresh nonce, across threads and processes. Raises OSError if the shared
        file cannot be used, so that a request is refused rather than accepted unchecked.
        """
        try:
            nonce = float(nonce)
        except OverflowError:
            return False
        # NaN compares False with everything: it would pass the window test and never count as seen
        if not math.isfinite(nonce):
            return False
        if abs(time.time() - nonce) > self._tolerance:
            return False  # outside window: stale or clock-skewed/replayed-future

        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+") as f:
            self._lock(f)  # released when the file is closed
            # read the clock again: waiting for the lock may have taken the nonce out of the window
            now = time.time()
            if abs(now - nonce) > self._tolerance:
                return False
            cutoff = now - 2 * self._tolerance
            seen = {n for n in map(_parse, f) if n is not None and n > cutoff}
            if nonce in seen:
                return False  # single-use
            seen.add(nonce)
            f.seek(0)
            f.truncate()
            f.writelines(f"{n!r}\n" for n in seen)
        return True

    def _lock(self, f):
        """
        Take the exclusive lock, waiting at most `tolerance` (after that the nonce has expired anyway).
        A plain blocking flock would let one frozen instance (suspended, in a debugger) hang all the others.
        A crashed or restarted instance cannot leave the lock behind: the OS drops it with the descriptor.
        """
        deadline = time.monotonic() + self._tolerance
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{self._path} is locked by another process")
                time.sleep(0.0005)


def _parse(line: str):
    """A stored nonce, or None for a damaged line (e.g. a write cut short by a crash)."""
    try:
        return float(line)
    except ValueError:
        return None
