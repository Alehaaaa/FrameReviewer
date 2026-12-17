# -*- coding: utf-8 -*-
"""Frame-addressed playback driven by the OpenRV-style FrameCache.

Every frame shown comes from the cache, so scrubbing, looping and reverse
play all present exactly the same pixels. Realtime playback follows the
wall clock (and skips frames the cache does not have yet); Play All Frames
waits for each frame. Movie audio plays through QMediaPlayer and is kept in
sync with the video clock; it is muted in reverse and while buffering.
"""
from __future__ import absolute_import

import time

from ..core.qtcompat import QtCore, QtGui, Signal, multimedia, IS_QT5
from ..core import utils
from .cache import FrameCache, CACHE_LOOKAHEAD, CACHE_MODES, CACHE_OFF
from .scrub_index import ScrubIndex

REALTIME = 'realtime'
PLAY_ALL = 'play_all'
ONCE, LOOP, PING_PONG = 'once', 'loop', 'ping_pong'
AUDIO_DRIFT_SECONDS = 0.08
# Optional override used by headless runners; the real probe is deferred.
HAVE_MULTIMEDIA = None


class CacheSettings(object):
    """Cache preferences (memory budget, decode width, mode)."""

    def __init__(self, cache_mb=2048, decode_width=2048, cache_mode=CACHE_LOOKAHEAD,
                 scrub_previews=True):
        self.cache_mb = int(utils.clamp(int(cache_mb), 64, 65536))
        self.decode_width = int(utils.clamp(int(decode_width), 256, 8192))
        self.cache_mode = cache_mode if cache_mode in CACHE_MODES else CACHE_LOOKAHEAD
        self.scrub_previews = bool(scrub_previews)

    @classmethod
    def from_settings(cls, settings=None):
        if settings is None:
            return cls()
        return cls(settings.get_int('cache/memory_mb', 2048),
                   settings.get_int('cache/decode_width', 2048),
                   settings.get_str('cache/mode', CACHE_LOOKAHEAD),
                   settings.get_bool('cache/scrub_previews', True))


