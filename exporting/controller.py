# -*- coding: utf-8 -*-
"""Export dialog and the FFmpeg export job.

Plain exports run one FFmpeg filter chain: trim the selected source frames,
flip/crop/scale/burn-in, retime by the playback speed and resample to the
export rate (the original VideoCropper model). Tracked crops and burn-ins
are decoded once, processed in memory, and streamed directly to FFmpeg
with the same timing. Playlist compositions are
rendered frame by frame through ``frame_renderer``.
"""
from __future__ import absolute_import

import os
import subprocess
import tempfile
from bisect import bisect_left
from contextlib import contextmanager
from threading import Lock
from fractions import Fraction

from ..core.qtcompat import QtCore, QtGui, QtWidgets, Signal
from ..media.ffmpeg import _no_window_kwargs, media_environment
from ..core import utils
from ..core.scratch import ScratchDirectory, sweep_scratch
from ..viewer import tracking
from .. import style
from .spec import (ExportSpec, verify_output, output_frame_count, sequence_files,
                   sequence_output_pattern)
from . import burnin

from .destination import existing_parent


class ExportOptionsDialog(QtWidgets.QDialog):
    def __init__(self, parent, input_path, default_dir):
        QtWidgets.QDialog.__init__(self, parent)
        self.image_extension = '.jpg'
        self._default_dir = default_dir
        self._overwrite_conflicts = ()
        self._approved_overwrites = ()
        self.setWindowTitle('Export Media')
        self.setMinimumWidth(540)
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(8)

        root.addWidget(QtWidgets.QLabel('Output name'))
        self.name_le = QtWidgets.QLineEdit(utils.name_from_path(input_path))
        root.addWidget(self.name_le)

        modes = QtWidgets.QHBoxLayout()
        self.video_cb = QtWidgets.QCheckBox('Video .mp4')
        self.sequence_cb = QtWidgets.QCheckBox('Image sequence .jpg')
        self.video_cb.setChecked(True)
        modes.addWidget(self.video_cb)
        modes.addWidget(self.sequence_cb)
        modes.addStretch()
        root.addLayout(modes)

        root.addWidget(QtWidgets.QLabel('Export directory'))
        directory = QtWidgets.QHBoxLayout()
        self.dir_le = QtWidgets.QLineEdit(default_dir)
        self.dir_le.setReadOnly(True)
        self.dir_le.setToolTip(default_dir)
        self.dir_le.setAccessibleName('Export directory')
        self.dir_btn = QtWidgets.QPushButton('Choose…')
        directory.addWidget(self.dir_le, 1)
        directory.addWidget(self.dir_btn)
        root.addLayout(directory)

        self.warning = QtWidgets.QLabel()
        self.warning.setWordWrap(True)
        self.warning.setTextFormat(QtCore.Qt.PlainText)
        self.warning.setStyleSheet('color:%s;' % style.WARNING)
        self.warning.hide()
        root.addWidget(self.warning)
        self.overwrite_cb = QtWidgets.QCheckBox('Overwrite existing selected outputs')
        self.overwrite_cb.hide()
        root.addWidget(self.overwrite_cb)

        actions = QtWidgets.QHBoxLayout()
        actions.addStretch()
        cancel = QtWidgets.QPushButton('Cancel')
        self.export_btn = QtWidgets.QPushButton('Export')
        actions.addWidget(cancel)
        actions.addWidget(self.export_btn)
        root.addLayout(actions)

        self.name_le.textChanged.connect(self._refresh)
        self.video_cb.toggled.connect(self._refresh)
        self.sequence_cb.toggled.connect(self._refresh)
        self.overwrite_cb.toggled.connect(self._refresh)
        self.dir_btn.clicked.connect(self._choose_dir)
        cancel.clicked.connect(self.reject)
        self.export_btn.setDefault(True)
        self.export_btn.clicked.connect(self._accept_checked)
        self._refresh()

    def name(self):
        return self.name_le.text().strip()

    def directory(self):
        return self.dir_le.text()

    def paths(self):
        directory, name = self.directory(), self.name()
        result = []
        if self.video_cb.isChecked():
            result.append(os.path.join(directory, name + '.mp4'))
        if self.sequence_cb.isChecked():
            result.append(os.path.join(directory, name,
                                       name + '.####' + self.image_extension))
        return result

    def conflicts(self):
        directory, name = self.directory(), self.name()
        found = []
        if not utils.valid_name(name) or not os.path.isdir(directory):
            return found
        if self.video_cb.isChecked():
            path = os.path.join(directory, name + '.mp4')
            if os.path.lexists(path):
                found.append(path)
        if self.sequence_cb.isChecked():
            path = os.path.join(directory, name)
            if os.path.lexists(path):
                found.append(path)
        return found

    def _choose_dir(self):
        start = existing_parent(self.directory()) or os.path.expanduser('~')
        path = QtWidgets.QFileDialog.getExistingDirectory(self, 'Export directory', start)
        if path:
            self.dir_le.setText(path)
            self.dir_le.setToolTip(path)
            self._refresh()

    def _refresh(self, *args):
        directory = self.directory()
        # The project folder may not exist yet. The export worker creates
        # it only after the user accepts, just as it does for sequences.
        ancestor = existing_parent(directory)
        can_use = (os.path.isdir(directory) and os.access(directory, os.W_OK)) or (
            directory == self._default_dir and bool(ancestor) and os.access(ancestor, os.W_OK))
        valid = (utils.valid_name(self.name()) and can_use
                 and (self.video_cb.isChecked() or self.sequence_cb.isChecked()))
        conflicts = tuple(self.conflicts()) if valid else ()
        if not valid:
            message = 'Enter a valid name, a writable folder, and select at least one output.'
        elif conflicts:
            message = 'Existing output will be replaced:\n' + '\n'.join(conflicts)
        else:
            message = ''
        self.warning.setText(message)
        self.warning.setVisible(bool(message))
        if conflicts != self._overwrite_conflicts:
            self.overwrite_cb.blockSignals(True)
            self.overwrite_cb.setChecked(False)
            self.overwrite_cb.blockSignals(False)
            self._overwrite_conflicts = conflicts
        self.overwrite_cb.setVisible(bool(conflicts))
        self.export_btn.setEnabled(bool(valid and (not conflicts or self.overwrite_cb.isChecked())))

    def approved_overwrites(self):
        return self._approved_overwrites

    def _accept_checked(self):
        self._refresh()
        if self.export_btn.isEnabled():
            approved = set(self._overwrite_conflicts)
            self._approved_overwrites = tuple(
                path for path in self.paths()
                if path in approved or (path.endswith(self.image_extension)
                                        and os.path.dirname(path) in approved))
            self.accept()


