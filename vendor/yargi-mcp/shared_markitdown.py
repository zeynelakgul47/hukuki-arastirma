"""Process-wide MarkItDown instance (MVE adaptation).

A new ``MarkItDown()`` per document starts its own magika/onnxruntime session
and thread pool. Long-running processes (archive sync, the live service)
exhausted their thread limit that way, so every module shares one instance.
"""

import threading

from markitdown import MarkItDown

_instance = None
_lock = threading.Lock()


def get_markitdown() -> MarkItDown:
    global _instance
    if _instance is None:
        with _lock:
            if _instance is None:
                _instance = MarkItDown()
    return _instance
