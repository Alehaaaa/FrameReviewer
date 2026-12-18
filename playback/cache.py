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
import time
from functools import lru_cache

from ..core.qtcompat import QtCore, QtGui, Signal, Slot
from ..media.ffmpeg import media_environment, _no_window_kwargs
from .cache_window import planned_frames

CACHE_OFF = 'off'
CACHE_REGION = 'region'
CACHE_LOOKAHEAD = 'lookahead'
CACHE_MODES = (CACHE_OFF, CACHE_REGION, CACHE_LOOKAHEAD)

DEFAULT_CACHE_MB = 2048
DEFAULT_DECODE_WIDTH = 2048
PENDING_FRAMES = 4
_DELIVERY_TYPE = QtCore.QEvent.Type(QtCore.QEvent.registerEventType())
SCRUB_RESTART_SECONDS = .040
SCRUB_FIRST_SAMPLE_SECONDS = .125


@lru_cache(maxsize=1)
def _qt_readable():
    return frozenset('.' + bytes(f).decode('ascii').lower()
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
                 '-threads', '1', '-vsync', '0', '-pix_fmt', 'bgra',
                '-f', 'rawvideo', 'pipe:1']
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
    if os.path.splitext(path)[1].lower() in _qt_readable():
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

    def __init__(self, cache, ffmpeg, path, fps, start, end, size, generation, ceiling, threads, source_stride=1):
        threading.Thread.__init__(self, name='FrameReviewerMovieDecode')
        self.daemon = True
        self.cache, self.ffmpeg, self.path = cache, ffmpeg, path
        self.fps, self.size, self.generation = float(fps), size, generation
        self.start_frame, self.end = int(start), int(end)
        self.position = int(start)          # next frame this decoder emits
        self.ceiling = ceiling
        self.threads = threads
        self.source_stride = source_stride
        self._cancel = threading.Event()
        self._proc = None

    def stop(self):
        self._cancel.set()
        with self.cache._condition:
            self.cache._condition.notify_all()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    @property
    def stopped(self):
        return self._cancel.is_set()

    def run(self):
        width, height = self.size
        frame_bytes = width * height * 4
        scale = 'scale={}:{}:flags=bilinear'.format(width, height)
        if self.source_stride > 1:
            scale = r'select=not(mod(n\,{})),'.format(self.source_stride) + scale
        args = [self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
                '-threads', str(self.threads), '-filter_threads', '1',
                '-ss', '{:.6f}'.format(self.start_frame / self.fps), '-i', self.path,
                '-an', '-sn', '-dn', '-map', '0:v:0',
                '-frames:v', str(self.end - self.start_frame + 1),
                '-vf', scale,
                '-threads', '1', '-vsync', '0', '-pix_fmt', 'bgra',
                '-f', 'rawvideo', 'pipe:1']
        kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                      bufsize=256 * 1024, env=media_environment())
        kwargs.update(_no_window_kwargs())
        try:
            self._proc = subprocess.Popen(args, **kwargs)
            stream = self._proc.stdout
            data = bytearray(frame_bytes)
            while self.position <= self.end and self.cache._movie_slot(self):
                # BufferedReader does the exact-length pipe copy in C. Reuse
                # the staging array; QImage owns a copy before the next read.
                read = stream.readinto(data)
                if read != frame_bytes:
                    if not self.stopped:
                        self.cache._decoder_failed(self.generation,
                            'Movie decoder ended before frame {}'.format(self.position))
                    break
                image = QtGui.QImage(data, width, height, width * 4,
                                     QtGui.QImage.Format_ARGB32).copy()
                self.cache._deliver_movie(self, image)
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
            self.cache._movie_exited(self.generation)


