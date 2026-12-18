# -*- coding: utf-8 -*-
"""Frame-addressed playback driven by the OpenRV-style FrameCache.

Exact frames come from the playback cache. Labelled navigation previews
are temporary and never become the committed review picture. Realtime playback follows the
wall clock (and skips frames the cache does not have yet); Play All Frames
waits for each frame. Movie audio plays through QMediaPlayer and is kept in
sync with the video clock; it is muted in reverse and while buffering.
"""
from __future__ import absolute_import

import math
import sys
import time

from ..core.qtcompat import QtCore, QtGui, Signal, Slot, multimedia, IS_QT5
from ..core import utils
from .cache import FrameCache, CACHE_LOOKAHEAD, CACHE_MODES, CACHE_OFF
from .scrub_index import ScrubIndex

REALTIME = 'realtime'
PLAY_ALL = 'play_all'
ONCE, LOOP, PING_PONG = 'once', 'loop', 'ping_pong'
AUDIO_DRIFT_SECONDS = 0.12
AUDIO_CHECK_SECONDS = .25
AUDIO_SOFT_DEADBAND_MS = 22
AUDIO_HARD_DRIFT_MS = 500
PCM_START_TIMEOUT = .12
JUMP_PREVIEW_WAIT = .55
JUMP_PREVIEW_POLL_MS = 26
FAST_PREVIEW_MIN_SPEED = 3.0
FAST_PREVIEW_MAX_FPS = 60.0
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
        self._seek_preview_target = None
        self._seek_preview_deadline = 0.0
        self._seek_preview_timer = QtCore.QTimer(self)
        self._seek_preview_timer.setSingleShot(True)
        self._seek_preview_timer.timeout.connect(self._try_seek_preview)
        self._reverse_proxy = False
        self._fast_proxy = False
        self._fast_cache = None
        self._fast_stride = 1
        self._fast_last = None
        self._fast_feed = None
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
        self._preroll_ready_at = None
        self._audio = None
        self._audio_output = None
        self._audio_path = None
        self._soundtrack = None
        self._soundtrack_source = None
        self._audio_only = False
        self._sound_file = None
        self._pcm_unavailable = False
        self._pcm_start = None
        self._audio_check_at = 0.0
        self._audio_timer = QtCore.QTimer(self)
        self._audio_timer.setSingleShot(True)
        self._audio_timer.setInterval(75)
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
            previous.cancel_keyframe()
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

    @Slot(str)
    def _on_cache_failed(self, message):
        self._clear_scrub_preview()
        self.pause()
        self.errorText.emit(message)

    def _ensure_audio(self):
        self._audio_timer.stop()
        if self.muted or self.volume <= 0 or self._audio_path is None:
            return
        path, self._audio_path = self._audio_path, None
        if sys.platform == 'darwin' and self.info is not None:
            # Giving AVFoundation the MP4 makes it decode the same picture
            # as FFmpeg. Feed it a soundtrack instead; the video path stays
            # unchanged and can start even while this worker prepares audio.
            from .soundtrack import SoundtrackJob
            job = SoundtrackJob(self.ffmpeg, self)
            self._soundtrack = job
            self._soundtrack_source = path
            job.ready.connect(self._soundtrack_finished)
            job.start(path, self.info.duration, int(self.info.audio.get('channels') or 2))
        else:
            self._build_audio(path)

    @Slot(str)
    def _soundtrack_finished(self, path):
        if self._soundtrack is not None:
            self._soundtrack_ready(self._soundtrack, self._soundtrack_source, path)

    def _soundtrack_ready(self, job, original, path):
        if job is not self._soundtrack:
            return
        if path:
            self._audio_only = True
            self._sound_file = path
            self._build_audio(path)
            self._sync_audio(force=True)
        else:
            self.errorText.emit('Audio-only preparation failed; using the original audio route.')
            if not self.muted and self.volume > 0:
                self._build_audio(original)
                self._sync_audio(force=True)
            else:
                # A fallback is only used if the user later enables audio.
                self._audio_path = original

    def _prefer_pcm(self):
        return (IS_QT5 and sys.platform == 'darwin' and not self._pcm_unavailable
                and self._sound_file is not None and self._sound_file.endswith('.wav')
                and abs(abs(self.speed) - 1.0) < .001)

    def _change_audio_route(self):
        if self._audio is not None and self._sound_file is not None:
            if bool(getattr(type(self._audio), 'is_pcm', False)) != self._prefer_pcm():
                self._close_audio_device()
                self._build_audio(self._sound_file)

    def _build_audio(self, path):
        if self._prefer_pcm():
            pcm = None
            try:
                from .pcm_audio import PcmAudio
                pcm = PcmAudio(path, self)
                if self.playing or self.muted or pcm.prime():
                    self._audio = pcm
                    self._audio_check_at = 0.0
                    self._apply_volume()
                    return
            except (ImportError, OSError, RuntimeError, ValueError):
                pass
            if pcm is not None:
                pcm.stop()
                pcm.deleteLater()
            self._pcm_unavailable = True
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
            self._audio_check_at = 0.0
            self._apply_volume()
            self._audio.durationChanged.connect(self._audio_duration_changed)
        except Exception as exc:  # audio is optional; video still plays
            self._audio = None
            self.errorText.emit('Audio unavailable: {}'.format(exc))

    def _audio_duration_changed(self, duration):
        if duration > 0:
            self._sync_audio(force=True)

    # -- transport -------------------------------------------------------
    def play(self):
        if self.cache is None or self.playing:
            return
        self.direction = -1 if self.speed < 0 else 1
        if self.direction > 0 and self._audio_path is not None:
            self._audio_timer.start(0)
        if self.direction > 0 and self.current_frame >= self.out_frame:
            self.seek(self.in_frame)
        elif self.direction < 0 and self.current_frame <= self.in_frame:
            self.seek(self.out_frame)
        if self._seek_preview_target != self.current_frame:
            self._clear_scrub_preview()
        self._begin_preroll()
        self._set_playing(True)
        if not self._start_reverse_preview() and not self._start_fast_preview():
            # A seek immediately followed by Play already focused the exact
            # decoder. Keep that request and its visible preview in flight.
            if self._seek_preview_target != self.current_frame:
                self.cache.focus(self.current_frame, self.direction)
        self._timer.start()
        self._tick()

    def pause(self):
        self._pcm_start = None
        self._timer.stop()
        self._preroll = None
        self._set_playing(False)
        self._sync_audio(force=True)
        if self._fast_proxy:
            self._finish_fast_preview()
        elif self._reverse_proxy:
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
        if not final and self._seek_preview_target is not None:
            self._clear_scrub_preview()
        first_press = not self._show_scrub_samples
        self._show_scrub_samples = not final
        self._scrub_settle.stop()
        preview, image, held_preview = None, None, False
        if (not final and not self.playing and self._scrub_index is not None
                and not self.cache.has(frame)):
            self._scrub_index.start()
            preview = self._scrub_index.read_near(frame)
            if preview is not None:
                held_preview = preview[0] == self._scrub_sample_frame
                if not held_preview:
                    image = QtGui.QImage.fromData(preview[1], 'JPEG')
                    if image.isNull():
                        image = None
        has_preview = held_preview or image is not None
        if not has_preview and (first_press or final):
            self._favor_source_seek(frame)
        self.seek(frame, scrub=True, final=final, preview_only=has_preview)
        if has_preview and not self.playing and self._show_scrub_samples and self.current_frame == frame:
            if image is not None:
                self._on_scrub_sample(preview[0], image)
            # Start the first exact lookup on the next Qt turn, after the
            # preview has had a chance to paint. During a drag, only warm
            # the frame the artist lingers on instead of chasing every move.
            self._scrub_settle.start(0 if first_press else 35)

    def _begin_seek_preview(self, frame):
        """Prime a labelled preview for a paused jump, not the exact cache."""
        index = self._scrub_index
        if (self.playing or self._presented is None or index is None
                or self.info is None or max(self.info.width, self.info.height) < 2560
                or self.cache is None or self.cache.has(frame)
                or not hasattr(self.surface, 'set_seek_preview')):
            return
        self._favor_source_seek(frame)
        self._seek_preview_target = frame
        self._seek_preview_deadline = time.monotonic() + JUMP_PREVIEW_WAIT
        if not self._try_seek_preview():
            index.request_keyframe(frame)

    def _try_seek_preview(self):
        target = self._seek_preview_target
        index = self._scrub_index
        if (target is None or index is None or (self.playing and self._preroll is None)
                or self.cache is None or self.current_frame != target
                or self.cache.has(target)):
            return
        # The keyframe pass supplies an approximate picture before the dense
        # index is available. Label its actual frame; do not imply it is exact.
        samples = (index.read_near(target, anchor_distance_seconds=2.0),
                   index.jump_sample(target))
        sample = min((s for s in samples if s is not None),
                     key=lambda s: abs(s[0] - target), default=None)
        if (sample is not None and
                abs(sample[0] - target) <= 2 * self.fps and
                abs(sample[0] - target) < abs(self._presented - target)):
            frame, encoded = sample
            image = QtGui.QImage.fromData(encoded, 'JPEG')
            if not image.isNull():
                ruler = self.info.frame_mapping()
                self._scrub_sample_frame = frame
                self.surface.set_seek_preview(QtGui.QPixmap.fromImage(image),
                    ruler.display_to_source(frame), ruler.display_to_source(target))
                index.cancel_keyframe()
                return True
        if time.monotonic() < self._seek_preview_deadline:
            self._seek_preview_timer.start(JUMP_PREVIEW_POLL_MS)
        else:
            index.cancel_keyframe()
        return False

    def _favor_source_seek(self, frame):
        if (not self.playing and self._scrub_index is not None
                and not self.cache.has(frame)):
            self._scrub_index.defer_dense_decode()

    def _settle_scrub(self):
        cache = self.cache
        if (cache is not None and self._show_scrub_samples and not self.playing
                and not cache.has(self.current_frame)):
            self._favor_source_seek(self.current_frame)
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
        self._end_preroll()
        if self.playing:
            self._begin_preroll()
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

    def _can_use_fast_preview(self):
        return (self.speed >= FAST_PREVIEW_MIN_SPEED and self.direction > 0
                and self.playback_policy == REALTIME and self.loop_mode != PING_PONG
                and self.info is not None and isinstance(self.cache, FrameCache)
                and self.cache.movie and hasattr(self.surface, 'set_fast_preview'))

    def _start_fast_preview(self):
        if not self._can_use_fast_preview():
            return False
        self._fast_proxy = True
        self._fast_stride = max(1, math.ceil(self.fps * self.speed / FAST_PREVIEW_MAX_FPS - 1e-6))
        self._fast_last = None
        self._fast_feed = None
        self._begin_preroll()
        self.cache.set_active(False)
        index = self._scrub_index
        if index is None or not index.is_frame_complete():
            stride = self._fast_stride
            preview = FrameCache(
                self.ffmpeg, (self.frame_count + stride - 1) // stride,
                self.fps / stride, self.info.width, self.info.height,
                movie=self.cache.movie, budget_mb=64, decode_width=480,
                parent=self, source_stride=stride)
            preview.failed.connect(lambda message, source=preview:
                self._on_fast_failure(source, message))
            self._fast_cache = preview
            preview.set_range(self.in_frame // stride, self.out_frame // stride, self.loop)
            self._fast_feed = self.current_frame // stride
            preview.focus(self._fast_feed, 1)
        return True

    def _stop_fast_cache(self):
        preview, self._fast_cache = self._fast_cache, None
        self._fast_proxy = False
        self._fast_last = self._fast_feed = None
        if preview is not None:
            preview.dispose()

    def _finish_fast_preview(self):
        self._stop_fast_cache()
        self._presented = None
        self._end_preroll()
        if self.playing:
            self._begin_preroll()
        if self.cache is not None:
            self.cache.resume_exact(self.current_frame, self.direction)
            self._present(self.current_frame)

    def _on_fast_failure(self, source, error):
        if source is self._fast_cache:
            self._finish_fast_preview()
            self.errorText.emit('Fast preview unavailable: ' + error)

    def _show_fast_picture(self, target):
        stride = self._fast_stride
        slot = target // stride
        preview = self._fast_cache
        if preview is None:
            index = self._scrub_index
            if index is None:
                return False
            sample = slot * stride
            if sample == self._fast_last:
                return True
            picture = index.read(sample)
            image = QtGui.QImage.fromData(picture[1], 'JPEG') if picture else QtGui.QImage()
        else:
            # Never keep re-seeking a decoder which is only a few samples late.
            # Let it stream towards the playhead, drawing the newest ready image.
            last = self._fast_last // stride if self._fast_last is not None else self._fast_feed
            sample_slot = next((value for value in range(slot, max(last, slot - 16) - 1, -1)
                                if preview.has(value)), None)
            feed = slot if sample_slot is not None else min(slot, max(self._fast_feed, last + 1))
            if feed != self._fast_feed:
                self._fast_feed = feed
                preview.follow(feed, 1)
            if sample_slot is None:
                return False
            sample = sample_slot * stride
            if sample == self._fast_last:
                return True
            image = preview.get(sample_slot)
        if image is None or image.isNull():
            return False
        self._clear_scrub_preview()
        self._scrub_sample_frame = sample
        self._fast_last = sample
        ruler = self.info.frame_mapping()
        self.surface.set_fast_preview(QtGui.QPixmap.fromImage(image),
                                      ruler.display_to_source(sample), self.speed)
        self.playbackPreviewPresented.emit(sample)
        return True

    def _tick_fast(self):
        if self._preroll is not None:
            self._show_fast_picture(self.current_frame)
            preview = self._fast_cache
            stride = self._fast_stride
            slot = self.current_frame // stride
            if self._fast_last is None or (preview is not None and any(
                    not preview.has(n) for n in range(slot, min(self.out_frame // stride, slot + 6) + 1))
                    and time.perf_counter() - self._preroll < .70):
                return
            self._preroll = None
            self._restart_clock(self.current_frame)
            self._sync_audio(force=True, align_start=True)
            return
        if self._pcm_start is not None and not self._align_pcm_start():
            return
        elapsed = time.perf_counter() - self._anchor_time
        target = self._anchor_frame + int(elapsed * self.fps * self.speed)
        if target > self.out_frame:
            if self.loop_mode == ONCE:
                self.current_frame = self.out_frame
                self.pause()
                self.frameChanged.emit(self.current_frame)
            else:
                self.seek(self.in_frame)
            return
        if target == self.current_frame:
            return
        if not self._show_fast_picture(target):
            # If input truly cannot keep up, rebuffer instead of letting the
            # timecode race off while a single stagnant picture is shown.
            if self._fast_last is None or target - self._fast_last > self._fast_stride * 6:
                self.current_frame = max(self.in_frame, self._fast_last
                                         if self._fast_last is not None else self.current_frame)
                self._begin_preroll()
                self._sync_audio(force=True)
                return
        self.current_frame = target
        self.frameChanged.emit(target)
        self._sync_audio()

    def _start_scrub_index(self):
        if (not self.playing and self._scrub_index is not None
                and self._seek_preview_target is None):
            self._scrub_index.start()

    def seek(self, frame, *, scrub=False, final=False, preview_only=False):
        self._pcm_start = None
        if self.cache is None:
            return
        frame = int(utils.clamp(int(frame), 0, self.frame_count - 1))
        if self._fast_proxy:
            self.current_frame = frame
            self._stop_fast_cache()
            self._start_fast_preview()
            self._sync_audio(force=True)
            self.frameChanged.emit(frame)
            self._tick_fast()
            return
        if self._reverse_proxy:
            self._restart_clock(frame)
            self._show_reverse_frame(frame)
            return
        previous = self.current_frame
        self.current_frame = frame
        if self.playing:
            self._begin_preroll()
            self._mute_while_buffering(True)
        cache = self.cache
        # Cached scrubs present before doing any scheduling or cache painting.
        if scrub:
            if frame != self._presented:
                self._present(frame)
            if self.cache is not cache or self.current_frame != frame:
                return
            if final:
                self._clear_scrub_preview(disable=False)
                self._begin_seek_preview(frame)
            if not preview_only:
                focus = getattr(cache, 'scrub_focus', None)
                if focus is not None:
                    focus(frame, self._scrub_direction, final)
                else:
                    cache.focus(frame, self._scrub_direction)
        else:
            self._clear_scrub_preview()
            if abs(frame - previous) > 1:
                self._begin_seek_preview(frame)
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
        if self._fast_cache is not None:
            stride = self._fast_stride
            self._fast_cache.set_range(self.in_frame // stride, self.out_frame // stride, self.loop)
        if self.playing and not self.in_frame <= self.current_frame <= self.out_frame:
            self.seek(self.in_frame)

    def set_loop(self, enabled):
        self.set_loop_mode(LOOP if enabled else ONCE)

    def set_loop_mode(self, mode):
        self.loop_mode = mode if mode in (ONCE, LOOP, PING_PONG) else LOOP
        if self._reverse_proxy and not self._can_use_reverse_preview():
            self._finish_reverse_preview()
        if self._fast_proxy and not self._can_use_fast_preview():
            self._finish_fast_preview()
        if self.cache is not None:
            self.cache.set_range(self.in_frame, self.out_frame, self.loop)
        if self._fast_cache is not None:
            stride = self._fast_stride
            self._fast_cache.set_range(self.in_frame // stride, self.out_frame // stride, self.loop)

    def set_speed(self, speed):
        value = float(speed) or 1.0
        if value == self.speed:
            self._change_audio_route()
            return
        self._pcm_start = None
        self.speed = value
        self._change_audio_route()
        if self.playing and self.speed > 0 and self._audio_path is not None:
            self._audio_timer.start(0)
        if self.playing:
            self.direction = -1 if self.speed < 0 else 1
            if self._fast_proxy:
                self._stop_fast_cache()
                if not self._start_fast_preview() and not self._start_reverse_preview():
                    self._finish_fast_preview()
            elif self._reverse_proxy:
                if not self._can_use_reverse_preview():
                    self._finish_reverse_preview()
                    self._start_fast_preview()
            elif (not self._start_reverse_preview() and not self._start_fast_preview()
                  and self.cache is not None):
                self.cache.focus(self.current_frame, self.direction)
                self._begin_preroll()
            self._restart_clock(self.current_frame)
            self._sync_audio(force=True)

    def set_playback_policy(self, policy):
        self.playback_policy = PLAY_ALL if policy == PLAY_ALL else REALTIME
        if self._fast_proxy and not self._can_use_fast_preview():
            self._finish_fast_preview()
        if self._reverse_proxy and not self._can_use_reverse_preview():
            self._finish_reverse_preview()
        if self.playing:
            if not self._fast_proxy and not self._reverse_proxy:
                self._start_fast_preview()
            self._restart_clock(self.current_frame)

    def set_scrub_previews(self, enabled):
        self.cache_policy.scrub_previews = bool(enabled)
        if not enabled:
            rebuild_fast = self._fast_proxy and self._fast_cache is None
            self._finish_reverse_preview()
            if not self._fast_proxy:
                self._clear_scrub_preview()
            self._scrub_index_timer.stop()
            if self._scrub_index is not None:
                self._scrub_index.close()
                self._scrub_index = None
            if rebuild_fast:
                self._stop_fast_cache()
                self._start_fast_preview()
                self._sync_audio(force=True)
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
        level = float(utils.clamp(float(value), 0.0, 1.0))
        crossed_silence = (self.volume <= 0) != (level <= 0)
        self.volume = level
        self._apply_volume()
        if crossed_silence:
            self._audio_audibility_changed()

    def set_muted(self, muted):
        muted = bool(muted)
        if self.muted != muted:
            self.muted = muted
            self._apply_volume()
            self._audio_audibility_changed()

    def _audio_audibility_changed(self):
        self._sync_audio(force=True)
        if not self.muted and self.volume > 0 and self._audio_path is not None:
            self._audio_timer.start(0)
        elif self._audio_timer.isActive():
            self._audio_timer.stop()

    def cached_ranges(self):
        return self.cache.cached_ranges() if self.cache is not None else []

    # -- clock -----------------------------------------------------------
    def _begin_preroll(self):
        self._preroll = time.perf_counter()
        self._preroll_ready_at = None

    def _end_preroll(self):
        self._preroll = None
        self._preroll_ready_at = None

    def _restart_clock(self, frame):
        self._anchor_frame = frame
        self._anchor_time = time.perf_counter()

    def _tick(self):
        if not self.playing or self.cache is None:
            return
        step = self.direction
        if self._fast_proxy:
            self._tick_fast()
            return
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
            now = time.perf_counter()
            if self._preroll_ready_at is None:
                self._preroll_ready_at = now
            # A long seek must not spend all of the forward runway budget
            # before its first exact picture even exists.
            deadline = (self._preroll + .75 if step < 0 else self._preroll_ready_at + .085)
            if not ahead and now < deadline:
                return
            self._end_preroll()
            self._restart_clock(self.current_frame)
            self._sync_audio(force=True, align_start=True)
            return
        if self._pcm_start is not None and not self._align_pcm_start():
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
        if (wrapped == target and self._presented is not None
                and target - self._presented > max(5, int(self.fps * .12))
                and not self.cache.has(wrapped)):
            self.current_frame = min(self.out_frame, self._presented + 1)
            self._begin_preroll()
            self._mute_while_buffering(True)
            self.cache.follow(self.current_frame, self.direction)
            self.frameChanged.emit(self.current_frame)
            return
        if wrapped != target:
            self._restart_clock(wrapped)
        self._advance(wrapped, force_audio=wrapped != target)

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

    def _advance(self, frame, force_audio=False):
        self.current_frame = frame
        cache = self.cache
        follow = getattr(cache, 'follow', cache.focus)
        follow(frame, self.direction)
        if self.cache is cache and self.current_frame == frame:
            self._present(frame)
        if self.cache is cache and self.current_frame == frame:
            self.frameChanged.emit(frame)
        self._sync_audio(force=force_audio)

    # -- presentation ----------------------------------------------------
    def _present(self, frame):
        cache = self.cache
        image = None if cache is None else cache.get(frame)
        if image is None:
            return False
        waiting_for_jump = self._seek_preview_target is not None
        self._clear_scrub_preview(disable=False)
        if waiting_for_jump and self._scrub_index is not None and not self.playing:
            self._scrub_index_timer.start(125)
        if self._presented != frame:
            self.surface.set_display(QtGui.QPixmap.fromImage(image))
            if self.cache is not cache or self.current_frame != frame:
                return False
            self._presented = frame
            if self.first_picture_ms is None and self._opened_at is not None:
                self.first_picture_ms = round((time.perf_counter() - self._opened_at) * 1000)
                if self._scrub_index is not None:
                    delay = 125 if self._scrub_index.has_early_pass else 350
                    self._scrub_index_timer.start(delay)
                if self._audio_path is not None and not self.muted and self.volume > 0:
                    self._audio_timer.start(75)
            self.framePresented.emit(frame)
        return True

    @Slot(int, object)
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
        if self._seek_preview_target is not None:
            self._seek_preview_target = None
            if self._scrub_index is not None:
                self._scrub_index.cancel_keyframe()
        self._seek_preview_timer.stop()
        if disable:
            self._show_scrub_samples = False
            self._scrub_settle.stop()
        if self._scrub_sample_frame is not None:
            self._scrub_sample_frame = None
            self.surface.clear_scrub_preview()

    @Slot(int)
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
        if getattr(kind, 'is_pcm', False):
            return state == self._audio.PlayingState
        return state == kind.PlayingState if hasattr(kind, 'PlayingState') \
            else state == kind.PlaybackState.PlayingState

    def _align_pcm_start(self):
        """Start the video clock when the device starts consuming PCM."""
        audio, target, deadline = self._pcm_start
        now = time.perf_counter()
        if audio is self._audio and not self.muted and self.volume > 0 and self.direction > 0:
            progress_ms = audio.position() - target
            if progress_ms <= 0 and now < deadline:
                return False
            self._anchor_time = now - utils.clamp(progress_ms / 1000, 0.0, PCM_START_TIMEOUT)
            self._anchor_frame = self.current_frame
        else:
            self._restart_clock(self.current_frame)
        self._pcm_start = None
        return True

    def _sync_audio(self, force=False, align_start=False):
        audio = self._audio
        if audio is None:
            return
        wants = (self.playing and self._preroll is None and not self.muted and
                 self.volume > 0 and self.direction > 0 and abs(self.speed) <= 4)
        if not wants:
            if force and self._audio_playing():
                audio.pause()
            return
        now = time.monotonic()
        if not force and now < self._audio_check_at:
            return
        self._audio_check_at = now + AUDIO_CHECK_SECONDS
        target_ms = int(round(self.current_frame / self.fps * 1000.0))
        if audio.duration() <= 0 or target_ms >= audio.duration():
            # No second player at the audio tail, nor repeated seeks before
            # AVFoundation has finished opening the track.
            if self._audio_playing():
                audio.pause()
            return
        running = self._audio_playing()
        speed = abs(self.speed)
        skew_ms = target_ms - audio.position()
        hard_drift = (AUDIO_HARD_DRIFT_MS if self._audio_only and speed <= 2 else
                      1000 * AUDIO_DRIFT_SECONDS * max(1.0, speed))
        if force or not running or abs(skew_ms) > hard_drift:
            self._set_audio_rate(audio, speed)
            audio.setPosition(target_ms)
        elif self._audio_only and speed <= 2 and not getattr(type(audio), 'is_pcm', False):
            # Frequent AVFoundation seeks make a lagging audio clock stall
            # again. Keep it running and gently pull it back into alignment.
            correction = (utils.clamp(skew_ms / 1300.0, -.06, .06)
                          if abs(skew_ms) > AUDIO_SOFT_DEADBAND_MS else 0.0)
            self._set_audio_rate(audio, speed * (1.0 + correction))
        if not running:
            started = audio.play()
            if getattr(type(audio), 'is_pcm', False):
                if started and align_start:
                    self._pcm_start = (audio, target_ms, time.perf_counter() + PCM_START_TIMEOUT)
                elif not started:
                    self._pcm_unavailable = True
                    self._change_audio_route()
                    if self._audio is not audio:
                        self._sync_audio(force=True)

    @staticmethod
    def _set_audio_rate(audio, rate):
        if abs(audio.playbackRate() - rate) > .005:
            audio.setPlaybackRate(rate)

    # -- lifecycle -------------------------------------------------------
    def _set_playing(self, value):
        if self.playing != value:
            self.playing = value
            self.playingChanged.emit(value)

    def _close_audio_device(self):
        self._pcm_start = None
        if self._audio is not None:
            audio, self._audio = self._audio, None
            try:
                audio.durationChanged.disconnect(self._audio_duration_changed)
            except RuntimeError:
                pass
            audio.stop()
            # Detach the native asset before its private file is removed.
            if hasattr(audio, 'setSource'):
                audio.setSource(QtCore.QUrl())
            elif not getattr(type(audio), 'is_pcm', False):
                api = multimedia()
                audio.setMedia(api['QMediaContent']())
            audio.deleteLater()
        if self._audio_output is not None:
            self._audio_output.deleteLater()
            self._audio_output = None

    def stop_all(self, wait=True):
        self._reverse_proxy = False
        self._audio_timer.stop()
        self._audio_path = None
        self._audio_only = False
        self._sound_file = None
        self._pcm_unavailable = False
        self._stop_fast_cache()
        self._clear_scrub_preview()
        self._scrub_index_timer.stop()
        if self._scrub_index is not None:
            self._scrub_index.close()
            self._scrub_index = None
        self._timer.stop()
        self._preroll = None
        self._set_playing(False)
        self._close_audio_device()
        if self._soundtrack is not None:
            job, self._soundtrack = self._soundtrack, None
            self._soundtrack_source = None
            job.ready.disconnect(self._soundtrack_finished)
            job.close()
            job.deleteLater()
        if self.cache is not None:
            cache, self.cache = self.cache, None
            if isinstance(cache, FrameCache):
                cache.dispose()
            else:
                cache.shutdown()
                cache.deleteLater()
        self._presented = None
        return True

    def unload(self):
        """Release media while preserving playback preferences for the next load."""
        self.stop_all()
        self.info = None
        self.fps = 24.0
        self.frame_count = 1
        self.current_frame = self.in_frame = self.out_frame = 0
        self._opened_at = self.first_picture_ms = None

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
