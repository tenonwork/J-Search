"""Per-source fetch accounting for the Global run table.

Each fetcher receives one :class:`SourceReport`. It records how many raw items
the source returned and the first error that prevented a request or parse.
The pipeline later adds the post-filter counts (kept, strict, red flags and
below-10) and stores the row in ``batch_stats``.
"""

import threading


class SourceReport:
    """Thread-safe fetch counters for one source."""

    def __init__(self, source):
        self.source = source
        self._fetched = 0
        self._error = ''
        self._lock = threading.Lock()

    def add(self, count=1):
        try:
            count = max(0, int(count))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._fetched += count

    def fail(self, error):
        message = str(error or '').strip()
        if not message:
            message = error.__class__.__name__ if error is not None else 'unknown error'
        with self._lock:
            if not self._error:
                self._error = message

    @property
    def fetched(self):
        with self._lock:
            return self._fetched

    @property
    def error(self):
        with self._lock:
            return self._error

    def as_dict(self):
        return {
            'source': self.source,
            'fetched': self.fetched,
            'error': self.error,
        }
