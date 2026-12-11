# -*- coding: utf-8 -*-
"""OpenRV-style frame cache.

One memory-bounded store of decoded frames, filled in the background:

* Movies are decoded by one FFmpeg process at a time, streaming raw BGRA
  frames forward from the first missing frame. A seek outside what the
  decoder is about to produce restarts it there; otherwise it keeps going.
* Image sequences (and stills) are read by a small thread pool, nearest
  frames first, with QImageReader. EXR and other formats Qt cannot read go
  through FFmpeg one file at a time.

What to cache follows the playhead in the play direction, inside the in/out
range, wrapping when looping. Region mode tries to keep the whole in/out
range; look-ahead mode keeps a window ahead of the playhead. When the memory
budget is reached, frames outside the range go first, then frames furthest
behind the playhead. Frames are never decoded on the GUI thread.
"""
from __future__ import absolute_import

import os
import subprocess
import threading

from ..core.qtcompat import QtCore, QtGui, Signal
from ..media.ffmpeg import media_environment, _no_window_kwargs

CACHE_OFF = 'off'
CACHE_REGION = 'region'
CACHE_LOOKAHEAD = 'lookahead'
CACHE_MODES = (CACHE_OFF, CACHE_REGION, CACHE_LOOKAHEAD)

DEFAULT_CACHE_MB = 2048
DEFAULT_DECODE_WIDTH = 2048
LOOKAHEAD_SECONDS = 4.0
BEHIND_FRAMES = 12
QT_READABLE = tuple('.' + bytes(f).decode('ascii').lower()
                    for f in QtGui.QImageReader.supportedImageFormats())


def contiguous_ranges(frames):
    ranges = []
    for frame in sorted(frames):
        if ranges and frame == ranges[-1][1] + 1:
            ranges[-1][1] = frame
        else:
            ranges.append([frame, frame])
    return [tuple(r) for r in ranges]


def decode_size(width, height, max_width):
    """Even-sized decode resolution no wider than ``max_width``."""
    width, height = max(2, int(width)), max(2, int(height))
    if width > max_width:
        height = height * max_width / float(width)
        width = max_width
    return max(2, int(width) // 2 * 2), max(2, int(round(height)) // 2 * 2)


def ffmpeg_still(ffmpeg, path, size=None):
    """Decode one image file with FFmpeg into a QImage (thread-safe)."""
    args = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-i', path,
            '-frames:v', '1']
    if size:
        args += ['-vf', 'scale={}:{}'.format(*size),
                 '-pix_fmt', 'bgra', '-f', 'rawvideo', 'pipe:1']
    else:  # unknown size: let FFmpeg hand back a PNG
        args += ['-f', 'image2pipe', '-c:v', 'png', 'pipe:1']
    kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                  env=media_environment())
    kwargs.update(_no_window_kwargs())
    data = subprocess.run(args, timeout=60, **kwargs).stdout
    if not size:
        return QtGui.QImage.fromData(data, 'PNG')
    width, height = size
    if len(data) < width * height * 4:
        return QtGui.QImage()
    return QtGui.QImage(data, width, height, width * 4,
                        QtGui.QImage.Format_ARGB32).copy()


def read_image(path, size, ffmpeg=None):
    """Read one still, scaled to ``size`` (thread-safe)."""
    if not path or not os.path.isfile(path):
        return QtGui.QImage()
    if os.path.splitext(path)[1].lower() in QT_READABLE:
        reader = QtGui.QImageReader(path)
        reader.setAutoTransform(True)
        if size:
            reader.setScaledSize(QtCore.QSize(*size))
        image = reader.read()
        if not image.isNull():
            return image
    if ffmpeg:
        try:
            return ffmpeg_still(ffmpeg, path, size)
        except (OSError, subprocess.SubprocessError):
            pass
    return QtGui.QImage()


def placeholder_image(policy, size):
    """Slate shown for an intentional sequence hole (black/checker/error)."""
    from ..media.missing_placeholder import raster_placeholder
    width, height = size
    data = raster_placeholder(policy if policy in ('black', 'checker', 'error')
                              else 'black', width, height, 4)
    return QtGui.QImage(data, width, height, width * 4,
                        QtGui.QImage.Format_RGBA8888).copy()


