# -*- coding: utf-8 -*-
"""Progressive, frame-spaced thumbnails without full-file decoding.

Movie thumbnails use bounded parallel keyframe seeks, packed into up
to four cells in one FFmpeg contact strip. Old builds without the pack
filter fall back to individual seeks. Sequence thumbnails read only the
sampled frames and obey the displayed hole policy.

A few completed strips are cached in memory and keyed by media identity +
timeline geometry.
"""
from __future__ import absolute_import

import bisect
import collections
import os
import threading

from ..core.qtcompat import QtCore, QtGui, Signal
from ..media.ffmpeg import configure_process
from ..media.background import LatestMediaWork
from .cache import placeholder_image, read_image


def _default_concurrency():
    try:
        cpus = os.cpu_count() or 2
    except Exception:
        cpus = 2
    return max(1, min(2, cpus))


def _stamp(path):
    try:
        st = os.stat(path)
        return (path, st.st_size, getattr(st, 'st_mtime_ns', int(st.st_mtime * 1e9)))
    except OSError:
        return (path, None, None)


def _sequence_strip(request, cancelled):
    info, count, height, ffmpeg, known_keys = request
    files = info.sequence_files
    numbers = getattr(info, 'frame_numbers', ())
    existing = getattr(info, 'sequence_source_frames', ())
    policy = getattr(info, 'missing_policy', 'skip')
    expanded = (policy != 'skip' and len(numbers) == info.frame_count and
                len(existing) == len(files))
    paths = []
    for ordinal in range(count):
        if cancelled.is_set():
            return None
        index = min(info.frame_count - 1, int((ordinal + .5) * info.frame_count / count))
        if expanded:
            pos = bisect.bisect_left(existing, numbers[index])
            if pos < len(existing) and existing[pos] == numbers[index]:
                path = files[pos]
            elif policy == 'hold':
                path = files[max(0, pos - 1)]
            else:
                path = None
        else:
            path = files[min(len(files) - 1, index)]
        paths.append(path)
    # Only pixels that this strip actually samples can change its output.
    key = (tuple(_stamp(path) if path else None for path in paths), count, height, policy)
    if key in known_keys:
        return key, []
    width = max(2, min(256, int(round(info.width * height / max(1, info.height)))))
    images = []
    for ordinal, path in enumerate(paths):
        if cancelled.is_set():
            return None
        image = (read_image(path, (width, height), ffmpeg) if path else
                 placeholder_image(policy, (width, height)))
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
        self._waiting = collections.deque()
        self._active = {}          # QProcess -> packed ordinals, movies in flight
        self._height = 36
        self._width = 64
        self._key = None

    def request(self, info, count, thumb_h):
        self.cancel()
        self._info = info
        self._count = max(1, min(32, int(count), info.frame_count))
        self._height = max(24, min(144, int(thumb_h))) // 2 * 2
        self._width = max(2, min(256, round(info.width * self._height / max(1, info.height)))) // 2 * 2
        # Multiple 4K decoders reserve far more native surfaces than HD.
        group = 2 if info.width * info.height > 4_000_000 else 4
        self._waiting = collections.deque(
            tuple(range(i, min(i + group, self._count)))
            for i in range(0, self._count, group))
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
        if self._info is None or not self._waiting:
            return
        ordinals = self._waiting.popleft()
        info = self._info
        proc = configure_process(QtCore.QProcess(QtCore.QCoreApplication.instance()))
        token = self._generation
        proc.finished.connect(lambda *_: self._movie_done(proc, token))
        proc.errorOccurred.connect(lambda *_: self._movie_error(proc, token))
        proc.finished.connect(proc.deleteLater)
        proc.setProgram(self._ffmpeg)
        args = ['-hide_banner', '-loglevel', 'error', '-nostdin',
                '-filter_threads', '1', '-filter_complex_threads', '1']
        for ordinal in ordinals:
            frame = min(info.frame_count - 1, int((ordinal + .5) * info.frame_count / self._count))
            args += ['-threads', '1', '-noaccurate_seek', '-ss',
                     '{:.6f}'.format(frame / info.fps), '-i', info.path]
        scale = 'scale={}:{}:flags=fast_bilinear,setsar=1'.format(self._width, self._height)
        if len(ordinals) == 1:
            args += ['-map', '0:v:0', '-vf', scale]
        else:
            stages = ['[{}:v:0]trim=end_frame=1,setpts=PTS-STARTPTS,{}[t{}]'.format(i, scale, i)
                      for i in range(len(ordinals))]
            stages.append(''.join('[t{}]'.format(i) for i in range(len(ordinals))) +
                          'xstack=inputs={}:layout={}:shortest=1[out]'.format(
                              len(ordinals), '|'.join('{}_0'.format(i * self._width)
                                                      for i in range(len(ordinals)))))
            args += ['-filter_complex', ';'.join(stages), '-map', '[out]']
        args += ['-an', '-sn', '-dn', '-frames:v', '1', '-threads', '1',
                 '-c:v', 'mjpeg', '-pix_fmt', 'yuvj420p', '-q:v', '5',
                 '-f', 'image2pipe', 'pipe:1']
        proc.setArguments(args)
        self._active[proc] = ordinals
        proc.start()

    def _movie_done(self, proc, token):
        if token != self._generation or proc not in self._active:
            return
        ordinals = self._active.pop(proc)
        data = bytes(proc.readAllStandardOutput())
        mosaic = QtGui.QPixmap()
        valid = (proc.exitCode() == 0 and data and mosaic.loadFromData(data, 'JPG')
                 and mosaic.width() == self._width * len(ordinals)
                 and mosaic.height() == self._height)
        if valid:
            for n, ordinal in enumerate(ordinals):
                if token != self._generation:
                    return
                self._publish(ordinal, mosaic.copy(n * self._width, 0,
                                                   self._width, self._height))
        elif len(ordinals) > 1:
            # Partial/corrupt pack or older FFmpeg: only retry these cells.
            self._waiting.extendleft((ordinal,) for ordinal in reversed(ordinals))
        self._advance_movies()

    def _movie_error(self, proc, token):
        if token != self._generation or proc not in self._active:
            return
        if proc.error() == QtCore.QProcess.FailedToStart:
            del self._active[proc]
            proc.deleteLater()
            self._advance_movies()

    def _advance_movies(self):
        self._launch_next_movie()
        if not self._active and not self._waiting:
            self._finish()

    # -- shared ------------------------------------------------------------
    def _publish(self, ordinal, pixmap):
        self._entries.append((ordinal, pixmap))
        self.produced.emit(ordinal, pixmap)

    def _finish(self):
        self._seq_timer.stop()
        if self._key is not None and len(self._entries) == self._count:
            self._cache[self._key] = list(self._entries)
            self._cache.move_to_end(self._key)
            while len(self._cache) > 4:
                self._cache.popitem(last=False)
        self.finished.emit()

    def is_running(self):
        return bool(self._active) or self._seq_timer.isActive()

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
        self._waiting.clear()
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
