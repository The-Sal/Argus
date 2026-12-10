"""
Loader for the Argus Crypto Stack (ACS), the native library that signs for both perpetuals venues.

Lighter (`argus.perpetuals.lighter._signer`) and Hyperliquid (`argus.perpetuals.hyper._signer`) bind their
own functions on the one handle returned here. Installing the library is the satellite system's job
(`argus.satellite_sys.ArgusCryptoStack`); loading never downloads anything, so that neither an import nor
the middle of an order can block on the network.
"""
import ctypes
import threading
from argus.satellite_sys import ArgusCryptoStack



_library = None
_library_lock = threading.Lock()


def load_library() -> ctypes.CDLL:
    """
    Load (once, thread-safely) and return the pinned ACS shared library.

    :raises RuntimeError: If the pinned release is not installed.
    """
    global _library
    if _library is not None:
        return _library
    with _library_lock:
        if _library is None:
            acs = ArgusCryptoStack()
            if not acs.check_installed():
                raise RuntimeError(
                    f"Argus Crypto Stack {acs.version} is not installed. "
                    f"Run: python3 -m argus.satellite_sys ACS install"
                )
            _library = ctypes.CDLL(acs.install_path)
        return _library