class _MovieDecoder(threading.Thread):
    """Stream frames ``start..end`` of a movie from one FFmpeg process."""

    def __init__(self, cache, ffmpeg, path, fps, start, end, size, generation):
        threading.Thread.__init__(self, name='FrameReviewerMovieDecode')
        self.daemon = True
        self.cache, self.ffmpeg, self.path = cache, ffmpeg, path
        self.fps, self.size, self.generation = float(fps), size, generation
        self.start_frame, self.end = int(start), int(end)
        self.position = int(start)          # next frame this decoder emits
        self._stop = threading.Event()
        self._proc = None

    def stop(self):
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    @property
    def stopped(self):
        return self._stop.is_set()

    def run(self):
        width, height = self.size
        frame_bytes = width * height * 4
        args = [self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
                '-ss', '{:.6f}'.format(self.start_frame / self.fps), '-i', self.path,
                '-an', '-sn', '-dn', '-map', '0:v:0',
                '-frames:v', str(self.end - self.start_frame + 1),
                '-vf', 'scale={}:{}:flags=bilinear'.format(width, height),
                '-pix_fmt', 'bgra', '-f', 'rawvideo', 'pipe:1']
        kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                      bufsize=frame_bytes * 2, env=media_environment())
        kwargs.update(_no_window_kwargs())
        try:
            self._proc = subprocess.Popen(args, **kwargs)
            stream = self._proc.stdout
            while not self._stop.is_set() and self.position <= self.end:
                data = stream.read(frame_bytes)
                if not data or len(data) < frame_bytes:
                    break
                image = QtGui.QImage(data, width, height, width * 4,
                                     QtGui.QImage.Format_ARGB32).copy()
                if self._stop.is_set():
                    break
                self.cache._deliver(self.generation, self.position, image)
                self.position += 1
        except OSError as exc:
            self.cache._decoder_failed(self.generation, str(exc))
        finally:
            self.stop()
            if self._proc is not None:
                try:
                    self._proc.wait(timeout=2)
                except subprocess.SubprocessError:
                    pass
                if self._proc.stdout is not None:
                    self._proc.stdout.close()
            self.cache._decoder_finished(self)