class FrameCache(QtCore.QObject):
    """Decoded frames for one source, filled around the playhead."""

    scrubSample = Signal(int, object)  # displayed only as a transient drag preview
    frameReady = Signal(int)          # GUI thread: a frame became available
    changed = Signal(object, object)  # cached ranges, wanted window
    failed = Signal(str)

    def __init__(self, ffmpeg, frame_count, fps, width, height, files=None,
                 movie=None, budget_mb=DEFAULT_CACHE_MB,
                 decode_width=DEFAULT_DECODE_WIDTH, mode=CACHE_LOOKAHEAD,
                 workers=4, missing_policy='black', parent=None, source_stride=1):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.frame_count = max(1, int(frame_count))
        self.fps = max(0.001, float(fps))
        self.source_stride = max(1, int(source_stride))
        self.files = list(files or [])       # one path (or None: hole) per frame
        self.missing_policy = missing_policy
        self.movie = movie
        self.size = decode_size(width, height, int(decode_width))
        self.decode_threads = 4 if max(int(width), int(height)) >= 2560 else 2
        self.frame_bytes = self.size[0] * self.size[1] * 4
        self.budget = max(64, int(budget_mb)) * 1024 * 1024
        self.mode = mode if mode in CACHE_MODES else CACHE_LOOKAHEAD
        self._frames = {}
        self._condition = threading.Condition()
        self._generation = 0
        self._decoder = None
        self._movie_workers = set()
        self._pool = set()
        self._queue = []
        self._inflight = set()
        self._wanted = set()
        self._failed_frame = None
        self._active = True
        self._published = None
        self._workers = max(1, int(workers))
        self._playhead, self._direction = 0, 1
        self._low, self._high = 0, self.frame_count - 1
        self._loop = True
        self._closed = False
        self._pending = []
        self._streaming = False
        self._scrubbing = False
        self._scrub_final = False
        self._scrub_sample = None
        self._last_decoder_start = 0.0
        self._seek_timer = QtCore.QTimer(self)
        self._seek_timer.setSingleShot(True)
        self._seek_timer.timeout.connect(self._schedule)
        self._delivery_queued = False
        self._retire_timer = None
        self._disposed = False

    # -- public ----------------------------------------------------------
    @property
    def capacity(self):
        return max(1, self.budget // max(1, self.frame_bytes))

    def get(self, frame):
        return self._frames.get(int(frame))

    def has(self, frame):
        return int(frame) in self._frames

    def cached_ranges(self):
        return contiguous_ranges(self._frames)

    def set_mode(self, mode):
        new_mode = mode if mode in CACHE_MODES else CACHE_LOOKAHEAD
        if new_mode != self.mode:
            self._stop_decoder()
            self.mode = new_mode
        self._schedule()

    def set_range(self, low, high, loop=True):
        self._low = max(0, min(int(low), self.frame_count - 1))
        self._high = max(self._low, min(int(high), self.frame_count - 1))
        self._loop = bool(loop)
        self._schedule()

    def focus(self, frame, direction=1):
        """Tell the cache where the playhead is and which way it moves."""
        self._streaming = False
        self._scrubbing = self._scrub_final = False
        self._seek_timer.stop()
        self._set_focus(frame, direction)

    def follow(self, frame, direction):
        """Playback ticks can let a nearby sequential decoder catch up."""
        self._streaming = True
        self._scrubbing = self._scrub_final = False
        self._seek_timer.stop()
        self._set_focus(frame, direction)

    def scrub_focus(self, frame, direction, final=False):
        self._streaming = False
        # A fresh pointer press should not inherit the previous drag's delay.
        if not self._scrubbing or self._scrub_final:
            self._last_decoder_start = 0.0
        self._scrubbing = True
        self._scrub_final = bool(final)
        if final:
            self._seek_timer.stop()
        self._set_focus(frame, direction)

    def _set_focus(self, frame, direction):
        frame = max(0, min(int(frame), self.frame_count - 1))
        self._playhead = frame
        self._direction = -1 if direction < 0 else 1
        self._schedule()

    def resume_exact(self, frame, direction):
        self._active = True
        self.focus(frame, direction)

    def set_active(self, active):
        if bool(active) != self._active:
            self._active = bool(active)
            self._schedule()

    def focus_range(self, frame, direction, low, high):
        """Update a composite member atomically; avoid launching at old marks."""
        self._active = True
        self._low, self._high, self._loop = low, high, False
        self.focus(frame, direction)

    def shutdown(self):
        with self._condition:
            self._closed = True
            self._generation += 1
            self._queue = []
            self._pending = []
            self._scrub_sample = None
            self._delivery_queued = False
            self._condition.notify_all()
        QtCore.QCoreApplication.removePostedEvents(self, int(_DELIVERY_TYPE))
        self._seek_timer.stop()
        self._stop_decoder()
        self._frames.clear()

    def dispose(self):
        """Close now; delete the Qt object only after its workers unwind."""
        if self._disposed:
            return
        self._disposed = True
        self.shutdown()
        if self._workers_done():
            self.deleteLater()
            return
        app = QtCore.QCoreApplication.instance()
        if app is not None:
            # Keep draining caches alive past a panel's deferred deletion.
            self.setParent(app)
        self._retire_timer = QtCore.QTimer(self)
        self._retire_timer.timeout.connect(self._retire_if_idle)
        self._retire_timer.start(12)

    def _workers_done(self):
        with self._condition:
            return not self._movie_workers and not self._pool

    @Slot()
    def _retire_if_idle(self):
        if self._workers_done():
            self._retire_timer.stop()
            self.deleteLater()

    def event(self, event):
        if event.type() == _DELIVERY_TYPE:
            self._flush_delivered()
            return True
        return super().event(event)

    def wanted(self, *, prefetch_only=False):
        if not self._active:
            return []
        return planned_frames(self._playhead, self._direction, self._low,
                              self._high, self.frame_count, self.fps,
                              self.capacity, self.mode, self._loop,
                              prefetch_only=prefetch_only, scrub=self._scrubbing)

    def _publish(self, wanted):
        # Report only resident decoded frames. A wrapped target is not one
        # giant (start, end) range across the timeline.
        target = contiguous_ranges(wanted)
        state = (self.cached_ranges(), target[0] if len(target) == 1 else None)
        if not self._closed and state != self._published:
            self._published = state
            self.changed.emit(*state)

    def _schedule(self):
        if self._closed:
            return
        wanted = self.wanted()
        keep = set(wanted)
        with self._condition:
            self._wanted = keep
            staged = {f for g, f, _ in self._pending if g == self._generation}
        for frame in self._frames.keys() - keep:
            del self._frames[frame]
        missing = [f for f in self.wanted(prefetch_only=True)
                   if f not in self._frames and f not in staged]
        if self.movie:
            self._schedule_movie(missing)
        else:
            self._schedule_files(missing)
        self._publish(wanted)

    def _schedule_movie(self, missing):
        decoder = self._decoder
        if not self._active:
            self._stop_decoder()
            return
        if not missing:
            # Keep the process parked without reading discarded frames after
            # the artist narrows the marks or reduces the active window.
            if decoder is not None:
                with self._condition:
                    if decoder.position not in self._wanted:
                        decoder.ceiling = min(decoder.ceiling, decoder.position - 1)
            return
        # The movie worker may have staged more frames since _schedule
        # took its snapshot. Do not restart FFmpeg for one of those frames.
        with self._condition:
            staged = {f for g, f, _ in self._pending if g == self._generation}
            first = next((f for f in missing if f not in staged), None)
        if first is None:
            return
        if self._failed_frame is not None:
            if first == self._failed_frame:
                return  # No endless FFmpeg respawn on a truncated file.
            self._failed_frame = None
        if decoder is not None and not decoder.stopped:
            reuse_distance = (max(8, int(self.fps * .75)) if self._scrubbing else
                              max(6, int(self.fps * .35)) if self._streaming else 2)
            if (decoder.position <= first <= decoder.end and
                    (first - decoder.position <= reuse_distance or
                     (self._direction < 0 and not self._scrubbing))):
                if first > decoder.ceiling:
                    ceiling = first
                    while ceiling + 1 in self._wanted and ceiling < decoder.end:
                        ceiling += 1
                    with self._condition:
                        decoder.ceiling = ceiling
                        self._condition.notify_all()
                return
            if self._scrubbing and not self._scrub_final:
                # Give a cold decoder a chance to produce a real sample;
                # otherwise every mouse move aborts FFmpeg during startup.
                interval = (SCRUB_FIRST_SAMPLE_SECONDS
                            if decoder.position == decoder.start_frame
                            else SCRUB_RESTART_SECONDS)
                remaining = interval - (time.monotonic() - self._last_decoder_start)
                if remaining > 0:
                    if not self._seek_timer.isActive():
                        self._seek_timer.start(max(1, int(remaining * 1000) + 1))
                    return
            self._stop_decoder()
        # A jump to a reverse frame needs that exact frame immediately. Once
        # visible, fill a short reverse block using one forward decoder.
        start, end = first, first
        if self.mode != CACHE_OFF and self._direction < 0:
            if self._playhead in self._frames:
                # Long-GOP 4K cannot afford an input seek every twelve
                # frames. Amortise it over a larger bounded reverse block.
                limit = min(48, max(12, int(self.fps * .75)), max(2, self.capacity // 2))
                while (start - 1 in self._wanted and start - 1 not in self._frames
                       and first - start < limit - 1):
                    start -= 1
        elif self.mode != CACHE_OFF:
            end_limit = self._high if self._low <= first <= self._high else self.frame_count - 1
            while end + 1 in self._wanted and end < end_limit:
                end += 1
        ceiling = end
        # For forward playback, keep FFmpeg attached and parked after the
        # wanted interval; new frames extend the same stream as the head moves.
        if self.mode != CACHE_OFF and self._direction > 0:
            end = end_limit
        threads = self.decode_threads
        if self._scrubbing and self._scrub_final and threads >= 4:
            # Measured 4K long-GOP seeks benefit from two extra threads on
            # roomy hosts. The steady playback decoder remains unchanged.
            threads = min(6, max(threads, (os.cpu_count() or threads) - 2))
        self._generation += 1
        self._decoder = _MovieDecoder(self, self.ffmpeg, self.movie, self.fps,
                                      start, end, self.size, self._generation, ceiling, threads,
                                      source_stride=self.source_stride)
        self._last_decoder_start = time.monotonic()
        with self._condition:
            self._movie_workers.add(self._decoder)
        self._decoder.start()

    def _movie_slot(self, decoder):
        with self._condition:
            self._condition.wait_for(lambda: self._closed or decoder.stopped or
                (decoder.position <= decoder.ceiling and len(self._pending) < PENDING_FRAMES))
            return not self._closed and not decoder.stopped

    def _schedule_files(self, missing):
        pending_workers = []
        with self._condition:
            self._queue = [f for f in missing
                           if f < len(self.files) and f not in self._inflight]
            slots = min(len(self._queue), self._workers - len(self._pool))
            for _ in range(slots):
                worker = threading.Thread(target=self._file_worker,
                                          args=(self._generation,),
                                          name='FrameReviewerImageDecode', daemon=True)
                self._pool.add(worker)
                pending_workers.append(worker)
        for worker in pending_workers:
            worker.start()

    def _file_worker(self, generation):
        try:
            self._read_queued_files(generation)
        finally:
            with self._condition:
                self._pool.discard(threading.current_thread())
                if self._queue:
                    self._queue_delivery_locked()

    def _read_queued_files(self, generation):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or not self._queue or
                                          len(self._pending) < PENDING_FRAMES)
                if self._closed or generation != self._generation or not self._queue:
                    return
                frame = self._queue.pop(0)
                self._inflight.add(frame)
            try:
                path = self.files[frame]
                if path is None:
                    image = placeholder_image(self.missing_policy, self.size)
                else:
                    image = read_image(path, self.size, self.ffmpeg)
                    if image.isNull():
                        image = self._unreadable(frame)
            except (RuntimeError, ValueError, OSError):
                image = self._unreadable(frame)
            with self._condition:
                # Remove inflight atomically with publication, so scheduling
                # cannot enqueue a second read for this frame.
                self._inflight.discard(frame)
                if not self._closed and frame in self._wanted:
                    self._pending.append((generation, frame, image))
                    self._queue_delivery_locked()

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
            self._generation += 1

    # -- worker callbacks (any thread) -----------------------------------
    def _queue_delivery_locked(self):
        # One queued Qt wake per burst. Idle/paused caches do not wake Maya
        # on a timer, and decoding never paints from its worker thread.
        if not self._closed and not self._delivery_queued:
            self._delivery_queued = True
            QtCore.QCoreApplication.postEvent(self, QtCore.QEvent(_DELIVERY_TYPE))

    def _movie_exited(self, generation):
        with self._condition:
            self._movie_workers.discard(threading.current_thread())
            if generation == self._generation:
                self._queue_delivery_locked()

    def _deliver_movie(self, decoder, image):
        with self._condition:
            frame = decoder.position
            if (not self._closed and decoder.generation == self._generation and
                    not decoder.stopped):
                if frame in self._wanted:
                    self._pending.append((decoder.generation, frame, image))
                    self._queue_delivery_locked()
                if self._scrubbing and not self._scrub_final:
                    # Keep only the nearest sample since the last GUI tick.
                    # It never contributes to the exact-frame cache bar.
                    sample = self._scrub_sample
                    if (sample is None or sample[0] != decoder.generation or
                            abs(frame - self._playhead) <= abs(sample[1] - self._playhead)):
                        self._scrub_sample = (decoder.generation, frame, image)
                        self._queue_delivery_locked()
            decoder.position += 1

    def _decoder_failed(self, generation, message):
        with self._condition:
            if not self._closed and generation == self._generation:
                self._pending.append((generation, None, message))
                self._queue_delivery_locked()

    def _flush_delivered(self):
        with self._condition:
            self._delivery_queued = False
            if self._closed:
                return
            pending, self._pending = self._pending, []
            sample, self._scrub_sample = self._scrub_sample, None
            self._condition.notify_all()
        decoder_done = self._decoder is not None and self._decoder.stopped
        if decoder_done:
            self._decoder = None
        if not pending and not decoder_done and sample is None:
            # A sequence worker can finish just as a new focus is scheduled.
            # Retry any still-queued work after its thread has exited.
            if self._queue:
                self._schedule()
            return
        ready = []
        failures = []
        for generation, frame, image in pending:
            if self._closed or generation != self._generation:
                continue
            if frame is None:
                failures.append(image)
            elif frame in self._wanted:
                self._frames[frame] = image
                ready.append(frame)
        if failures:
            self._failed_frame = next((f for f in self.wanted(prefetch_only=True)
                                       if f not in self._frames), None)
            self.failed.emit(failures[-1])
        for frame in ready:
            if not self._closed and frame in self._frames:
                self.frameReady.emit(frame)
        if (sample is not None and not self._closed and self._scrubbing and
                not self._scrub_final and sample[0] == self._generation):
            self.scrubSample.emit(sample[1], sample[2])
        self._schedule()
