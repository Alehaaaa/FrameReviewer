# -*- coding: utf-8 -*-
"""Audio waveform peaks via a non-blocking QProcess ffmpeg decode.

Mirrors the professional approach: decode the audio mono and resampled to a
very low rate (1000 Hz), so a whole clip is only a few thousand samples. Peaks
are bucketed and normalised by the 98th percentile so one loud transient does
not flatten the rest. numpy is used when present, with a pure-Python fallback.
"""
from __future__ import absolute_import

import array
import collections
import os
import sys
import math

from ..core.qtcompat import QtCore, Signal
from ..media.ffmpeg import configure_process
from ..media.background import LatestMediaWork

SAMPLE_RATE = 1000
MAX_BINS = 2000


class WaveformJob(QtCore.QObject):
    ready = Signal(object)      # list[float] in 0..1, or [] when no audio

    def __init__(self, ffmpeg, parent=None):
        QtCore.QObject.__init__(self, parent)
        self._ffmpeg = ffmpeg
        self._proc = None
        self._key = None
        self._cache = collections.OrderedDict()
        self._generation = 0
        self._peak_worker = LatestMediaWork(
            lambda raw, _: WaveformJob._peaks(raw))
        self._peak_timer = QtCore.QTimer(self)
        self._peak_timer.setInterval(8)
        self._peak_timer.timeout.connect(self._finish_peaks)

    def request(self, source, duration, stream_index=0, delay_ms=0):
        """Generate the selected soundtrack's peaks on VIDEO record time.

        `stream_index` is FFmpeg audio ordinal, not the container stream id.
        Positive delay inserts silence; negative delay trims early sound. This
        modifies only the mono visualization, never actual audio device routing.
        """
        duration = float(duration)
        if not math.isfinite(duration) or not .1 <= duration <= 86400:
            raise ValueError('Waveform duration must be within 0.1–86400 seconds.')
        if type(stream_index) is not int or not 0 <= stream_index <= 63:
            raise ValueError('Invalid audio waveform stream ordinal.')
        if type(delay_ms) is not int or abs(delay_ms) > 60000:
            raise ValueError('Waveform signed audio delay exceeds 60 seconds.')
        self.cancel()
        try:
            stat = os.stat(source)
            self._key = (os.path.realpath(source), stat.st_size,
                         getattr(stat, 'st_mtime_ns', int(stat.st_mtime * 1e9)),
                         round(duration, 6), stream_index, delay_ms)
        except OSError:
            self._key = (source, None, None, round(duration, 6),
                         stream_index, delay_ms)
        cached = self._cache.get(self._key)
        if cached is not None:
            self._cache.move_to_end(self._key)
            self.ready.emit(cached)
            return
        # Keep the whole recording, including very long sources, within a
        # predictable PCM budget without truncating the tail.
        sample_rate = max(4, min(SAMPLE_RATE, int(500000 / max(1.0, duration))))
        proc = configure_process(QtCore.QProcess(QtCore.QCoreApplication.instance()))
        proc.finished.connect(lambda *_: self._finished(proc))
        proc.errorOccurred.connect(lambda *_: self._failed(proc))
        proc.setProgram(self._ffmpeg)
        # Rectify each channel before mixing or resampling: opposite-phase
        # stereo must not display as silence, nor should high tones alias to
        # zero in a low-rate visualization. This does not change audio output.
        effects = ['aeval=abs(val(ch))',
                   'aformat=channel_layouts=mono', 'asetpts=PTS-STARTPTS']
        if delay_ms < 0:
            effects += ['atrim=start={:.6f}'.format(-delay_ms / 1000.),
                        'asetpts=PTS-STARTPTS']
        elif delay_ms > 0:
            # Apply after mono conversion, so one deliberate visualization
            # delay cannot depend on an unknown surround channel layout.
            effects.append('adelay={}'.format(delay_ms))
        effects += ['apad', 'atrim=duration={:.6f}'.format(duration)]
        proc.setArguments([
            '-v', 'error', '-nostdin', '-threads', '1', '-filter_threads', '1', '-i', source,
            '-map', '0:a:{}'.format(stream_index), '-vn', '-threads', '1',
            '-ac', '1', '-ar', str(sample_rate), '-af', ','.join(effects),
            '-f', 's16le', 'pipe:1'])
        self._proc = proc
        proc.start()

    def _failed(self, proc):
        # A cancelled proc may already be scheduled for deletion; touching its
        # C++ object then raises. Only act on the still-current proc.
        try:
            if proc is self._proc and proc.error() == QtCore.QProcess.FailedToStart:
                self._proc = None
                proc.deleteLater()
                self.ready.emit([])
        except RuntimeError:
            pass

    def _finished(self, proc):
        # If this is not the current proc it was already cancelled (and
        # deleteLater'd); do not touch its deleted C++ object again.
        if proc is not self._proc:
            return
        try:
            raw = bytes(proc.readAllStandardOutput())
            success = (proc.exitStatus() == QtCore.QProcess.NormalExit and
                       proc.exitCode() == 0)
            proc.deleteLater()
        except RuntimeError:
            self._proc = None
            self.ready.emit([])
            return
        self._proc = None
        if not success:
            self.ready.emit([])
            return
        self._peak_worker.submit(self._generation, raw, None)
        self._peak_timer.start()

    def _finish_peaks(self):
        result, running = self._peak_worker.poll()
        if not running:
            self._peak_timer.stop()
        if result is None:
            return
        token, peaks, error = result
        if token != self._generation:
            return
        if error is not None:
            self.ready.emit([])
            return
        if self._key is not None:
            self._cache[self._key] = peaks
            self._cache.move_to_end(self._key)
            while len(self._cache) > 4:
                self._cache.popitem(last=False)
        self.ready.emit(peaks)

    @staticmethod
    def _peaks(raw):
        if len(raw) < 4:
            return []
        samples = array.array('h')
        samples.frombytes(raw[:len(raw) - (len(raw) % 2)])
        if sys.byteorder == 'big':
            samples.byteswap()
        size = len(samples)
        bins = min(MAX_BINS, size)
        view = memoryview(samples)
        peaks = []
        for i in range(bins):
            # The FFmpeg filter rectifies audio before resampling; retain
            # negative extrema too for compatibility with callers supplying PCM.
            chunk = view[size * i // bins:size * (i + 1) // bins]
            peaks.append(max(max(chunk), -min(chunk)) / 32768.0)
        ordered = sorted(peaks)
        norm = max(0.05, ordered[int(0.98 * (len(ordered) - 1))])
        return [min(1.0, p / norm) for p in peaks]

    def is_running(self):
        return self._proc is not None or self._peak_timer.isActive()

    def cancel(self, wait=False):
        self._generation += 1
        self._peak_timer.stop()
        if wait:
            self._peak_worker.close()
        proc = self._proc
        self._proc = None
        self._key = None
        if proc is not None:
            try:
                # Always disconnect before deleting: otherwise the killed
                # proc's queued finished/errorOccurred signal fires into
                # _finished/_failed after deleteLater has freed the C++ object.
                proc.finished.disconnect()
                proc.errorOccurred.disconnect()
            except RuntimeError:
                pass
            try:
                if proc.state() != QtCore.QProcess.NotRunning:
                    proc.kill()
                    if wait:
                        proc.waitForFinished(1500)
                proc.deleteLater()
            except RuntimeError:
                pass
