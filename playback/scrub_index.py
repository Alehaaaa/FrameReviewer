"""Small, disk-backed navigation pictures; never a source of review pixels."""
import os
import re
import subprocess
import tempfile
import threading
import time

from ..core.scratch import ScratchDirectory
from ..media.ffmpeg import media_environment, _no_window_kwargs

MAX_BYTES = 48 * 1024 * 1024
MAX_SAMPLES = 6000
PREVIEW_SIDE = 480
WORKER_SECONDS = 35
ANCHOR_SAMPLES = 128
ANCHOR_BYTES = 2 * 1024 * 1024
ANCHOR_WORKER_SECONDS = 1.0
ANCHOR_MAX_DISTANCE_SECONDS = 1.0
SOURCE_PRIORITY_SECONDS = .30
JPEG_END = b'\xff\xd9'
KEYFRAME_TIMEOUT = .40
KEYFRAME_PTS = re.compile(rb'\bpts_time:([+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?)', re.I)


class ScrubIndex(object):
    """Progressively publish independently decodable JPEGs in display order.

    Full-index JPEGs live in a temporary local file; a small set of early
    keyframes lives in memory. Neither supplies annotations or export.
    """

    def __init__(self, ffmpeg, info):
        self.ffmpeg, self.path = ffmpeg, info.path
        self.count = max(1, info.frame_count)
        self._high_res = max(info.width, info.height) >= 2560
        self.fps = float(info.fps)
        self.stride = max(1, (self.count + MAX_SAMPLES - 1) // MAX_SAMPLES)
        samples = (self.count + self.stride - 1) // self.stride
        # Fit more timeline positions into the same on-disk budget instead
        # of building a crisp index for only the first half of a long clip.
        side = 720 if self._high_res else PREVIEW_SIDE
        self.preview_side = max(320, min(side, int(side * (2700 / samples) ** .5)))
        self.jpeg_quality = 10 if samples > 2700 else 8
        self._use_anchors = (self._high_res and 0 < self.fps and
                             self.count <= self.fps * 120)
        self._anchors = {}
        self._signature = self._source_signature(info.path)
        self._file = None
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._defer_until = 0.0
        self._entries = []
        self._written = 0
        self._proc = None
        self._started = False
        self._finished = False
        self._closed = False
        self._jump_pending = self._jump_sample = self._jump_proc = None
        self._jump_epoch = 0
        self._jump_running = False

    @staticmethod
    def _source_signature(path):
        try:
            st = os.stat(path)
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            return None

    def matches(self, info):
        return (self.path == info.path and self.count == info.frame_count
                and self._signature is not None
                and self._signature == self._source_signature(info.path))

    @property
    def has_early_pass(self):
        return self._use_anchors

    def is_frame_complete(self):
        with self._lock:
            return self.stride == 1 and len(self._entries) == self.count and not self._closed

    def start(self):
        with self._lock:
            if self._closed or self._started:
                return
            self._started = True
        threading.Thread(target=self._build, name='FrameReviewerScrubIndex',
                         daemon=True).start()

    def status(self):
        with self._lock:
            return len(self._entries), self._finished

    def read(self, frame, previous=None):
        target = max(0, min(self.count - 1, frame))
        ordinal = (target + self.stride // 2) // self.stride
        ordinal = min(ordinal, (self.count - 1) // self.stride)
        sample_frame = ordinal * self.stride
        if sample_frame == previous:
            return None
        with self._lock:
            if self._closed or ordinal >= len(self._entries):
                return None
            try:
                offset, size = self._entries[ordinal]
                self._file.seek(offset)
                data = self._file.read(size)
            except OSError:
                return None
        return (sample_frame, data) if len(data) == size else None

    def read_near(self, frame, previous=None,
                  anchor_distance_seconds=ANCHOR_MAX_DISTANCE_SECONDS):
        """For navigation feedback. Sparse samples never count as a full index."""
        dense = self.read(frame)
        if dense is not None and dense[0] == frame:
            return dense if frame != previous else None
        with self._lock:
            if self._closed:
                return None
            if self._anchors:
                nearest = min(self._anchors, key=lambda anchor: abs(anchor - frame))
                distance = abs(nearest - frame)
                if (distance <= self.fps * anchor_distance_seconds and
                        (dense is None or distance < abs(dense[0] - frame))):
                    dense = (nearest, self._anchors[nearest])
        return dense if dense is not None and dense[0] != previous else None

    def request_keyframe(self, target):
        """One latest-only, low-priority probe while the index is cold."""
        with self._lock:
            if self._closed or not self._high_res:
                return
            self._jump_epoch += 1
            self._jump_pending = self._jump_epoch, target
            self._jump_sample = None
            if self._jump_proc is not None:
                self._stop_process(self._jump_proc)
            if self._jump_running:
                return
            self._jump_running = True
        threading.Thread(target=self._jump_worker, name='FrameReviewerJumpPreview',
                         daemon=True).start()

    def cancel_keyframe(self):
        with self._lock:
            self._cancel_keyframe_locked()

    def _cancel_keyframe_locked(self):
        self._jump_epoch += 1
        self._jump_pending = self._jump_sample = None
        if self._jump_proc is not None:
            self._stop_process(self._jump_proc)

    def jump_sample(self, target):
        with self._lock:
            sample = self._jump_sample
            if sample is not None and sample[0] == target:
                return sample[1:]
        return None

    def _jump_worker(self):
        while True:
            with self._lock:
                if self._closed or self._jump_pending is None:
                    self._jump_running = False
                    return
                epoch, target = self._jump_pending
                self._jump_pending = None
            try:
                result = self._seek_keyframe(epoch, target)
            except (OSError, ValueError, subprocess.SubprocessError):
                result = None
            with self._lock:
                if result and not self._closed and epoch == self._jump_epoch:
                    self._jump_sample = (target,) + result

    def _seek_keyframe(self, epoch, target):
        # Non-accurate seek reads the preceding keyframe only. Keep its PTS;
        # that picture must never be labelled as the requested frame.
        args = [self.ffmpeg, '-hide_banner', '-loglevel', 'info', '-nostdin',
                '-copyts', '-start_at_zero', '-noaccurate_seek',
                '-ss', '{:.6f}'.format(target / self.fps), '-threads', '1',
                '-skip_frame', 'nokey', '-i', self.path, '-map', '0:v:0',
                '-an', '-filter_threads', '1', '-vf', self._scale(PREVIEW_SIDE) + ',showinfo',
                '-frames:v', '1', '-threads:v', '1', '-c:v', 'mjpeg',
                '-f', 'image2pipe', 'pipe:1']
        with self._lock:
            if self._closed or epoch != self._jump_epoch:
                return None
            proc = subprocess.Popen(self._background_command(args),
                                    **self._worker_options(subprocess.PIPE, subprocess.PIPE))
            self._jump_proc = proc
        try:
            try:
                output, err = proc.communicate(timeout=KEYFRAME_TIMEOUT)
            except subprocess.TimeoutExpired:
                self._stop_process(proc)
                proc.communicate()
                return None
            timestamp = KEYFRAME_PTS.search(err)
            if (proc.returncode or not timestamp or len(output) > 256 * 1024
                    or not output.startswith(b'\xff\xd8') or not output.endswith(JPEG_END)):
                return None
            seconds = float(timestamp.group(1))
            if not 0 <= seconds < self.count / self.fps:
                return None
            frame = round(seconds * self.fps)
            if 0 <= frame < self.count and abs(frame - target) <= 2 * self.fps:
                return frame, output
        finally:
            with self._lock:
                if self._jump_proc is proc:
                    self._jump_proc = None
        return None

    def defer_dense_decode(self):
        """Give an exact seek priority without throwing away preview frames."""
        if not self._high_res:
            return
        with self._lock:
            if not self._finished and not self._closed:
                self._defer_until = time.monotonic() + SOURCE_PRIORITY_SECONDS

    def _wait_for_dense_slot(self):
        with self._wake:
            while not self._closed:
                remaining = self._defer_until - time.monotonic()
                if remaining <= 0:
                    return True
                self._wake.wait(remaining)
            return False

    def _append(self, data):
        with self._lock:
            if (self._closed or len(self._entries) >= MAX_SAMPLES or
                    self._written + len(data) > MAX_BYTES):
                return False
            self._file.seek(self._written)
            count = self._file.write(data)
            if count != len(data):
                return False
            self._entries.append((self._written, count))
            self._written += count
        return True

    @staticmethod
    def _scale(side):
        return 'scale={0}:{0}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=fast_bilinear'.format(side)

    def _extract_anchors(self):
        # A seekable, short review movie yields keyframes across the whole
        # clip far sooner than a sequential decode. FFmpeg names each JPEG
        # with its presentation timestamp, not its ordinal in the sparse pass.
        scratch = ScratchDirectory('anchors')
        with scratch as folder:
            args = [self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
                    '-threads', '2', '-skip_frame', 'nokey', '-filter_threads', '1',
                    '-i', self.path, '-map', '0:v:0', '-an', '-vsync', '0',
                    '-vf', self._scale(PREVIEW_SIDE), '-threads', '1', '-c:v', 'mjpeg',
                    '-pix_fmt', 'yuvj420p', '-q:v', '8', '-frames:v', str(ANCHOR_SAMPLES),
                    '-enc_time_base', '1:1000', '-f', 'image2', '-frame_pts', '1',
                    '-atomic_writing', '1', os.path.join(folder, '%d.jpg')]
            proc = self._launch(args, subprocess.DEVNULL, lease_fd=scratch.lease_fd)
            if proc is None:
                return
            seen, size = set(), 0

            def publish_anchors():
                nonlocal size
                samples = {}
                for name in os.listdir(folder):
                    try:
                        stem, ext = os.path.splitext(name)
                        frame = round(int(stem) * self.fps / 1000)
                        if ext != '.jpg' or not 0 <= frame < self.count or name in seen:
                            continue
                        # Image2 publishes via rename, never read an incomplete JPEG.
                        seen.add(name)
                        with open(os.path.join(folder, name), 'rb') as thumb:
                            data = thumb.read(256 * 1024)
                        if (not data.startswith(b'\xff\xd8') or not data.endswith(JPEG_END)
                                or size + len(data) > ANCHOR_BYTES):
                            continue
                        samples[frame] = data
                        size += len(data)
                    except (OSError, ValueError):
                        continue
                if samples:
                    with self._lock:
                        if not self._closed:
                            self._anchors.update(samples)

            try:
                deadline = time.monotonic() + ANCHOR_WORKER_SECONDS
                while proc.poll() is None and time.monotonic() < deadline:
                    publish_anchors()
                    time.sleep(.025)
                if proc.poll() is None:
                    self._stop_process(proc)
                    proc.wait(timeout=2)
                publish_anchors()
            finally:
                with self._lock:
                    self._proc = None

    @staticmethod
    def _background_command(args):
        if os.name == 'posix' and os.path.isfile('/usr/bin/nice'):
            return ['/usr/bin/nice', '-n', '12'] + args
        return args

    @staticmethod
    def _worker_options(stdout, stderr=subprocess.DEVNULL):
        kwargs = dict(stdout=stdout, stderr=stderr, env=media_environment())
        kwargs.update(_no_window_kwargs())
        if os.name == 'nt':
            kwargs['creationflags'] = (kwargs.get('creationflags', 0) |
                                       subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        return kwargs

    def _launch(self, args, stdout, lease_fd=None):
        options = self._worker_options(stdout)
        if os.name == 'posix' and lease_fd is not None:
            options['pass_fds'] = (lease_fd,)
        with self._lock:
            if self._closed:
                return None
            self._proc = subprocess.Popen(self._background_command(args), **options)
            return self._proc

    def _build(self):
        if self._use_anchors:
            try:
                self._extract_anchors()
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # The full preview index does not depend on keyframe support.
        try:
            stream = tempfile.TemporaryFile(mode='w+b', buffering=0)
        except OSError:
            with self._lock:
                self._finished = True
            return
        with self._lock:
            if self._closed:
                stream.close()
                self._finished = True
                return
            self._file = stream
        vf = self._scale(self.preview_side)
        if self.stride > 1:
            vf = 'select=not(mod(n\\,{})),'.format(self.stride) + vf
        threads = 1
        if self._high_res:
            threads = min(4, max(2, (os.cpu_count() or 2) // 2))
        args = [self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
                '-threads', str(threads),
                '-filter_threads', '1', '-i', self.path,
                '-map', '0:v:0', '-map_metadata', '-1', '-an', '-vsync', '0',
                '-vf', vf, '-threads', '1', '-c:v', 'mjpeg', '-q:v', str(self.jpeg_quality),
                '-pix_fmt', 'yuvj420p', '-frames:v',
                str((self.count + self.stride - 1) // self.stride),
                '-f', 'image2pipe', 'pipe:1']
        proc, timer = None, None
        try:
            proc = self._launch(args, subprocess.PIPE)
            if proc is None:
                return
            timer = threading.Timer(WORKER_SECONDS, self._stop_process, args=(proc,))
            timer.daemon = True
            timer.start()
            buffer = b''
            # A paused pipe quickly fills and back-pressures FFmpeg; the
            # foreground seek gets the cores while existing previews stay live.
            while self._wait_for_dense_slot():
                part = proc.stdout.read1(65536)
                if not part:
                    break
                buffer += part
                while True:
                    end = buffer.find(JPEG_END)
                    if end < 0:
                        if len(buffer) > 1024 * 1024:
                            return
                        break
                    end += len(JPEG_END)
                    jpeg, buffer = buffer[:end], buffer[end:]
                    if not jpeg.startswith(b'\xff\xd8') or not self._append(jpeg):
                        return
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # The normal decoder remains the fallback.
        finally:
            if timer is not None:
                timer.cancel()
            if proc is not None:
                self._stop_process(proc)
                try:
                    proc.wait(timeout=2)
                except subprocess.SubprocessError:
                    pass
                proc.stdout.close()
            with self._lock:
                self._proc = None
                self._finished = True
                if self.stride == 1 and len(self._entries) == self.count:
                    self._anchors.clear()

    @staticmethod
    def _stop_process(proc):
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def close(self):
        with self._wake:
            self._closed = True
            self._cancel_keyframe_locked()
            self._wake.notify_all()
            if self._proc is not None:
                self._stop_process(self._proc)
            if self._file is not None:
                self._file.close()
                self._file = None
            self._entries.clear()
            self._anchors.clear()
