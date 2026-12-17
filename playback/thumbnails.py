# -*- coding: utf-8 -*-
"""Progressive, frame-spaced thumbnails without full-file decoding.

Movie thumbnails are extracted with keyframe-accurate fast seeks
(``-noaccurate_seek``), so FFmpeg lands on the nearest keyframe instead of
decoding forward to an exact timestamp -- the dominant cost on long-GOP codecs.
A small pool of single-frame extractions runs concurrently so the strip fills in
parallel rather than one blocking seek at a time, while each process stays
``-threads 1`` so the work cannot swamp the active playback decoder. Long movies
are still never decoded in their entirety just to draw a small strip.

Image-sequence thumbnails decode at reduced size through ``QImageReader`` (so
libjpeg/libpng produce a small image directly instead of a full-resolution
decode plus downscale) and route EXR frames through the dedicated reader, which
Qt cannot open on its own.

A few completed strips are cached in memory and keyed by media identity +
timeline geometry.
"""
from __future__ import absolute_import

import collections
import os
import threading

from ..core.qtcompat import QtCore, QtGui, Signal
from ..media.ffmpeg import configure_process
from ..media.background import LatestMediaWork
from .cache import read_image


def _default_concurrency():
    try:
        cpus = os.cpu_count() or 2
    except Exception:
        cpus = 2
    return max(1, min(4, cpus))


def _stamp(path):
    try:
        st = os.stat(path)
        return (path, st.st_size, getattr(st, 'st_mtime_ns', int(st.st_mtime * 1e9)))
    except OSError:
        return (path, None, None)


def _sequence_strip(request, cancelled):
    info, count, height, ffmpeg, known_keys = request
    files = info.sequence_files
    stamps = []
    for path in files:
        if cancelled.is_set():
            return None
        stamps.append(_stamp(path))
    key = (tuple(stamps), count, height)
    if key in known_keys:
        return key, []
    width = max(2, min(256, int(round(info.width * height / max(1, info.height)))))
    images = []
    for ordinal in range(count):
        if cancelled.is_set():
            return None
        index = min(len(files) - 1, int((ordinal + .5) * len(files) / count))
        image = read_image(files[index], (width, height), ffmpeg)
        if not image.isNull():
            images.append((ordinal, image))
    return key, images


