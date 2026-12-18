# -*- coding: utf-8 -*-
"""Frozen export request and post-export verification (Qt-free).

Timing follows the original VideoCropper export: the ``count`` selected
source frames last ``count / source_fps / speed`` seconds and are resampled
to the export ``fps``. :func:`output_frame_count` is the single definition
of how many frames that writes; the job and the verifier both use it.
"""
from __future__ import absolute_import

from dataclasses import dataclass, field
from fractions import Fraction
import os
import re
import subprocess

from ..media.ffmpeg import media_environment, _no_window_kwargs


def _rational(value):
    fraction = Fraction(str(value)).limit_denominator(1001000)
    if fraction <= 0:
        raise ValueError('FPS must be positive.')
    # Metadata often rounds NTSC rates (23.976, 29.97, 59.94).
    for ntsc in (Fraction(24000, 1001), Fraction(30000, 1001),
                 Fraction(60000, 1001), Fraction(120000, 1001)):
        if abs(float(ntsc - fraction)) < 0.0001:
            fraction = ntsc
            break
    return '{}/{}'.format(fraction.numerator, fraction.denominator)


def output_frame_count(count, fps, source_fps, speed=1.0):
    """Frames a plain export writes for ``count`` source frames."""
    speed = abs(float(speed or 1.0))
    if speed <= 0:
        raise ValueError('Invalid playback speed.')
    seconds = (Fraction(int(count)) / Fraction(str(source_fps)) /
               Fraction(speed).limit_denominator(100000))
    return max(1, int(round(seconds * Fraction(str(fps)))))


@dataclass(frozen=True)
class ExportSpec:
    path: str
    source_path: str
    start: int
    end: int
    count: int
    output_size: tuple
    fps: str
    source_fps: str
    speed: float = 1.0
    sequence: bool = False
    context: dict = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self):
        if self.end < self.start or self.count != self.end - self.start + 1:
            raise ValueError('Export range must be inclusive and agree with frame count.')
        if len(self.output_size) != 2 or min(self.output_size) <= 0:
            raise ValueError('Export dimensions must be positive.')
        if not self.path:
            raise ValueError('Output path is required.')

    @classmethod
    def from_context(cls, context, source_path=''):
        c = dict(context)
        start = int(c['start'])
        end = int(c.get('end', start + int(c['count']) - 1))
        return cls(str(c['path']), str(source_path or c.get('source_path', '')),
                   start, end, int(c['count']), (int(c['out_w']), int(c['out_h'])),
                   _rational(c['fps']), _rational(c['source_fps']),
                   float(c.get('speed', 1.0) or 1.0),
                   bool(c.get('sequence', False)), c)

    def to_context(self):
        return dict(self.context)

    @property
    def output_frames(self):
        return output_frame_count(self.count, self.fps, self.source_fps, self.speed)


def build_specs(snapshot, paths, source_path, overwrite_paths=None):
    """One ExportSpec per output path (``.####.`` marks an image sequence)."""
    specs = []
    approved = None if overwrite_paths is None else {os.path.abspath(p) for p in overwrite_paths}
    for path in paths:
        path = os.path.abspath(path)
        basename = os.path.basename(path)
        sequence = (not basename.lower().endswith('.mp4') and bool(_SEQUENCE_TOKEN.search(basename)))
        context = dict(snapshot, path=path, source_path=source_path, sequence=sequence)
        if approved is not None:
            context['overwrite'] = path in approved
        specs.append(ExportSpec.from_context(context, source_path))
    if not specs:
        raise ValueError('Select at least one export output.')
    return specs


_SEQUENCE_TOKEN = re.compile(r'(?<=\.)(#+|%0([1-9][0-9]?)d)(?=\.[^.]+$)')


def _sequence_parts(pattern):
    directory, name = os.path.split(pattern)
    match = _SEQUENCE_TOKEN.search(name)
    if match is None:
        raise ValueError('Sequence output must have a numbered frame pattern.')
    width = int(match.group(2)) if match.group(2) else len(match.group(1))
    return directory, name[:match.start()], name[match.end():], width


def sequence_output_pattern(pattern):
    directory, prefix, suffix, width = _sequence_parts(pattern)
    # FFmpeg only treats the final numbered slot as a frame placeholder.
    name = (prefix.replace('%', '%%') + '%0{}d'.format(width) + suffix.replace('%', '%%'))
    return os.path.join(directory, name)


def sequence_files(pattern, include_nonfiles=False):
    directory, prefix, suffix, width = _sequence_parts(pattern)
    number = r'([0-9]{' + str(width) + ',})'
    filename = re.compile(re.escape(prefix) + number + re.escape(suffix))
    found = []
    try:
        with os.scandir(directory or '.') as files:
            for entry in files:
                match = filename.fullmatch(entry.name)
                if match and (include_nonfiles or entry.is_file(follow_symlinks=False)):
                    found.append((int(match.group(1)), os.path.join(directory, entry.name)))
    except FileNotFoundError:
        pass
    return [path for _, path in sorted(found)]


def count_movie_frames(ffmpeg, path, timeout=300, runner=None):
    """Decode a movie and return its video frame count."""
    args = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-i', path,
            '-map', '0:v:0', '-f', 'null', '-', '-progress', 'pipe:1', '-nostats']
    kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                  env=media_environment())
    kwargs.update(_no_window_kwargs())
    result = (runner or subprocess.run)(args, timeout=timeout, **kwargs)
    if result.returncode:
        raise RuntimeError('FFmpeg could not decode the export: {}'.format(
            result.stderr.decode('utf-8', 'replace')[-500:]))
    frames = None
    for line in result.stdout.decode('utf-8', 'replace').splitlines():
        if line.startswith('frame='):
            frames = int(line.split('=', 1)[1])
    if frames is None:
        raise RuntimeError('FFmpeg did not report a frame count.')
    return frames


def verify_output(spec, ffmpeg=None, runner=None):
    """Check the written frame count; returns a small report dict."""
    expected = spec.output_frames
    if spec.sequence:
        files = sequence_files(spec.path)
        if len(files) != expected:
            raise RuntimeError('Image sequence: expected {} frames, found {}.'.format(
                expected, len(files)))
        if any(os.path.getsize(path) <= 0 for path in files):
            raise RuntimeError('Image sequence contains empty files.')
        return {'kind': 'sequence', 'frames': len(files)}
    if not os.path.isfile(spec.path) or os.path.getsize(spec.path) <= 16:
        raise RuntimeError('Export output is missing or empty: {}'.format(spec.path))
    if not ffmpeg:
        return {'kind': 'movie', 'frames': None}
    frames = count_movie_frames(ffmpeg, spec.path, runner=runner)
    if abs(frames - expected) > 1:
        raise RuntimeError('Output has {} frames, expected {}.'.format(frames, expected))
    return {'kind': 'movie', 'frames': frames}
