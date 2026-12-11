# -*- coding: utf-8 -*-
"""Export dialog and the FFmpeg export job.

Plain exports run one FFmpeg filter chain: trim the selected source frames,
flip/crop/scale/burn-in, retime by the playback speed and resample to the
export rate (the original VideoCropper model). Tracked crops and burn-ins
need OpenCV: frames are decoded once, processed in memory, written as
temporary images and encoded with the same timing. Playlist compositions are
rendered frame by frame through ``frame_renderer``.
"""
from __future__ import absolute_import

import os
import shutil
import subprocess
import tempfile
from fractions import Fraction

from ..core.qtcompat import QtCore, QtWidgets, Signal
from ..media.ffmpeg import _no_window_kwargs, media_environment
from ..core import utils
from ..viewer import tracking
from .. import style
from .spec import ExportSpec, verify_output, output_frame_count, sequence_files
from . import burnin

JPEG_QUALITY = 98


class ExportOptionsDialog(QtWidgets.QDialog):
    def __init__(self, parent, input_path, default_dir):
        QtWidgets.QDialog.__init__(self, parent)
        self.image_extension = '.jpg'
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
        self.dir_btn = QtWidgets.QPushButton('Choose…')
        directory.addWidget(self.dir_le, 1)
        directory.addWidget(self.dir_btn)
        root.addLayout(directory)

        self.warning = QtWidgets.QLabel()
        self.warning.setWordWrap(True)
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
        path = QtWidgets.QFileDialog.getExistingDirectory(self, 'Export directory', self.directory())
        if path:
            self.dir_le.setText(path)
            self._refresh()

    def _refresh(self, *args):
        valid = (utils.valid_name(self.name()) and os.path.isdir(self.directory())
                 and (self.video_cb.isChecked() or self.sequence_cb.isChecked()))
        conflicts = self.conflicts() if valid else []
        if not valid:
            message = 'Enter a valid name, directory, and select at least one output.'
        elif conflicts:
            message = 'Existing output will be replaced:\n' + '\n'.join(conflicts)
        else:
            message = ''
        self.warning.setText(message)
        self.warning.setVisible(bool(message))
        self.overwrite_cb.setVisible(bool(conflicts))
        if not conflicts and self.overwrite_cb.isChecked():
            self.overwrite_cb.blockSignals(True)
            self.overwrite_cb.setChecked(False)
            self.overwrite_cb.blockSignals(False)
        self.export_btn.setEnabled(bool(valid and (not conflicts or self.overwrite_cb.isChecked())))

    def _accept_checked(self):
        self._refresh()
        if self.export_btn.isEnabled():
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
        self._proc = None
        self._input_temp = None

    def stop_now(self):
        proc = self._proc
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass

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
                self._input_temp = tempfile.mkdtemp(prefix='framereviewer_export_')
            playlist = os.path.join(self._input_temp, 'images.ffconcat')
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

    def _filters(self, moving=False):
        c = self.ctx
        filters = []
        # Moving crops are flipped in OpenCV before perspective rectification.
        # Reapplying ffmpeg flips would cancel the requested orientation.
        if c['flip_h'] and not moving:
            filters.append('hflip')
        if c['flip_v'] and not moving:
            filters.append('vflip')
        if not moving and c['crop']:
            x, y, w, h = c['crop']
            filters.append('crop={}:{}:{}:{}'.format(w, h, x, y))
        if not moving:
            filters.append('scale={}:{}'.format(c['out_w'], c['out_h']))
        if c.get('burnin') and not moving:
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
        return path.replace('####', '%04d') if self.ctx['sequence'] else path

    def _final_args(self, src_args, moving=False, audio_args=None):
        """Encode ``src_args`` to the output.

        ``audio_args`` optionally adds a second input carrying the source
        soundtrack (tracked exports read video from processed frames).
        """
        c = self.ctx
        replace = '-y' if c.get('overwrite', True) else '-n'
        args = [self.ffmpeg, '-hide_banner', '-loglevel', 'error',
                '-nostdin', replace] + src_args
        audio_input = None
        if not c['sequence'] and not self.seq_files and not utils.is_image(self.source):
            if audio_args:
                args += audio_args
                audio_input = 1
            elif not moving:
                audio_input = 0
        args += ['-vf', ','.join(self._filters(moving=moving)),
                 '-frames:v', str(self._output_frames())]
        if c['sequence']:
            args += ['-start_number', '1001', '-q:v', '2', self._output_path()]
            return args
        args += ['-map', '0:v:0', '-r', str(Fraction(c['fps'])),
                 '-c:v', 'libx264', '-crf', '18', '-preset', 'medium',
                 '-pix_fmt', 'yuv420p']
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
        if self.isInterruptionRequested():
            raise RuntimeError('Export cancelled')
        kwargs = dict(stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        kwargs.update(_no_window_kwargs())
        kwargs['env'] = media_environment()
        self._proc = subprocess.Popen(args, **kwargs)
        _, err = self._proc.communicate()
        code = self._proc.returncode
        self._proc = None
        if code:
            raise RuntimeError(err.decode('utf-8', 'replace')[-1500:])

    def _nearest_crop(self, index):
        c = self.ctx
        original = c['crop'] or (0, 0, self.width, self.height)
        if not c.get('tracking_enabled') or not c.get('centers'):
            return original
        centers = c['centers']
        nearest = min(centers, key=lambda f: abs(f - index))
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
        nearest = min(quads, key=lambda frame: abs(frame - index))
        corners = tracking.np.asarray(quads[nearest], dtype=tracking.np.float32)
        if corners.shape != (4, 2):
            return None
        centers = c['centers']
        nearest_center = min(centers, key=lambda frame: abs(frame - index))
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
        cmd = ([self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin'] + self._source_args()
               + ['-frames:v', str(c['count']), '-an', '-sn', '-pix_fmt', 'bgr24', '-f', 'rawvideo', 'pipe:1'])
        tempdir = tempfile.mkdtemp(prefix='framereviewer_export_')
        proc = None
        try:
            kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=1024 * 1024)
            kwargs.update(_no_window_kwargs())
            kwargs['env'] = media_environment()
            proc = subprocess.Popen(cmd, **kwargs)
            self._proc = proc
            for i in range(c['count']):
                if self.isInterruptionRequested():
                    raise RuntimeError('Export cancelled')
                data = bytearray()
                while len(data) < frame_bytes:
                    chunk = proc.stdout.read(min(1024 * 1024, frame_bytes - len(data)))
                    if not chunk:
                        raise RuntimeError('FFmpeg decode ended at frame {}'.format(i))
                    data.extend(chunk)
                image = np.frombuffer(data, dtype=np.uint8).reshape((self.height, self.width, 3))
                if c['flip_h']:
                    image = cv2.flip(image, 1)
                if c['flip_v']:
                    image = cv2.flip(image, 0)
                quad = (self._nearest_quad(c['start'] + i)
                        if c['tracking_enabled'] and c.get('tracking_mode', 1) != 1 else None)
                if quad is not None:
                    # Perspective rectification also works for similarity and
                    # affine tracks, preserving rotation, scale, and shear.
                    dest = np.float32([[0, 0], [c['out_w'] - 1, 0],
                                       [c['out_w'] - 1, c['out_h'] - 1],
                                       [0, c['out_h'] - 1]])
                    warp = cv2.getPerspectiveTransform(quad.astype(np.float32), dest)
                    cropped = cv2.warpPerspective(
                        image, warp, (c['out_w'], c['out_h']),
                        flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
                else:
                    x, y, w, h = self._nearest_crop(c['start'] + i)
                    cropped = cv2.resize(
                        image[y:y + h, x:x + w], (c['out_w'], c['out_h']),
                        interpolation=cv2.INTER_AREA)
                if c.get('burnin'):
                    rgb = cv2.cvtColor(cropped, cv2.COLOR_BGR2RGB)
                    context = dict(c.get('burnin_context') or {})
                    context.setdefault('fps', c['source_fps'])
                    rgb = burnin.render_frame(
                        rgb, c['burnin'], context, c['start'] + i)
                    cropped = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
                extension = 'png' if c.get('burnin') else 'jpg'
                path = os.path.join(tempdir, 'crop_{:06d}.{}'.format(i, extension))
                options = [] if extension == 'png' else [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]
                if not cv2.imwrite(path, cropped, options):
                    raise RuntimeError('Cannot write processing frame {}'.format(path))
                if i % 5 == 0:
                    self.progress.emit(int(75 * (i + 1) / c['count']))
            proc.stdout.close()
            if proc.wait() != 0:
                raise RuntimeError('FFmpeg raw frame decode failed.')
            self._proc = None
            self.progress.emit(80)
            audio = None
            if not self.seq_files and not utils.is_image(self.source):
                audio = self._source_args()
            self._execute(self._final_args(
                ['-framerate', str(Fraction(c['source_fps'])), '-start_number', '0',
                 '-i', os.path.join(tempdir, 'crop_%06d.' + extension)],
                moving=True, audio_args=audio))
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            self._proc = None
            import shutil
            shutil.rmtree(tempdir, ignore_errors=True)

    def _rendered(self):
        """Encode frames produced by ``frame_renderer(index) -> QImage``."""
        c = self.ctx
        tempdir = tempfile.mkdtemp(prefix='framereviewer_export_')
        try:
            for i in range(c['count']):
                if self.isInterruptionRequested():
                    raise RuntimeError('Export cancelled')
                image = self.frame_renderer(c['start'] + i)
                if image is None or image.isNull():
                    raise RuntimeError('Could not render frame {}'.format(c['start'] + i))
                path = os.path.join(tempdir, 'frame_{:06d}.png'.format(i))
                if not image.save(path, 'PNG'):
                    raise RuntimeError('Cannot write processing frame {}'.format(path))
                if i % 5 == 0:
                    self.progress.emit(int(75 * (i + 1) / c['count']))
            self.progress.emit(80)
            # Rendered frames are final pixels; only scale/retime remain.
            saved = c['crop'], c['flip_h'], c['flip_v'], c.get('burnin')
            c['crop'], c['flip_h'], c['flip_v'], c['burnin'] = None, False, False, None
            try:
                self._execute(self._final_args(
                    ['-framerate', str(Fraction(c['source_fps'])), '-start_number', '0',
                     '-i', os.path.join(tempdir, 'frame_%06d.png')]))
            finally:
                c['crop'], c['flip_h'], c['flip_v'], c['burnin'] = saved
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    def run(self):
        try:
            if self.isInterruptionRequested():
                raise RuntimeError('Export cancelled')
            c = self.ctx
            folder = os.path.dirname(self._output_path())
            if folder:
                os.makedirs(folder, exist_ok=True)
            if c['sequence']:
                # Old frames from an earlier, longer export would survive an
                # overwrite and break the frame count.
                for stale in sequence_files(c['path']):
                    os.remove(stale)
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
            verify_output(self.spec, ffmpeg=self.ffmpeg)
            self.progress.emit(100)
            self.result.emit()
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            if self._input_temp:
                shutil.rmtree(self._input_temp, ignore_errors=True)
                self._input_temp = None