class ThumbnailStripJob(QtCore.QObject):
    started = Signal(int)
    produced = Signal(int, object)
    finished = Signal()

    def __init__(self, ffmpeg, parent=None, concurrency=None):
        QtCore.QObject.__init__(self, parent)
        self._ffmpeg = ffmpeg
        self._concurrency = concurrency or _default_concurrency()
        self._generation = 0
        self._seq_timer = QtCore.QTimer(self)
        self._seq_timer.setInterval(30)
        self._seq_timer.timeout.connect(self._sequence_finished)
        self._seq_worker = LatestMediaWork(_sequence_strip)
        self._seq_cancel = None
        self._entries = []
        self._cache = collections.OrderedDict()
        self._info = None
        self._count = 0
        self._next_ordinal = 0     # next movie sample to launch
        self._active = {}          # QProcess -> ordinal, movies in flight
        self._height = 36
        self._key = None

    def request(self, info, count, thumb_h):
        self.cancel()
        self._info = info
        self._count = max(2, int(count))
        self._height = max(24, int(thumb_h))
        self._next_ordinal = 0
        self._entries = []
        if info.is_sequence:
            self._key = None
            self.started.emit(self._count)
            self._seq_cancel = threading.Event()
            self._seq_worker.submit(
                self._generation,
                (info, self._count, self._height, self._ffmpeg, frozenset(self._cache)),
                self._seq_cancel)
            self._seq_timer.start()
        else:
            self._key = ((_stamp(os.path.realpath(info.path)),), self._count, self._height)
            self.started.emit(self._count)
            if not self._use_cached_strip():
                self._launch_movie_batch()

    def _use_cached_strip(self):
        cached = self._cache.get(self._key)
        if cached is None:
            return False
        self._cache.move_to_end(self._key)
        for ordinal, pixmap in cached:
            self.produced.emit(ordinal, pixmap)
        self.finished.emit()
        return True

    def _sequence_finished(self):
        result, running = self._seq_worker.poll()
        if not running:
            self._seq_timer.stop()
        if result is None:
            return
        generation, decoded, error = result
        if generation != self._generation:
            return
        if error is not None or decoded is None:
            self.finished.emit()
            return
        self._key, images = decoded
        if not self._use_cached_strip():
            for ordinal, image in images:
                self._publish(ordinal, QtGui.QPixmap.fromImage(image))
            self._finish()

    # -- movies ------------------------------------------------------------
    def _launch_movie_batch(self):
        for _ in range(self._concurrency):
            self._launch_next_movie()
        if not self._active:
            self._finish()

    def _launch_next_movie(self):
        if self._info is None or self._next_ordinal >= self._count:
            return
        ordinal = self._next_ordinal
        self._next_ordinal += 1
        info = self._info
        seconds = (ordinal + .5) * info.duration / self._count
        proc = configure_process(QtCore.QProcess(QtCore.QCoreApplication.instance()))
        token = self._generation
        proc.finished.connect(lambda *_: self._movie_done(proc, ordinal, token))
        proc.errorOccurred.connect(lambda *_: self._movie_error(proc, ordinal, token))
        proc.finished.connect(proc.deleteLater)
        proc.setProgram(self._ffmpeg)
        # ``-noaccurate_seek`` lands on the nearest keyframe before the input is
        # opened, skipping the forward decode an accurate seek would perform.
        proc.setArguments([
            '-hide_banner', '-loglevel', 'error', '-nostdin',
            '-noaccurate_seek', '-ss', '{:.6f}'.format(seconds), '-i', info.path,
            '-threads', '1', '-an', '-frames:v', '1',
            '-vf', 'scale=-2:{}'.format(self._height),
            '-f', 'image2pipe', '-vcodec', 'mjpeg', '-q:v', '5', 'pipe:1'])
        self._active[proc] = ordinal
        proc.start()

    def _movie_done(self, proc, ordinal, token):
        if token != self._generation or proc not in self._active:
            return
        del self._active[proc]
        data = bytes(proc.readAllStandardOutput())
        pixmap = QtGui.QPixmap()
        if data and pixmap.loadFromData(data, 'JPG') and not pixmap.isNull():
            self._publish(ordinal, pixmap)
        self._advance_movies()

    def _movie_error(self, proc, ordinal, token):
        if token != self._generation or proc not in self._active:
            return
        if proc.error() == QtCore.QProcess.FailedToStart:
            del self._active[proc]
            proc.deleteLater()
            self._advance_movies()

    def _advance_movies(self):
        self._launch_next_movie()
        if not self._active and self._next_ordinal >= self._count:
            self._finish()

    # -- shared ------------------------------------------------------------
    def _publish(self, ordinal, pixmap):
        self._entries.append((ordinal, pixmap))
        self.produced.emit(ordinal, pixmap)

    def _finish(self):
        self._seq_timer.stop()
        if self._key is not None:
            self._cache[self._key] = list(self._entries)
            self._cache.move_to_end(self._key)
            while len(self._cache) > 4:
                self._cache.popitem(last=False)
        self.finished.emit()

    def cancel(self, wait=False):
        self._generation += 1
        self._seq_timer.stop()
        if self._seq_cancel is not None:
            self._seq_cancel.set()
            self._seq_cancel = None
        if wait:
            self._seq_worker.close()
        procs = list(self._active)
        self._active = {}
        self._info = None
        self._entries = []
        for proc in procs:
            try:
                # Always disconnect before deleting so a killed proc's queued
                # finished/errorOccurred cannot fire into a deleted C++ object.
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