class FrameCache(QtCore.QObject):
    """Decoded frames for one source, filled around the playhead."""

    frameReady = Signal(int)          # GUI thread: a frame became available
    changed = Signal(object, object)  # cached ranges, wanted window
    failed = Signal(str)

    def __init__(self, ffmpeg, frame_count, fps, width, height, files=None,
                 movie=None, budget_mb=DEFAULT_CACHE_MB,
                 decode_width=DEFAULT_DECODE_WIDTH, mode=CACHE_LOOKAHEAD,
                 workers=4, missing_policy='black', parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.frame_count = max(1, int(frame_count))
        self.fps = max(0.001, float(fps))
        self.files = list(files or [])       # one path (or None: hole) per frame
        self.missing_policy = missing_policy
        self.movie = movie
        self.size = decode_size(width, height, int(decode_width))
        self.frame_bytes = self.size[0] * self.size[1] * 4
        self.budget = max(64, int(budget_mb)) * 1024 * 1024
        self.mode = mode if mode in CACHE_MODES else CACHE_LOOKAHEAD
        self._frames = {}
        self._lock = threading.Lock()
        self._generation = 0
        self._decoder = None
        self._pool = []
        self._queue = []
        self._queued = set()
        self._workers = max(1, int(workers))
        self._playhead, self._direction = 0, 1
        self._low, self._high = 0, self.frame_count - 1
        self._loop = True
        self._closed = False
        self._pending = []
        self._flush = QtCore.QTimer(self)
        self._flush.setInterval(15)
        self._flush.timeout.connect(self._flush_delivered)
        self._flush.start()

    # -- public ----------------------------------------------------------
    @property
    def capacity(self):
        return max(2, self.budget // max(1, self.frame_bytes))

    def get(self, frame):
        return self._frames.get(int(frame))

    def has(self, frame):
        return int(frame) in self._frames

    def cached_ranges(self):
        return contiguous_ranges(self._frames)

    def set_mode(self, mode):
        self.mode = mode if mode in CACHE_MODES else CACHE_LOOKAHEAD
        if self.mode == CACHE_OFF:
            keep = self._frames.get(self._playhead)
            self._frames = {self._playhead: keep} if keep is not None else {}
        self._schedule()

    def set_range(self, low, high, loop=True):
        self._low = max(0, min(int(low), self.frame_count - 1))
        self._high = max(self._low, min(int(high), self.frame_count - 1))
        self._loop = bool(loop)
        self._schedule()

    def focus(self, frame, direction=1):
        """Tell the cache where the playhead is and which way it moves."""
        self._playhead = max(0, min(int(frame), self.frame_count - 1))
        self._direction = -1 if direction < 0 else 1
        self._schedule()

    def shutdown(self):
        self._closed = True
        self._flush.stop()
        self._generation += 1
        self._stop_decoder()
        with self._lock:
            self._queue = []
            self._queued.clear()
        self._frames.clear()

    # -- what to keep ----------------------------------------------------
    def wanted(self):
        """Frames to have cached, most urgent first."""
        frame, low, high = self._playhead, self._low, self._high
        if self.mode == CACHE_OFF:
            return [frame]
        if self.mode == CACHE_REGION:
            limit = high - low + 1
        else:
            limit = int(LOOKAHEAD_SECONDS * self.fps) + 1
        limit = min(limit, self.capacity - BEHIND_FRAMES, high - low + 1)
        order, current = [], frame
        if not low <= current <= high:
            low, high = 0, self.frame_count - 1
        for _ in range(max(1, limit)):
            order.append(current)
            current += self._direction
            if current > high or current < low:
                if not self._loop:
                    break
                current = low if current > high else high
            if current == frame:
                break
        behind = [frame - self._direction * i for i in range(1, BEHIND_FRAMES + 1)]
        order.extend(f for f in behind if low <= f <= high and f not in order)
        return order

    def _evict(self, wanted):
        keep = set(wanted)
        over = len(self._frames) - self.capacity
        if self.mode == CACHE_OFF:
            for frame in [f for f in self._frames if f not in keep]:
                del self._frames[frame]
            return
        if over <= 0:
            return
        head, step = self._playhead, self._direction

        def priority(frame):
            outside = not self._low <= frame <= self._high
            behind = (head - frame) * step
            return (outside, behind if behind > 0 else -1, abs(frame - head))
        for frame in sorted((f for f in self._frames if f not in keep),
                            key=priority, reverse=True)[:over]:
            del self._frames[frame]

    # -- scheduling ------------------------------------------------------
    def _schedule(self):
        if self._closed:
            return
        wanted = self.wanted()
        self._evict(wanted)
        missing = [f for f in wanted if f not in self._frames]
        if self.movie:
            self._schedule_movie(missing)
        else:
            self._schedule_files(missing)
        self.changed.emit(self.cached_ranges(), (wanted[0], wanted[-1]) if wanted else None)

    def _schedule_movie(self, missing):
        decoder = self._decoder
        if not missing:
            return
        first = missing[0]
        if decoder is not None and not decoder.stopped:
            # Keep a running decoder if it will reach the next missing frame soon.
            if decoder.position <= first <= decoder.end and first - decoder.position <= self.fps * 2:
                return
            self._stop_decoder()
        wanted = set(missing)
        block = max(8, int(self.fps * 2))
        if self._direction < 0:
            # Reverse: decode the block that ends at the needed frame, so the
            # frames behind the playhead arrive together.
            start = first
            while start - 1 >= self._low and (start - 1) in wanted and first - start < block:
                start -= 1
            first, end = start, first
        else:
            end = first
            while end + 1 <= self._high and (end + 1) in wanted:
                end += 1
            end = max(end, min(self._high, first + block))
        self._generation += 1
        self._decoder = _MovieDecoder(self, self.ffmpeg, self.movie, self.fps,
                                      first, end, self.size, self._generation)
        self._decoder.start()

    def _schedule_files(self, missing):
        with self._lock:
            self._queue = [f for f in missing if f < len(self.files)]
            self._queued = set(self._queue)
        self._pool = [t for t in self._pool if t.is_alive()]
        while len(self._pool) < self._workers and self._queue:
            worker = threading.Thread(target=self._file_worker,
                                      args=(self._generation,),
                                      name='FrameReviewerImageDecode')
            worker.daemon = True
            self._pool.append(worker)
            worker.start()

    def _file_worker(self, generation):
        while not self._closed and generation == self._generation:
            with self._lock:
                if not self._queue:
                    return
                frame = self._queue.pop(0)
                self._queued.discard(frame)
            if frame in self._frames:
                continue
            path = self.files[frame]
            if path is None:
                image = placeholder_image(self.missing_policy, self.size)
            else:
                image = read_image(path, self.size, self.ffmpeg)
                if image.isNull():
                    image = self._unreadable(frame)
            self._deliver(generation, frame, image)

    def _unreadable(self, frame):
        image = QtGui.QImage(self.size[0], self.size[1], QtGui.QImage.Format_ARGB32)
        image.fill(QtGui.QColor('#191e24'))
        painter = QtGui.QPainter(image)
        painter.setPen(QtGui.QColor('#f0dcdc'))
        painter.drawText(image.rect(), QtCore.Qt.AlignCenter,
                         'Cannot read frame\n{}'.format(os.path.basename(self.files[frame])))
        painter.end()
        return image

    def _stop_decoder(self):
        if self._decoder is not None:
            self._decoder.stop()
            self._decoder = None

    # -- worker callbacks (any thread) -----------------------------------
    def _deliver(self, generation, frame, image):
        with self._lock:
            self._pending.append((generation, frame, image))

    def _decoder_failed(self, generation, message):
        with self._lock:
            self._pending.append((generation, None, message))

    def _decoder_finished(self, decoder):
        pass

    def _flush_delivered(self):
        with self._lock:
            pending, self._pending = self._pending, []
        if not pending:
            if self._decoder is not None and self._decoder.stopped:
                self._decoder = None
                self._schedule()
            return
        ready = []
        for generation, frame, image in pending:
            if frame is None:
                self.failed.emit(image)
                continue
            # Frames from a replaced decoder are still correct frames.
            self._frames[frame] = image
            ready.append(frame)
        self._evict(self.wanted())
        for frame in ready:
            if frame in self._frames:
                self.frameReady.emit(frame)
        self.changed.emit(self.cached_ranges(), None)
        if self._decoder is None or self._decoder.stopped:
            self._decoder = None
            self._schedule()
