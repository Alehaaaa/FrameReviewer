"""A single media worker with a replaceable pending request.

Only plain request/result data crosses threads. No worker calls Qt widgets.
"""

import threading


class LatestMediaWork(object):
    def __init__(self, process):
        self._process = process
        self._lock = threading.Lock()
        self._pending = None
        self._result = None
        self._running = False
        self._closed = False

    def submit(self, token, value, options):
        with self._lock:
            if self._closed:
                return
            self._pending = (token, value, options)
            self._result = None
            if not self._running:
                self._running = True
                threading.Thread(target=self._work, daemon=True,
                                 name='FrameReviewerOpening').start()

    def _work(self):
        while True:
            with self._lock:
                request, self._pending = self._pending, None
                if self._closed or request is None:
                    self._running = False
                    return
            token, value, options = request
            try:
                result = (token, self._process(value, options), None)
            except Exception as exc:
                result = (token, None, str(exc))
            with self._lock:
                if not self._closed and self._pending is None:
                    self._result = result

    def poll(self):
        with self._lock:
            result, self._result = self._result, None
            return result, self._running

    def close(self):
        with self._lock:
            self._closed = True
            self._pending = self._result = None