class ExportJob(QtCore.QThread):
    progress = Signal(int)
    result = Signal()
    error = Signal(str)

    def __init__(self, ffmpeg, source, seq_files, width, height, context,
                 frame_renderer=None, parent=None):
        QtCore.QThread.__init__(self, parent)
        self.ffmpeg = ffmpeg
        self.source = source
        self.seq_files = list(seq_files or [])
        self.width, self.height = int(width), int(height)
        self.spec = ExportSpec.from_context(context, source_path=source)
        self.ctx = self.spec.to_context()
        self.ctx.setdefault('crop', None)
        self.ctx.setdefault('flip_h', False)
        self.ctx.setdefault('flip_v', False)
        self.frame_renderer = frame_renderer
        self._processes = set()
        self._process_lock = Lock()
        self._input_temp = None
        self._stage_scratch = None
        self._track_keys = {}
        for name in ('centers', 'tracking_quads'):
            values = self.ctx.get(name) or {}
            self._track_keys[name] = (sorted(values), {key: i for i, key in enumerate(values)})

    def stop_now(self):
        with self._process_lock:
            for proc in self._processes:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass

    @contextmanager
    def _process(self, args, **kwargs):
        kwargs.update(_no_window_kwargs())
        kwargs.setdefault('env', media_environment())
        if os.name == 'posix':
            # FFmpeg inherits the leases so a Maya crash cannot make in-use
            # scratch appear unlocked while its encoder still lives.
            owned = (self._input_temp, self._stage_scratch)
            kwargs['pass_fds'] = tuple(lease.lease_fd for lease in owned if lease is not None)
        with self._process_lock:
            if self.isInterruptionRequested():
                raise RuntimeError('Export cancelled')
            proc = subprocess.Popen(args, **kwargs)
            self._processes.add(proc)
        try:
            yield proc
        finally:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None and not pipe.closed:
                    pipe.close()
            proc.wait()
            with self._process_lock:
                self._processes.discard(proc)

    def _nearest_key(self, name, index):
        keys, original_order = self._track_keys[name]
        i = bisect_left(keys, index)
        if i == 0:
            return keys[0]
        if i == len(keys):
            return keys[-1]
        left, right = keys[i - 1], keys[i]
        # Preserve the old insertion-order tie break for sparse tracks.
        return min((left, right),
                   key=lambda key: (abs(key - index), original_order[key]))

    # -- source / filters -------------------------------------------------
    # Plain exports follow the original VideoCropper timing model: trim the
    # selected source frames on the input side, retime them by the playback
    # speed and resample to the export rate. The written frame count is
    # always output_frame_count(), which verify_output() checks.
    def _output_frames(self):
        c = self.ctx
        return output_frame_count(c['count'], c['fps'], c['source_fps'],
                                  c.get('speed', 1.0))

    def _selected_sequence_files(self):
        """One existing file per exported display frame (holes hold)."""
        c = self.ctx
        files = self.seq_files
        numbers = list(c.get('frame_numbers') or [])
        existing = list(c.get('existing_frame_numbers') or [])
        start, count = int(c['start']), int(c['count'])
        if numbers and len(existing) == len(files) and len(numbers) > len(files):
            by_number = dict(zip(existing, files))
            chosen, last = [], files[0]
            for number in numbers[start:start + count]:
                last = by_number.get(number, last)
                chosen.append(last)
        else:
            chosen = files[start:start + count]
        if len(chosen) != count:
            raise RuntimeError('Image sequence has {} frames in the export range, '
                               'expected {}.'.format(len(chosen), count))
        return chosen

    def _source_args(self):
        c = self.ctx
        rate = Fraction(c['source_fps'])
        if self.seq_files:
            if self._input_temp is None:
                self._input_temp = ScratchDirectory('export-input')
            playlist = os.path.join(self._input_temp.path, 'images.ffconcat')
            duration = 1.0 / float(rate)
            with open(playlist, 'w') as handle:
                handle.write('ffconcat version 1.0\n')
                for frame in self._selected_sequence_files():
                    escaped = os.path.abspath(frame).replace("'", "'\\''")
                    handle.write("file '{}'\n".format(escaped))
                    handle.write('duration {:.12f}\n'.format(duration))
            return ['-safe', '0', '-f', 'concat', '-i', playlist]
        if utils.is_image(self.source):
            return ['-loop', '1', '-framerate', str(rate), '-i', self.source]
        start = Fraction(int(c['start'])) / rate
        duration = Fraction(int(c['count'])) / rate
        return ['-ss', '{:.6f}'.format(float(start)),
                '-t', '{:.6f}'.format(float(duration)), '-i', self.source]

    def _audio_filters(self):
        speed = float(self.ctx.get('speed', 1.0) or 1.0)
        if abs(speed - 1.0) < 1e-6:
            return []
        parts, remaining = [], speed
        while remaining > 2.0:
            parts.append('atempo=2.0')
            remaining /= 2.0
        while remaining < 0.5:
            parts.append('atempo=0.5')
            remaining /= 0.5
        parts.append('atempo={:.8f}'.format(remaining))
        return parts

    def _filters(self, moving=False, rendered=False):
        c = self.ctx
        filters = []
        # Moving crops are flipped in OpenCV before perspective rectification.
        # Reapplying ffmpeg flips would cancel the requested orientation.
        if c['flip_h'] and not (moving or rendered):
            filters.append('hflip')
        if c['flip_v'] and not (moving or rendered):
            filters.append('vflip')
        if not (moving or rendered) and c['crop']:
            x, y, w, h = c['crop']
            filters.append('crop={}:{}:{}:{}'.format(w, h, x, y))
        if not moving:
            filters.append('scale={}:{}'.format(c['out_w'], c['out_h']))
        if c.get('burnin') and not (moving or rendered):
            filters.extend(burnin.ffmpeg_filters(
                c['burnin'], c.get('burnin_context'), source_start=c['start']))
        speed = float(c.get('speed', 1.0) or 1.0)
        filters.append('setpts=(PTS-STARTPTS)/{:.8f}'.format(speed))
        # Hold the last frame briefly: the final source frame has no known
        # duration after trimming, so the rate conversion could drop it.
        # -frames:v then cuts the output to exactly _output_frames().
        filters.append('tpad=stop_mode=clone:stop_duration=1')
        filters.append('fps={}'.format(Fraction(c['fps'])))
        return filters

    def _output_path(self):
        path = self.ctx['path']
        return sequence_output_pattern(path) if self.ctx['sequence'] else path

    def _final_args(self, src_args, moving=False, audio_args=None, rendered=False):
        """Encode ``src_args`` to the output.

        ``audio_args`` optionally adds a second input carrying the source
        soundtrack (tracked exports read video from processed frames).
        """
        c = self.ctx
        replace = '-y' if c.get('overwrite', True) else '-n'
        args = [self.ffmpeg, '-hide_banner', '-loglevel', 'error',
                '-nostdin', '-filter_threads', '2', replace] + src_args
        audio_input = None
        if not c['sequence'] and not self.seq_files and not utils.is_image(self.source):
            if audio_args:
                args += audio_args
                audio_input = 1
            elif not moving:
                audio_input = 0
        args += ['-vf', ','.join(self._filters(moving=moving, rendered=rendered)),
                 '-frames:v', str(self._output_frames())]
        if c['sequence']:
            args += ['-start_number', '1001', '-q:v', '2', self._output_path()]
            return args
        args += ['-map', '0:v:0', '-r', str(Fraction(c['fps'])),
                 '-c:v', 'libx264', '-crf', '18', '-preset', 'medium',
                 '-pix_fmt', 'yuv420p', '-threads:v', '4']
        if audio_input is not None:
            args += ['-map', '{}:a:0?'.format(audio_input)]
            audio_filters = self._audio_filters()
            if audio_filters:
                args += ['-af', ','.join(audio_filters)]
            args += ['-c:a', 'aac', '-b:a', '192k']
        else:
            args += ['-an']
        args.append(self._output_path())
        return args

    def _execute(self, args):
        # FFmpeg reports encoded frames during ordinary (non-rendered) exports.
        # Keep terminal diagnostics away from the progress pipe.
        args = args[:1] + ['-progress', 'pipe:1', '-nostats'] + args[1:]
        goal = self._output_frames()
        previous = -1
        with tempfile.TemporaryFile() as errors:
            with self._process(args, stdout=subprocess.PIPE, stderr=errors) as proc:
                for line in proc.stdout:
                    if line.startswith(b'frame='):
                        value = min(95, int(95 * int(line.split(b'=', 1)[1]) / goal))
                        if value > previous:
                            self.progress.emit(value)
                            previous = value
                code = proc.wait()
                if self.isInterruptionRequested():
                    raise RuntimeError('Export cancelled')
                if code:
                    errors.seek(0)
                    raise RuntimeError(errors.read().decode('utf-8', 'replace')[-1500:])

    def _stream(self, frames, width, height, pixel_format,
                moving=False, audio_args=None, rendered=False):
        """Pass fixed-size frames to the encoder without image or disk roundtrips."""
        src_args = ['-f', 'rawvideo', '-pix_fmt', pixel_format,
                    '-video_size', '{}x{}'.format(width, height),
                    '-framerate', str(Fraction(self.ctx['source_fps'])), '-i', 'pipe:0']
        args = self._final_args(src_args, moving=moving, audio_args=audio_args,
                                rendered=rendered)
        count = self.ctx['count']
        last_progress = -1
        # A file keeps FFmpeg's diagnostic stream from blocking either pipe.
        with tempfile.TemporaryFile() as errors:
            with self._process(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=errors, bufsize=0) as encoder:
                try:
                    for index, frame in enumerate(frames):
                        if self.isInterruptionRequested():
                            raise RuntimeError('Export cancelled')
                        remaining = memoryview(frame).cast('B')
                        while remaining:
                            n = encoder.stdin.write(remaining)
                            if not n:
                                raise BrokenPipeError('FFmpeg input pipe closed')
                            remaining = remaining[n:]
                        value = int(95 * (index + 1) / count)
                        if value != last_progress:
                            last_progress = value
                            self.progress.emit(value)
                except BrokenPipeError:
                    # Report the encoder error (or cancellation), not a bare pipe failure.
                    encoder.stdin.close()
                    code = encoder.wait()
                    if self.isInterruptionRequested():
                        raise RuntimeError('Export cancelled')
                    if not code:
                        # The output frame limit can be reached before the last
                        # source sample at a lower export rate. Verify the count.
                        return False
                    errors.seek(0)
                    raise RuntimeError(errors.read().decode('utf-8', 'replace')[-1500:]
                                       or 'FFmpeg stopped accepting export frames.')
                encoder.stdin.close()
                if encoder.wait() != 0:
                    if self.isInterruptionRequested():
                        raise RuntimeError('Export cancelled')
                    errors.seek(0)
                    raise RuntimeError(errors.read().decode('utf-8', 'replace')[-1500:]
                                       or 'FFmpeg encoding failed.')
                return True

    def _verify_movie(self, args, timeout, **kwargs):
        with self._process(args, **kwargs) as proc:
            stdout, stderr = proc.communicate(timeout=timeout)
            if self.isInterruptionRequested():
                raise RuntimeError('Export cancelled')
            return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)

    def _nearest_crop(self, index):
        c = self.ctx
        original = c['crop'] or (0, 0, self.width, self.height)
        if not c.get('tracking_enabled') or not c.get('centers'):
            return original
        centers = c['centers']
        nearest = self._nearest_key('centers', index)
        cx, cy = centers[nearest]
        dx, dy = c['tracking_offset']
        w, h = c['tracking_size'] or original[2:]
        w = int(utils.clamp(w, 2, self.width))
        h = int(utils.clamp(h, 2, self.height))
        x = int(utils.clamp(round(cx + dx - w / 2), 0, self.width - w))
        y = int(utils.clamp(round(cy + dy - h / 2), 0, self.height - h))
        return x, y, w, h

    def _nearest_quad(self, index):
        """Apply crop edits to the tracked corners in the displayed coordinate space."""
        c = self.ctx
        quads = c.get('tracking_quads') or {}
        if not quads:
            return None
        nearest = self._nearest_key('tracking_quads', index)
        corners = tracking.np.array(quads[nearest], dtype=tracking.np.float32)
        if corners.shape != (4, 2):
            return None
        centers = c['centers']
        nearest_center = self._nearest_key('centers', index)
        cx, cy = centers[nearest_center]
        base_w, base_h = c.get('tracking_base_size') or c.get('tracking_size') or (1, 1)
        current_w, current_h = c.get('tracking_size') or (base_w, base_h)
        offset_x, offset_y = c['tracking_offset']
        corners[:, 0] = cx + (corners[:, 0] - cx) * current_w / max(1.0, base_w) + offset_x
        corners[:, 1] = cy + (corners[:, 1] - cy) * current_h / max(1.0, base_h) + offset_y
        if not tracking.np.all(tracking.np.isfinite(corners)):
            return None
        return corners

    def _tracked(self):
        c = self.ctx
        cv2, np = tracking.cv2, tracking.np
        frame_bytes = self.width * self.height * 3
        cmd = ([self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
                '-filter_threads', '2', '-threads', '3'] + self._source_args()
               + ['-frames:v', str(c['count']), '-an', '-sn', '-pix_fmt', 'bgr24', '-f', 'rawvideo', 'pipe:1'])
        output_size = c['out_w'], c['out_h']
        dest = np.float32([[0, 0], [c['out_w'] - 1, 0],
                           [c['out_w'] - 1, c['out_h'] - 1], [0, c['out_h'] - 1]])
        flip = (-1 if c['flip_h'] and c['flip_v'] else
                1 if c['flip_h'] else 0 if c['flip_v'] else None)
        context = dict(c.get('burnin_context') or {})
        context.setdefault('fps', c['source_fps'])

        with self._process(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           bufsize=1024 * 1024) as decoder:
            def frames():
                raw = memoryview(bytearray(frame_bytes))
                for i in range(c['count']):
                    if self.isInterruptionRequested():
                        raise RuntimeError('Export cancelled')
                    left = raw
                    while left:
                        n = decoder.stdout.readinto(left)
                        if not n:
                            if self.isInterruptionRequested():
                                raise RuntimeError('Export cancelled')
                            raise RuntimeError('FFmpeg decode ended at frame {}'.format(i))
                        left = left[n:]
                    image = np.frombuffer(raw, dtype=np.uint8).reshape((self.height, self.width, 3))
                    if flip is not None:
                        image = cv2.flip(image, flip)
                    index = c['start'] + i
                    quad = (self._nearest_quad(index)
                            if c['tracking_enabled'] and c.get('tracking_mode', 1) != 1 else None)
                    if quad is not None:
                        warp = cv2.getPerspectiveTransform(quad, dest)
                        cropped = cv2.warpPerspective(
                            image, warp, output_size, flags=cv2.INTER_LINEAR,
                            borderMode=cv2.BORDER_CONSTANT)
                    else:
                        x, y, w, h = self._nearest_crop(index)
                        cropped = cv2.resize(image[y:y + h, x:x + w], output_size,
                                             interpolation=cv2.INTER_AREA)
                    if c.get('burnin'):
                        rgb = cv2.cvtColor(cropped, cv2.COLOR_BGR2RGB)
                        rgb = burnin.render_frame(rgb, c['burnin'], context, index)
                        cropped = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
                    yield cropped

            audio = None
            if not self.seq_files and not utils.is_image(self.source):
                audio = self._source_args()
            fed_all = self._stream(frames(), *output_size, 'bgr24',
                                   moving=True, audio_args=audio)
            if fed_all and decoder.wait() != 0 and not self.isInterruptionRequested():
                raise RuntimeError('FFmpeg raw frame decode failed.')

    def _rendered(self):
        """Encode composite frames without an intermediate PNG per frame."""
        c = self.ctx

        def frame_at(index):
            image = self.frame_renderer(index)
            if image is None or image.isNull():
                raise RuntimeError('Could not render frame {}'.format(index))
            return image.convertToFormat(QtGui.QImage.Format_RGBA8888)

        first = frame_at(c['start'])
        width, height = first.width(), first.height()

        def frames():
            for i in range(c['count']):
                if self.isInterruptionRequested():
                    raise RuntimeError('Export cancelled')
                image = first if i == 0 else frame_at(c['start'] + i)
                if (image.width(), image.height()) != (width, height):
                    raise RuntimeError('Composite export raster changed size.')
                yield image.constBits()

        self._stream(frames(), width, height, 'rgba', rendered=True)

    def run(self):
        c = self.ctx
        requested = c['path']
        stage = None
        try:
            if self.isInterruptionRequested():
                raise RuntimeError('Export cancelled')
            folder = os.path.abspath(os.path.dirname(self._output_path()) or '.')
            os.makedirs(folder, exist_ok=True)
            spec = self.spec
            if c['sequence']:
                # Old frames from an earlier, longer export would survive an
                # overwrite and break the frame count.
                existing = sequence_files(requested, include_nonfiles=True)
                if any(os.path.islink(path) or not os.path.isfile(path) for path in existing):
                    raise RuntimeError('A sequence frame path is not a regular file.')
                if existing and not c.get('overwrite', True):
                    raise FileExistsError('Image sequence already exists: {}'.format(requested))
                for stale in existing:
                    os.remove(stale)
            else:
                # A cancel or encoder error must not truncate an existing movie.
                if not c.get('overwrite', True) and os.path.lexists(requested):
                    raise FileExistsError('Output already exists: {}'.format(requested))
                sweep_scratch(folder)
                stage = ScratchDirectory('export', parent=folder)
                self._stage_scratch = stage
                c['path'] = os.path.join(stage.path, os.path.basename(requested))
                spec = ExportSpec.from_context(c, source_path=self.source)
            if self.frame_renderer is not None:
                self._rendered()
            elif ((c.get('tracking_enabled') and c.get('centers')) or
                    (c.get('burnin') and tracking.HAVE_CV2)):
                if not tracking.HAVE_CV2:
                    raise RuntimeError('OpenCV is required for tracked exports.')
                self._tracked()
            else:
                self._execute(self._final_args(self._source_args()))
            if self.isInterruptionRequested():
                raise RuntimeError('Export cancelled')
            verify_output(spec, ffmpeg=self.ffmpeg, runner=self._verify_movie)
            if self.isInterruptionRequested():
                raise RuntimeError('Export cancelled')
            if stage:
                if c.get('overwrite', True):
                    os.replace(c['path'], requested)
                else:
                    # Exclusive publication even if the name appeared while rendering.
                    os.link(c['path'], requested)
            self.progress.emit(100)
            self.result.emit()
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            c['path'] = requested
            if stage:
                self._stage_scratch = None
                stage.close()
            if self._input_temp:
                self._input_temp.close()
                self._input_temp = None
