"""Small, disk-backed navigation pictures; never a source of review pixels."""
import os
import subprocess
import tempfile
import threading

from ..media.ffmpeg import media_environment, _no_window_kwargs

MAX_BYTES = 48 * 1024 * 1024
MAX_SAMPLES = 6000
PREVIEW_SIDE = 480
WORKER_SECONDS = 35
JPEG_END = b'\xff\xd9'


class ScrubIndex(object):
    """Progressively publish independently decodable JPEGs in display order.

    Only the byte offsets live in RAM. The file is local, ephemeral, and never
    used for presentation receipts, review annotations or export.
    """

    def __init__(self, ffmpeg, info):
        self.ffmpeg, self.path = ffmpeg, info.path
        self.count = max(1, info.frame_count)
        self.preview_side = 720 if max(info.width, info.height) >= 2560 else PREVIEW_SIDE
        self._signature = self._source_signature(info.path)
        self.stride = max(1, (self.count + MAX_SAMPLES - 1) // MAX_SAMPLES)
        self._file = None
        self._lock = threading.Lock()
        self._entries = []
        self._written = 0
        self._proc = None
        self._started = False
        self._finished = False
        self._closed = False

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

    def is_frame_complete(self):
        with self._lock:
            return self.stride == 1 and len(self._entries) == self.count and not self._closed

    def start(self):
        with self._lock:
            if self._closed or self._started:
                return
            try:
                self._file = tempfile.TemporaryFile(mode='w+b', buffering=0)
            except OSError:
                self._started = self._finished = True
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

    def _build(self):
        vf = 'scale={0}:{0}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=fast_bilinear'.format(self.preview_side)
        if self.stride > 1:
            vf = 'select=not(mod(n\\,{})),'.format(self.stride) + vf
        args = [self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
                '-threads', '2' if self.preview_side > PREVIEW_SIDE else '1',
                '-filter_threads', '1', '-i', self.path,
                '-map', '0:v:0', '-map_metadata', '-1', '-an', '-vsync', '0',
                '-vf', vf, '-threads', '1', '-c:v', 'mjpeg', '-q:v', '8',
                '-pix_fmt', 'yuvj420p', '-frames:v',
                str((self.count + self.stride - 1) // self.stride),
                '-f', 'image2pipe', 'pipe:1']
        if os.name == 'posix' and os.path.isfile('/usr/bin/nice'):
            args[:0] = ['/usr/bin/nice', '-n', '12']
        kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                      env=media_environment())
        kwargs.update(_no_window_kwargs())
        if os.name == 'nt':
            kwargs['creationflags'] = (kwargs.get('creationflags', 0) |
                                       subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        proc, timer = None, None
        try:
            proc = subprocess.Popen(args, **kwargs)
            with self._lock:
                if self._closed:
                    return
                self._proc = proc
            timer = threading.Timer(WORKER_SECONDS, self._stop_process, args=(proc,))
            timer.daemon = True
            timer.start()
            buffer = b''
            while not self._closed:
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

    @staticmethod
    def _stop_process(proc):
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def close(self):
        with self._lock:
            self._closed = True
            if self._proc is not None:
                self._stop_process(self._proc)
            if self._file is not None:
                self._file.close()
                self._file = None
            self._entries.clear()
