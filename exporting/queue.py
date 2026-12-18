"""Own the lifetime of a sequential batch of background export jobs."""
from collections import deque

from ..core.qtcompat import QtCore, Signal


class ExportQueue(QtCore.QObject):
    """Run one frozen export spec at a time; the window only presents status."""

    started = Signal(int, int, str)
    progress = Signal(int)
    completed = Signal(object)
    failed = Signal(str, object, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.job = None
        self._spec = None
        self._pending = deque()
        self._completed = []
        self._factory = None
        self._failure = None
        self._cancelled = False

    def start(self, specs, factory):
        if self.job is not None:
            raise RuntimeError('An export is already running.')
        self._pending = deque(specs)
        self._completed = []
        self._factory = factory
        self._failure = None
        self._cancelled = False
        self._advance()

    def cancel(self):
        if self.job is None:
            return
        self._pending.clear()
        self._cancelled = True
        self.job.requestInterruption()
        self.job.stop_now()

    def detach(self):
        """Stop receiving callbacks; the caller owns the final bounded wait."""
        job = self.job
        if job is not None:
            for signal, slot in ((job.progress, self._publish_progress),
                                 (job.error, self._record_error),
                                 (job.finished, self._job_finished),
                                 (job.finished, job.deleteLater)):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        self._pending.clear()
        self._factory = self._spec = self.job = None
        return job

    def _advance(self):
        if not self._pending:
            self._factory = None
            self.completed.emit(tuple(self._completed))
            return
        self._spec = self._pending.popleft()
        index = len(self._completed) + 1
        self.started.emit(index, index + len(self._pending), self._spec.path)
        try:
            job = self._factory(self._spec)
            job.progress.connect(self._publish_progress)
            job.error.connect(self._record_error)
            job.finished.connect(self._job_finished)
            job.finished.connect(job.deleteLater)
            self.job = job
            job.start()
        except Exception as exc:
            job = self.detach()
            if job is not None and not job.isRunning():
                job.deleteLater()
            self._abort(str(exc))

    def _publish_progress(self, value):
        if self.job is not None and self.sender() is self.job:
            self.progress.emit(value)

    def _record_error(self, message):
        if self.job is not None and self.sender() is self.job:
            self._failure = str(message)

    def _job_finished(self):
        if self.job is None or self.sender() is not self.job:
            return
        spec, self._spec, self.job = self._spec, None, None
        if self._cancelled or self._failure:
            self._abort(self._failure or 'Export cancelled')
            return
        self._completed.append(spec.path)
        self._advance()

    def _abort(self, message):
        self._pending.clear()
        self._factory = self._spec = None
        # A restoration/recovery error is actionable, even when Cancel
        # triggered the rollback. Only the explicit cancellation is quiet.
        self.failed.emit(message, tuple(self._completed),
                         message.strip().lower() == 'export cancelled')
