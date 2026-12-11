# -*- coding: utf-8 -*-
"""Playlist playback: Sequence and the comparison modes.

A CompositeCache has the FrameCache interface the Player uses. Each member
clip gets its own FrameCache (and decoder); the composite asks the members
for the frames it needs around the playhead and builds a frame as soon as all
of its inputs are decoded. Sequence frames are the member frame itself; the
comparison modes (grid, difference, A/B, blend, wipe, split, checker, over,
flicker) are painted with QPainter.
"""
from __future__ import absolute_import

from ..core.qtcompat import QtCore, QtGui, Signal
from . import composition as comp
from .cache import (FrameCache, contiguous_ranges, decode_size, CACHE_LOOKAHEAD,
                    CACHE_OFF, CACHE_REGION, LOOKAHEAD_SECONDS, BEHIND_FRAMES)


class CompositeCache(QtCore.QObject):
    frameReady = Signal(int)
    changed = Signal(object, object)
    failed = Signal(str)

    def __init__(self, ffmpeg, infos, composition, fps, width, height,
                 parameters=None, budget_mb=2048, decode_width=2048,
                 mode=CACHE_LOOKAHEAD, files_for=None, parent=None):
        super().__init__(parent)
        self.composition = composition
        self.kind = composition.mode
        self.infos = list(infos)
        self.fps = max(0.001, float(fps))
        self.parameters = dict(parameters or {})
        self.mode = mode
        self.frame_count = max(1, composition.total_frames()
                               if self.kind == comp.SEQUENCE else
                               max(info.frame_count for info in self.infos))
        self.size = decode_size(width, height, int(decode_width))
        self.frame_bytes = self.size[0] * self.size[1] * 4
        self.budget = int(budget_mb) * 1024 * 1024
        share = max(64, int(budget_mb) // (2 * max(1, len(self.infos))))
        member_width = (decode_width if self.kind != comp.GRID else
                        max(256, int(decode_width) // comp.Composition.grid_shape(
                            len(self.infos))[0]))
        self.members = []
        for info in self.infos:
            files = files_for(info) if files_for else []
            cache = FrameCache(ffmpeg, info.frame_count, info.fps, info.width,
                               info.height, files=files,
                               movie=None if files else info.path,
                               budget_mb=share, decode_width=member_width,
                               mode=mode, missing_policy=getattr(
                                   info, 'missing_policy', 'black'), parent=self)
            cache.frameReady.connect(self._member_ready)
            cache.failed.connect(self.failed)
            self.members.append(cache)
        self._frames = {}
        self._playhead, self._direction = 0, 1
        self._low, self._high, self._loop = 0, self.frame_count - 1, True

    # -- FrameCache interface --------------------------------------------
    @property
    def capacity(self):
        return max(2, self.budget // 2 // max(1, self.frame_bytes))

    def get(self, frame):
        return self._frames.get(int(frame))

    def has(self, frame):
        return int(frame) in self._frames

    def cached_ranges(self):
        return contiguous_ranges(self._frames)

    def set_mode(self, mode):
        self.mode = mode
        for member in self.members:
            member.set_mode(mode)
        self._schedule()

    def set_range(self, low, high, loop=True):
        self._low = max(0, min(int(low), self.frame_count - 1))
        self._high = max(self._low, min(int(high), self.frame_count - 1))
        self._loop = bool(loop)
        self._schedule()

    def focus(self, frame, direction=1):
        self._playhead = max(0, min(int(frame), self.frame_count - 1))
        self._direction = -1 if direction < 0 else 1
        self._schedule()

    def set_parameters(self, parameters):
        self.parameters.update(parameters or {})
        self._frames.clear()
        self._schedule()

    def can_switch(self, mode):
        """Comparison modes other than Grid share member decode sizes."""
        return (mode in comp.TWO_SOURCE_MODES and
                self.kind in comp.TWO_SOURCE_MODES)

    def set_kind(self, mode, parameters=None):
        self.kind = self.composition.mode = mode
        self.set_parameters(parameters)

    def shutdown(self):
        for member in self.members:
            member.shutdown()
        self._frames.clear()

    def render(self, frame):
        """Build composite ``frame`` synchronously (export path)."""
        inputs = []
        for index, local in self._inputs(frame):
            image = self.members[index].get(local)
            if image is None:
                from .cache import placeholder_image, read_image
                member = self.members[index]
                files = member.files
                if files and files[local] is None:
                    image = placeholder_image(member.missing_policy, member.size)
                elif files:
                    image = read_image(files[local], member.size, member.ffmpeg)
                else:
                    image = _decode_movie_frame(self.members[index], local)
            inputs.append(image)
        return self._compose(frame, inputs)

    # -- mapping ---------------------------------------------------------
    def _inputs(self, frame):
        """(member index, member frame) pairs composite ``frame`` needs."""
        if self.kind == comp.SEQUENCE:
            index, local = self.composition.locate(frame)
            if index is None:
                return []
            return [(index, min(local, self.infos[index].frame_count - 1))]
        pairs = []
        for index, info in enumerate(self.infos):
            local = self.composition.map_frame(index, frame, self.fps, info.fps)
            pairs.append((index, max(0, min(int(local or 0), info.frame_count - 1))))
        if self.kind in comp.TWO_SOURCE_MODES:
            pairs = pairs[:2]
        return pairs

    def _wanted(self):
        frame, low, high = self._playhead, self._low, self._high
        if self.mode == CACHE_OFF:
            return [frame]
        limit = (high - low + 1 if self.mode == CACHE_REGION else
                 int(LOOKAHEAD_SECONDS * self.fps) + 1)
        limit = max(1, min(limit, self.capacity - BEHIND_FRAMES, high - low + 1))
        order, current = [], frame
        for _ in range(limit):
            order.append(current)
            current += self._direction
            if not low <= current <= high:
                if not self._loop:
                    break
                current = low if current > high else high
            if current == frame:
                break
        return order

    def _schedule(self):
        wanted = self._wanted()
        keep = set(wanted) | {self._playhead - self._direction * i
                              for i in range(1, BEHIND_FRAMES + 1)}
        if len(self._frames) > self.capacity:
            for frame in sorted((f for f in self._frames if f not in keep),
                                key=lambda f: -abs(f - self._playhead))[
                                    :len(self._frames) - self.capacity]:
                del self._frames[frame]
        # Point every member at the first frame it needs and give it the
        # local range it will play through.
        first_needed = {}
        spans = {}
        for frame in wanted:
            for index, local in self._inputs(frame):
                first_needed.setdefault(index, local)
                low, high = spans.get(index, (local, local))
                spans[index] = (min(low, local), max(high, local))
        for index, member in enumerate(self.members):
            if index in first_needed:
                low, high = spans[index]
                member.set_range(low, high, loop=False)
                member.focus(first_needed[index], self._direction)
        for frame in wanted:
            if frame not in self._frames:
                self._try_build(frame)
        self.changed.emit(self.cached_ranges(),
                          (wanted[0], wanted[-1]) if wanted else None)

    def _member_ready(self, _local):
        built = False
        for frame in self._wanted():
            if frame not in self._frames and self._try_build(frame):
                built = True
        if built:
            self.changed.emit(self.cached_ranges(), None)

    def _try_build(self, frame):
        pairs = self._inputs(frame)
        inputs = [self.members[index].get(local) for index, local in pairs]
        if not pairs or any(image is None for image in inputs):
            return False
        self._frames[frame] = self._compose(frame, inputs)
        self.frameReady.emit(frame)
        return True

    # -- painting --------------------------------------------------------
    def _compose(self, frame, inputs):
        width, height = self.size
        canvas = QtGui.QImage(width, height, QtGui.QImage.Format_ARGB32_Premultiplied)
        canvas.fill(QtGui.QColor(0, 0, 0))
        if not inputs:
            return canvas
        target = QtCore.QRectF(0, 0, width, height)
        painter = QtGui.QPainter(canvas)
        painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
        kind, p = self.kind, self.parameters
        a = inputs[0]
        b = inputs[1] if len(inputs) > 1 else inputs[0]
        try:
            if kind == comp.SEQUENCE:
                painter.drawImage(target, a)
            elif kind == comp.GRID:
                for image, (x, y, w, h) in zip(inputs, self.composition.grid_cells()):
                    cell = QtCore.QRectF(x * width, y * height, w * width, h * height)
                    painter.drawImage(_fit(image, cell), image)
            elif kind in (comp.DIFFERENCE, comp.INVERTED_DIFFERENCE):
                painter.drawImage(target, a)
                painter.setCompositionMode(QtGui.QPainter.CompositionMode_Difference)
                painter.drawImage(target, b)
                if kind == comp.INVERTED_DIFFERENCE:
                    painter.end()
                    canvas.invertPixels()
                    return canvas
            elif kind == comp.A_B:
                painter.drawImage(target, inputs[int(p.get('active', 0)) % len(inputs)])
            elif kind == comp.FLICKER:
                period = max(1, int(p.get('flicker_frames', 1)))
                painter.drawImage(target, inputs[(frame // period) % len(inputs)])
            elif kind == comp.BLEND:
                painter.drawImage(target, a)
                painter.setOpacity(float(p.get('blend', .5)))
                painter.drawImage(target, b)
            elif kind in (comp.WIPE, comp.SPLIT):
                amount = .5 if kind == comp.SPLIT else float(p.get('wipe', .5))
                painter.drawImage(target, a)
                if p.get('orientation') == 'horizontal':
                    clip = QtCore.QRectF(0, height * amount, width, height)
                else:
                    clip = QtCore.QRectF(width * amount, 0, width, height)
                painter.setClipRect(clip)
                painter.drawImage(target, b)
            elif kind == comp.CHECKER:
                painter.drawImage(target, a)
                cell = max(4, int(p.get('checker_size', 64)))
                region = QtGui.QRegion()
                for y in range(0, height, cell):
                    for x in range((y // cell) % 2 * cell, width, cell * 2):
                        region += QtGui.QRegion(x, y, cell, cell)
                painter.setClipRegion(region)
                painter.drawImage(target, b)
            elif kind == comp.OVER:
                painter.drawImage(target, b)
                painter.drawImage(target, a)
            else:
                painter.drawImage(target, a)
        finally:
            if painter.isActive():
                painter.end()
        return canvas


def _fit(image, cell):
    """Largest rect with the image's aspect centered in ``cell``."""
    if image.width() <= 0 or image.height() <= 0:
        return cell
    scale = min(cell.width() / image.width(), cell.height() / image.height())
    w, h = image.width() * scale, image.height() * scale
    return QtCore.QRectF(cell.center().x() - w / 2, cell.center().y() - h / 2, w, h)


def _decode_movie_frame(member, local):
    """Decode one movie frame with FFmpeg (slow path for exports)."""
    import subprocess
    from ..media.ffmpeg import media_environment, _no_window_kwargs
    width, height = member.size
    args = [member.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin',
            '-ss', '{:.6f}'.format(local / member.fps), '-i', member.movie,
            '-frames:v', '1', '-vf', 'scale={}:{}'.format(width, height),
            '-pix_fmt', 'bgra', '-f', 'rawvideo', 'pipe:1']
    kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                  env=media_environment())
    kwargs.update(_no_window_kwargs())
    data = subprocess.run(args, timeout=60, **kwargs).stdout
    if len(data) < width * height * 4:
        return QtGui.QImage()
    return QtGui.QImage(data, width, height, width * 4,
                        QtGui.QImage.Format_ARGB32).copy()
