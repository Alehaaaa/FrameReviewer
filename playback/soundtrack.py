"""A temporary audio-only input for Maya's macOS multimedia backend."""
import os

from ..core.qtcompat import QtCore, Signal
from ..core.scratch import ScratchDirectory
from ..media.ffmpeg import configure_process

PCM_SECONDS = 180.0
TIMEOUT_MS = 30000
OUTPUT_TAIL_SECONDS = .25


class SoundtrackJob(QtCore.QObject):
    """Demux in the background. Own the output until the media player closes."""

    ready = Signal(str)  # empty path on failure (never an incomplete file)

    def __init__(self, ffmpeg, parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self._proc = None
        self._folder = None
        self._path = None
        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timeout)

    def start(self, source, duration, channels):
        self.close()
        try:
            self._folder = ScratchDirectory('audio')
        except OSError:
            self.close()
            self.ready.emit('')
            return
        pcm = 0 < duration <= PCM_SECONDS
        name = 'soundtrack.wav' if pcm else 'soundtrack.m4a'
        self._path = os.path.join(self._folder.path, name)
        # Keep the device out of EOF while the final video frame is visible.
        # At a marked or full loop the transport still seeks to the exact mark.
        filters = 'aresample=async=1:first_pts=0'
        if duration > 0:
            filters += ',apad'
        args = ['-v', 'error', '-nostdin', '-threads', '1', '-filter_threads', '1',
                '-i', source, '-map', '0:a:0', '-vn', '-sn', '-dn', '-map_metadata', '-1',
                '-af', filters, '-ar', '48000',
                '-ac', str(min(2, max(1, channels))), '-threads', '1']
        if duration > 0:
            args += ['-t', '{:.6f}'.format(duration + OUTPUT_TAIL_SECONDS)]
        args += ['-c:a', 'pcm_s16le'] if pcm else ['-c:a', 'aac', '-b:a', '192k']
        args.append(self._path)
        proc = configure_process(QtCore.QProcess(QtCore.QCoreApplication.instance()))
        proc.setStandardOutputFile(QtCore.QProcess.nullDevice())
        proc.setStandardErrorFile(QtCore.QProcess.nullDevice())
        proc.finished.connect(lambda code, status: self._done(
            proc, code == 0 and status == QtCore.QProcess.NormalExit))
        proc.errorOccurred.connect(lambda error: self._done(proc, False)
                                   if error == QtCore.QProcess.FailedToStart else None)
        self._proc = proc
        proc.start(self.ffmpeg, args)
        if self._proc is proc:
            self._timer.start(TIMEOUT_MS)

    def _done(self, proc, ok):
        if proc is not self._proc:
            return
        self._proc = None
        self._timer.stop()
        self._dispose(proc)
        try:
            valid = ok and os.path.getsize(self._path) > 1024
        except OSError:
            valid = False
        if not valid:
            self.close()
        self.ready.emit(self._path if valid else '')

    def _timeout(self):
        if self._proc is not None:
            self.close()
            self.ready.emit('')

    @staticmethod
    def _dispose(proc, cancel=False):
        for signal in (proc.finished, proc.errorOccurred):
            try:
                signal.disconnect()
            except RuntimeError:
                pass
        if cancel and proc.state() != QtCore.QProcess.NotRunning:
            proc.kill()
            proc.waitForFinished(250)
        proc.deleteLater()

    def close(self):
        self._timer.stop()
        proc, self._proc = self._proc, None
        if proc is not None:
            self._dispose(proc, cancel=True)
        if self._folder is not None:
            self._folder.close()
        self._folder = None
        self._path = None