class Player(QtCore.QObject):
    frameChanged = Signal(int)
    framePresented = Signal(int)
    playbackPreviewPresented = Signal(int)
    playingChanged = Signal(bool)
    loaded = Signal()
    cacheChanged = Signal(object, object)
    bufferProgressChanged = Signal(int)
    errorText = Signal(str)

    def __init__(self, ffmpeg, surface, parent=None, cache_policy=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.surface = surface
        self.cache_policy = cache_policy or CacheSettings()
        self.info = None
        self.cache = None
        self.fps = 24.0
        self.frame_count = 1
        self.current_frame = 0
        self.in_frame = 0
        self.out_frame = 0
        self.playing = False
        self.speed = 1.0
        self.direction = 1
        self._scrub_direction = 1
        self._show_scrub_samples = False
        self._scrub_sample_frame = None
        self._reverse_proxy = False
        self._scrub_index = None
        self._scrub_index_timer = QtCore.QTimer(self)
        self._scrub_index_timer.setSingleShot(True)
        self._scrub_index_timer.setInterval(350)
        self._scrub_index_timer.timeout.connect(self._start_scrub_index)
        self._scrub_settle = QtCore.QTimer(self)
        self._scrub_settle.setSingleShot(True)
        self._scrub_settle.setInterval(75)
        self._scrub_settle.timeout.connect(self._settle_scrub)
        self.loop_mode = LOOP
        self.playback_policy = REALTIME
        self.volume = 1.0
        self.muted = False
        self._presented = None
        self._opened_at = None
        self.first_picture_ms = None
        self._anchor_frame = 0
        self._anchor_time = 0.0
        self._preroll = None
        self._audio = None
        self._audio_output = None
        self._audio_path = None
        self._audio_timer = QtCore.QTimer(self)
        self._audio_timer.setSingleShot(True)
        self._audio_timer.setInterval(180)
        self._audio_timer.timeout.connect(self._ensure_audio)
        self._timer = QtCore.QTimer(self)
        self._timer.setTimerType(QtCore.Qt.PreciseTimer)
        self._timer.setInterval(4)
        self._timer.timeout.connect(self._tick)

    # -- compatibility helpers -------------------------------------------
    @property
    def loop(self):
        return self.loop_mode != ONCE

    # -- loading ---------------------------------------------------------
    def load(self, info, audio_route=None):
        # A re-open of the unchanged test clip can reuse its temporary index.
        previous = self._scrub_index
        reuse = previous is not None and previous.matches(info) and self.cache_policy.scrub_previews
        if reuse:
            self._scrub_index = None
        self.stop_all()
        self._opened_at = time.perf_counter()
        self.first_picture_ms = None
        self.info = info
        self.fps = max(0.001, float(info.fps))
        self.frame_count = max(1, int(info.frame_count))
        self.current_frame = 0
        self._scrub_direction = 1
        self.in_frame, self.out_frame = 0, self.frame_count - 1
        self.surface.set_native_size(info.width, info.height)
        self.surface.clear()
        files = display_files(info)
        movie = None if files else info.path
        if movie and self.frame_count > 24 and self.cache_policy.scrub_previews:
            self._scrub_index = previous if reuse else ScrubIndex(self.ffmpeg, info)
        elif reuse:
            previous.close()
        self.cache = FrameCache(
            self.ffmpeg, self.frame_count, self.fps, info.width, info.height,
            files=files, movie=movie, budget_mb=self.cache_policy.cache_mb,
            decode_width=self.cache_policy.decode_width,
            mode=self.cache_policy.cache_mode,
            missing_policy=getattr(info, 'missing_policy', 'black'), parent=self)
        self._attach_cache()
        if movie and info.has_audio and HAVE_MULTIMEDIA is not False:
            self._audio_path = info.path
        self.seek(0)
        self.loaded.emit()

    def load_frames_source(self, source, fps, frame_count, width, height, info=None):
        """Play a prebuilt frame source (e.g. a playlist CompositeCache)."""
        self.stop_all()
        self._opened_at = time.perf_counter()
        self.first_picture_ms = None
        self.info = info
        self.fps = max(0.001, float(fps))
        self.frame_count = max(1, int(frame_count))
        self.current_frame = 0
        self._scrub_direction = 1
        self.in_frame, self.out_frame = 0, self.frame_count - 1
        self.surface.set_native_size(width, height)
        self.surface.clear()
        if hasattr(source, 'setParent'):
            source.setParent(self)
        self.cache = source
        self._attach_cache()
        self.seek(0)
        self.loaded.emit()

    def _attach_cache(self):
        self.cache.frameReady.connect(self._on_frame_ready)
        if hasattr(self.cache, 'scrubSample'):
            self.cache.scrubSample.connect(self._on_scrub_sample)
        self.cache.changed.connect(self.cacheChanged)
        self.cache.failed.connect(self._on_cache_failed)
        self.cache.set_range(self.in_frame, self.out_frame, self.loop)

    def _on_cache_failed(self, message):
        self._clear_scrub_preview()
        self.pause()
        self.errorText.emit(message)

    def _ensure_audio(self):
        self._audio_timer.stop()
        path, self._audio_path = self._audio_path, None
        if path is not None:
            self._build_audio(path)

    def _build_audio(self, path):
        try:
            api = multimedia()
            if not api['HAVE_MULTIMEDIA']:
                self.errorText.emit('QtMultimedia unavailable; picture playback still works.')
                return
            self._audio = api['QMediaPlayer'](self)
            if not IS_QT5 and api['QAudioOutput'] is not None:
                self._audio_output = api['QAudioOutput'](self)
                self._audio.setAudioOutput(self._audio_output)
                self._audio.setSource(QtCore.QUrl.fromLocalFile(path))
            else:
                self._audio.setMedia(api['QMediaContent'](QtCore.QUrl.fromLocalFile(path)))
            self._apply_volume()
        except Exception as exc:  # audio is optional; video still plays
            self._audio = None
            self.errorText.emit('Audio unavailable: {}'.format(exc))

    # -- transport -------------------------------------------------------
    def play(self):
        if self.cache is None or self.playing:
            return
        self._clear_scrub_preview()
        self._ensure_audio()
        self.direction = -1 if self.speed < 0 else 1
        if self.direction > 0 and self.current_frame >= self.out_frame:
            self.seek(self.in_frame)
        elif self.direction < 0 and self.current_frame <= self.in_frame:
            self.seek(self.out_frame)
        self._set_playing(True)
        if not self._start_reverse_preview():
            self.cache.focus(self.current_frame, self.direction)
            self._preroll = time.perf_counter()
        self._timer.start()
        self._tick()

    def pause(self):
        self._timer.stop()
        self._preroll = None
        self._set_playing(False)
        self._sync_audio(force=True)
        if self._reverse_proxy:
            self._finish_reverse_preview()
        elif self.cache is not None:
            self.cache.focus(self.current_frame, self.direction)
        if self._scrub_index is not None:
            self._scrub_index_timer.start()

    def toggle(self):
        self.pause() if self.playing else self.play()

    def scrub(self, frame, final=False):
        if self.cache is None:
            return
        frame = int(utils.clamp(int(frame), 0, self.frame_count - 1))
        if frame != self.current_frame:
            self._scrub_direction = 1 if frame > self.current_frame else -1
        self._show_scrub_samples = not final
        self._scrub_settle.stop()
        preview, image = None, None
        if not final and self._scrub_index is not None and not self.cache.has(frame):
            preview = self._scrub_index.read(frame, self._scrub_sample_frame)
            if preview is not None:
                image = QtGui.QImage.fromData(preview[1], 'JPEG')
                if image.isNull():
                    image = None
        self.seek(frame, scrub=True, final=final, preview_only=image is not None)
        if image is not None and self._show_scrub_samples and self.current_frame == frame:
            self._on_scrub_sample(preview[0], image)
            # Do not keep launching full-size seeks while an indexed drag is
            # moving. If the pointer rests, refine without waiting for release.
            self._scrub_settle.start()

    def _settle_scrub(self):
        cache = self.cache
        if (cache is not None and self._show_scrub_samples and not self.playing
                and not cache.has(self.current_frame)):
            cache.scrub_focus(self.current_frame, self._scrub_direction, True)

    def _can_use_reverse_preview(self):
        return (self.direction < 0 and self.loop_mode == LOOP
                and self.playback_policy == REALTIME
                and isinstance(self.cache, FrameCache) and self.cache.movie
                and self._scrub_index is not None and self._scrub_index.is_frame_complete()
                and self.info is not None and self.fps >= 48
                and max(self.info.width, self.info.height) >= 2560
                and hasattr(self.surface, 'set_playback_preview'))

    def _start_reverse_preview(self):
        if not self._can_use_reverse_preview():
            return False
        self._reverse_proxy = True
        self._preroll = None
        self.cache.set_active(False)
        self._restart_clock(self.current_frame)
        self._show_reverse_frame(self.current_frame)
        return True

    def _finish_reverse_preview(self):
        if not self._reverse_proxy:
            return
        self._reverse_proxy = False
        self._presented = None
        self._preroll = time.perf_counter() if self.playing else None
        if self.cache is not None:
            self.cache.resume_exact(self.current_frame, self.direction)

    def _show_reverse_frame(self, frame):
        sample = self._scrub_index.read(frame) if self._scrub_index is not None else None
        image = QtGui.QImage.fromData(sample[1], 'JPEG') if sample else QtGui.QImage()
        if image.isNull():
            self._finish_reverse_preview()
            return
        self._scrub_sample_frame = frame
        self.current_frame = frame
        self.surface.set_playback_preview(QtGui.QPixmap.fromImage(image), frame)
        if self._reverse_proxy:
            self.playbackPreviewPresented.emit(frame)
            self.frameChanged.emit(frame)

    def _start_scrub_index(self):
        if not self.playing and self._scrub_index is not None:
            self._scrub_index.start()

    def seek(self, frame, *, scrub=False, final=False, preview_only=False):
        if self.cache is None:
            return
        frame = int(utils.clamp(int(frame), 0, self.frame_count - 1))
        if self._reverse_proxy:
            self._restart_clock(frame)
            self._show_reverse_frame(frame)
            return
        previous = self.current_frame
        self.current_frame = frame
        if self.playing:
            self._preroll = time.perf_counter()
            self._mute_while_buffering(True)
        cache = self.cache
        # Cached scrubs present before doing any scheduling or cache painting.
        if scrub:
            if frame != self._presented:
                self._present(frame)
            if self.cache is not cache or self.current_frame != frame:
                return
            if not preview_only:
                focus = getattr(cache, 'scrub_focus', None)
                if focus is not None:
                    focus(frame, self._scrub_direction, final)
                else:
                    cache.focus(frame, self._scrub_direction)
        else:
            self._clear_scrub_preview()
            cache.focus(frame, self.direction)
            if self.cache is cache and self.current_frame == frame:
                self._present(frame)
        if (self.cache is cache and self.current_frame == frame and
                (not scrub or previous != frame)):
            self.frameChanged.emit(frame)

    def set_range(self, in_frame, out_frame):
        self.in_frame = int(utils.clamp(int(in_frame), 0, self.frame_count - 1))
        self.out_frame = int(utils.clamp(int(out_frame), self.in_frame, self.frame_count - 1))
        if self.cache is not None:
            self.cache.set_range(self.in_frame, self.out_frame, self.loop)
        if self.playing and not self.in_frame <= self.current_frame <= self.out_frame:
            self.seek(self.in_frame)

    def set_loop(self, enabled):
        self.set_loop_mode(LOOP if enabled else ONCE)

    def set_loop_mode(self, mode):
        self.loop_mode = mode if mode in (ONCE, LOOP, PING_PONG) else LOOP
        if self._reverse_proxy and not self._can_use_reverse_preview():
            self._finish_reverse_preview()
        if self.cache is not None:
            self.cache.set_range(self.in_frame, self.out_frame, self.loop)

    def set_speed(self, speed):
        self.speed = float(speed) or 1.0
        if self.playing:
            self.direction = -1 if self.speed < 0 else 1
            if self._reverse_proxy:
                if not self._can_use_reverse_preview():
                    self._finish_reverse_preview()
            elif not self._start_reverse_preview() and self.cache is not None:
                self.cache.focus(self.current_frame, self.direction)
                self._preroll = time.perf_counter()
            self._restart_clock(self.current_frame)
            self._sync_audio(force=True)

    def set_playback_policy(self, policy):
        self.playback_policy = PLAY_ALL if policy == PLAY_ALL else REALTIME
        if self._reverse_proxy and not self._can_use_reverse_preview():
            self._finish_reverse_preview()
        if self.playing:
            self._restart_clock(self.current_frame)

    def set_scrub_previews(self, enabled):
        self.cache_policy.scrub_previews = bool(enabled)
        if not enabled:
            self._finish_reverse_preview()
            self._scrub_index_timer.stop()
            if self._scrub_index is not None:
                self._scrub_index.close()
                self._scrub_index = None
        elif (self._scrub_index is None and isinstance(self.cache, FrameCache)
              and self.cache.movie and self.frame_count > 24):
            self._scrub_index = ScrubIndex(self.ffmpeg, self.info)
            if not self.playing:
                self._scrub_index_timer.start()

    def set_cache_mode(self, mode):
        self.cache_policy.cache_mode = mode
        if self.cache is not None:
            self.cache.set_mode(mode)

    def set_volume(self, value):
        self.volume = float(utils.clamp(float(value), 0.0, 1.0))
        self._apply_volume()

    def set_muted(self, muted):
        self.muted = bool(muted)
        self._apply_volume()

    def cached_ranges(self):
        return self.cache.cached_ranges() if self.cache is not None else []

    # -- clock -----------------------------------------------------------
    def _restart_clock(self, frame):
        self._anchor_frame = frame
        self._anchor_time = time.perf_counter()

    def _tick(self):
        if not self.playing or self.cache is None:
            return
        step = self.direction
        if self._reverse_proxy:
            elapsed = time.perf_counter() - self._anchor_time
            offset = int(elapsed * self.fps * abs(self.speed))
            span = max(1, self.out_frame - self.in_frame + 1)
            target = self.in_frame + (self._anchor_frame - self.in_frame - offset) % span
            if target != self.current_frame:
                self._show_reverse_frame(target)
            return
        if self._preroll is not None:
            # Hold image/audio at the requested frame until picture exists.
            # Give look-ahead a brief head start, but do not stall for a full cache.
            if not self.cache.has(self.current_frame):
                return
            # A small head start prevents a cold-start stall on large media;
            # already-buffered playback starts on this very tick.
            lead = min(6, max(2, round(self.fps * .10 * abs(self.speed))))
            ahead = self.cache.mode == CACHE_OFF or all(
                not self.in_frame <= n <= self.out_frame or self.cache.has(n)
                for n in (self.current_frame + step * i for i in range(1, lead + 1)))
            if not ahead and time.perf_counter() - self._preroll < (.75 if step < 0 else .15):
                return
            self._preroll = None
            self._restart_clock(self.current_frame)
            self._sync_audio(force=True)
            return
        if self.playback_policy == PLAY_ALL or step < 0:
            elapsed = time.perf_counter() - self._anchor_time
            if elapsed < 1.0 / (self.fps * abs(self.speed)):
                return
            target = self.current_frame + step
            if not self._wrap_ok(target):
                return
            target = self._wrapped(target)
            if not self.cache.has(target):
                # An exact reverse decode is silent. Do not advance its
                # clock past not-yet-decoded frames and repeatedly kill the
                # long-GOP seek that would supply them.
                if self.cache.mode == CACHE_OFF:
                    self.cache.focus(target, self.direction)
                self._mute_while_buffering(True)
                return
            self._mute_while_buffering(False)
            if step < 0 and self.playback_policy == REALTIME:
                # Keep the cadence, allowing small timer jitter to cancel
                # rather than rounding every step to another timer tick.
                now = time.perf_counter()
                interval = 1.0 / (self.fps * abs(self.speed))
                self._anchor_time = max(now - interval * .4, self._anchor_time + interval)
                self._anchor_frame = target
            else:
                self._restart_clock(target)
            self._advance(target)
            return
        elapsed = time.perf_counter() - self._anchor_time
        offset = int(elapsed * self.fps * abs(self.speed))
        target = self._anchor_frame + offset * step
        if target == self.current_frame:
            return
        if not self._wrap_ok(target):
            return
        wrapped = self._wrapped(target)
        if wrapped != target:
            self._restart_clock(wrapped)
            self._sync_audio(force=True)
        self._advance(wrapped)

    def _wrap_ok(self, target):
        """Handle reaching the range end; False when playback stopped."""
        if self.in_frame <= target <= self.out_frame:
            return True
        if self.loop_mode == ONCE:
            self._advance(self.out_frame if self.direction > 0 else self.in_frame)
            self.pause()
            return False
        return True

    def _wrapped(self, target):
        if self.in_frame <= target <= self.out_frame:
            return target
        if self.loop_mode == PING_PONG:
            self.direction = -self.direction
            self.speed = -self.speed
            self.cache.focus(self.current_frame, self.direction)
            self._sync_audio(force=True)
            return self.out_frame if target > self.out_frame else self.in_frame
        return self.in_frame if target > self.out_frame else self.out_frame

    def _advance(self, frame):
        self.current_frame = frame
        cache = self.cache
        follow = getattr(cache, 'follow', cache.focus)
        follow(frame, self.direction)
        if self.cache is cache and self.current_frame == frame:
            self._present(frame)
        if self.cache is cache and self.current_frame == frame:
            self.frameChanged.emit(frame)
        self._sync_audio()

    # -- presentation ----------------------------------------------------
    def _present(self, frame):
        cache = self.cache
        image = None if cache is None else cache.get(frame)
        if image is None:
            return False
        self._clear_scrub_preview(disable=False)
        if self._presented != frame:
            self.surface.set_display(QtGui.QPixmap.fromImage(image))
            if self.cache is not cache or self.current_frame != frame:
                return False
            self._presented = frame
            if self.first_picture_ms is None and self._opened_at is not None:
                self.first_picture_ms = round((time.perf_counter() - self._opened_at) * 1000)
                if self._scrub_index is not None:
                    self._scrub_index_timer.start()
                if self._audio_path is not None:
                    self._audio_timer.start()
            self.framePresented.emit(frame)
        return True

    def _on_scrub_sample(self, frame, image):
        if (not self._show_scrub_samples or self.playing or
                self.cache is None or self.cache.has(self.current_frame)):
            return
        previous = (self._scrub_sample_frame if self._scrub_sample_frame is not None
                    else self._presented)
        if previous is not None and abs(frame - self.current_frame) >= abs(previous - self.current_frame):
            return
        show_preview = getattr(self.surface, 'set_scrub_preview', None)
        if show_preview is not None:
            self._scrub_sample_frame = frame
            ruler = self.info.frame_mapping() if self.info is not None else None
            show_preview(QtGui.QPixmap.fromImage(image),
                         ruler.display_to_source(frame) if ruler else frame)

    def _clear_scrub_preview(self, disable=True):
        if disable:
            self._show_scrub_samples = False
            self._scrub_settle.stop()
        if self._scrub_sample_frame is not None:
            self._scrub_sample_frame = None
            self.surface.clear_scrub_preview()

    def _on_frame_ready(self, frame):
        if frame == self.current_frame and self._presented != frame:
            self._present(frame)

    def present_current(self):
        """Re-show the current frame (after a surface clear)."""
        self._presented = None
        self._present(self.current_frame)

    # -- audio -----------------------------------------------------------
    def _apply_volume(self):
        volume = 0.0 if self.muted else self.volume
        if self._audio_output is not None:
            self._audio_output.setVolume(volume)
        elif self._audio is not None:
            self._audio.setVolume(int(round(volume * 100)))

    def _mute_while_buffering(self, buffering):
        if self._audio is not None and buffering and self._audio_playing():
            self._audio.pause()

    def _audio_playing(self):
        state = (self._audio.playbackState() if hasattr(self._audio, 'playbackState')
                 else self._audio.state())
        kind = type(self._audio)
        return state == kind.PlayingState if hasattr(kind, 'PlayingState') \
            else state == kind.PlaybackState.PlayingState

    def _sync_audio(self, force=False):
        audio = self._audio
        if audio is None:
            return
        wants = (self.playing and self._preroll is None and
                 self.direction > 0 and abs(self.speed) <= 4)
        if not wants:
            if self._audio_playing():
                audio.pause()
            return
        target_ms = int(round(self.current_frame / self.fps * 1000.0))
        drift = abs(audio.position() - target_ms) / 1000.0
        if force or drift > AUDIO_DRIFT_SECONDS * max(1.0, abs(self.speed)):
            audio.setPlaybackRate(abs(self.speed))
            audio.setPosition(target_ms)
        if not self._audio_playing():
            audio.play()

    # -- lifecycle -------------------------------------------------------
    def _set_playing(self, value):
        if self.playing != value:
            self.playing = value
            self.playingChanged.emit(value)

    def stop_all(self, wait=True):
        self._reverse_proxy = False
        self._audio_timer.stop()
        self._audio_path = None
        self._clear_scrub_preview()
        self._scrub_index_timer.stop()
        if self._scrub_index is not None:
            self._scrub_index.close()
            self._scrub_index = None
        self._timer.stop()
        self._preroll = None
        self._set_playing(False)
        if self._audio is not None:
            self._audio.stop()
            self._audio.deleteLater()
            self._audio = None
        if self._audio_output is not None:
            self._audio_output.deleteLater()
            self._audio_output = None
        if self.cache is not None:
            self.cache.shutdown()
            self.cache.deleteLater()
            self.cache = None
        self._presented = None
        return True

    def shutdown(self):
        return self.stop_all()


def display_files(info):
    """One file per display frame for sequences and stills, else []."""
    files = list(getattr(info, 'sequence_files', None) or [])
    if not files:
        return [info.path] if utils.is_image(info.path) else []
    numbers = list(getattr(info, 'frame_numbers', None) or [])
    existing = list(getattr(info, 'sequence_source_frames', None) or [])
    policy = getattr(info, 'missing_policy', 'skip')
    if numbers and len(existing) == len(files) and len(numbers) > len(files):
        by_number, last, out = dict(zip(existing, files)), files[0], []
        for number in numbers:
            path = by_number.get(number)
            if path is None and policy == 'hold':
                path = last             # hold repeats the previous frame
            last = path or last
            out.append(path)            # None: black/checker/error slate
        return out
    return files
