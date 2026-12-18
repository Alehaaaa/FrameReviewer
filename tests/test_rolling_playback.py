"""Moving-window policy plus optional real Qt/FFmpeg playback regressions."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

# Install the framereviewer package alias even if the checkout is named
# FrameReviewer (or these tests are run directly).
from test_media_environment import ROOT  # noqa: F401
from framereviewer.media.ffmpeg import media_environment, probe
from framereviewer.media.background import LatestMediaWork
from framereviewer.playback.cache_window import planned_frames

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from framereviewer.core.qtcompat import QtGui, QtWidgets
except ImportError:
    QtGui = QtWidgets = None

FFMPEG, FFPROBE = shutil.which('ffmpeg'), shutil.which('ffprobe')


class WindowPolicyTests(unittest.TestCase):
    def test_ahead_first_small_trail_and_memory_limit(self):
        args = (200, 1, 0, 999, 1000, 24, 48, 'lookahead', True)
        resident = planned_frames(*args)
        prefetch = planned_frames(*args, prefetch_only=True)
        self.assertEqual(prefetch, list(range(200, 236)))
        self.assertEqual(set(resident), set(range(188, 236)))
        self.assertEqual(planned_frames(200, 1, 0, 999, 1000, 24, 1,
                                        'lookahead', True), [200])

    def test_reverse_wrap_and_seek_beyond_marks(self):
        window = planned_frames(101, -1, 100, 200, 1000, 24, 12,
                                'lookahead', True, prefetch_only=True)
        self.assertEqual(window[:4], [101, 100, 200, 199])
        window = planned_frames(400, 1, 100, 200, 1000, 24, 12,
                                'lookahead', True)
        self.assertEqual(window[0], 400)
        self.assertTrue(all(390 < frame < 415 for frame in window))

    def test_explicit_region_and_off(self):
        args = (103, 1, 100, 109, 1000, 24, 30)
        self.assertEqual(set(planned_frames(*args, 'region', True)),
                         set(range(100, 110)))
        self.assertEqual(planned_frames(*args, 'off', True), [103])

    def test_latest_probe_replaces_queued_open_and_disregards_stale_result(self):
        entered, release = threading.Event(), threading.Event()
        calls = []

        def fake(path, pattern):
            calls.append(path)
            if path == 'slow':
                entered.set()
                release.wait(3)
            return path

        worker = LatestMediaWork(fake)
        self.addCleanup(worker.close)
        self.addCleanup(release.set)
        worker.submit(1, 'slow', None)
        self.assertTrue(entered.wait(1))
        worker.submit(2, 'skipped', None)
        worker.submit(3, 'latest', None)
        release.set()
        deadline = time.monotonic() + 3
        result = None
        while result is None and time.monotonic() < deadline:
            result, _ = worker.poll()
            time.sleep(.002)
        self.assertEqual(result, (3, 'latest', None))
        self.assertEqual(calls, ['slow', 'latest'])


@unittest.skipUnless(QtWidgets and FFMPEG and FFPROBE,
                     'PySide and FFmpeg/ffprobe are required')
class RealPlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.path = str(Path(folder.name) / 'numbered.mkv')
        # Lossless fixture: each of the 480 frames has its index in red/green.
        frames = b''.join(bytes((i % 256, i // 256, 40)) * (96 * 54)
                          for i in range(480))
        subprocess.run([FFMPEG, '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                        '-s', '96x54', '-r', '24', '-i', 'pipe:0', '-f', 'lavfi',
                        '-i', 'sine=frequency=9500:sample_rate=48000:duration=20.3', '-c:v', 'ffv1',
                        '-pix_fmt', 'bgr0', '-c:a', 'pcm_s16le', cls.path],
                       env=media_environment(), input=frames, check=True, timeout=30)
        cls.info = probe(FFPROBE, QtGui.QImageReader, cls.path)

    def until(self, condition, timeout=4):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.002)
        self.assertTrue(condition())

    def new_cache(self):
        from framereviewer.playback.cache import FrameCache
        cache = FrameCache(FFMPEG, self.info.frame_count, 24, 96, 54, movie=self.path)
        self.addCleanup(cache.shutdown)
        return cache

    def assert_picture(self, cache, frame):
        self.until(lambda: cache.has(frame))
        color = cache.get(frame).pixelColor(0, 0)
        self.assertEqual((color.red(), color.green()), (frame % 256, frame // 256))

    def test_movie_probe_preserves_audio_and_video_metadata(self):
        self.assertEqual((self.info.width, self.info.height), (96, 54))
        self.assertEqual(self.info.frame_count, 480)
        self.assertEqual(self.info.audio['channels'], 1)
        self.assertEqual(int(self.info.audio['sample_rate']), 48000)
        self.assertIs(self.info.frame_mapping(), self.info.frame_mapping())

    def test_forward_reuses_decoder_and_drops_stale_frames(self):
        from framereviewer.playback.cache import PENDING_FRAMES
        cache = self.new_cache()
        cache.focus(0)
        # Keep GUI from draining briefly: decoder output is bounded too.
        time.sleep(.25)
        self.assertLessEqual(len(cache._pending), PENDING_FRAMES)
        self.assert_picture(cache, 0)
        initial_decoder = cache._decoder
        for i in range(1, 125):
            cache.focus(i)
            self.assert_picture(cache, i)
        self.assertIs(cache._decoder, initial_decoder)
        self.assertFalse(cache.has(0))
        self.assertLessEqual(len(cache._frames), 96)
        self.assertEqual(set(cache._frames) - set(cache.wanted()), set())

    def test_cache_delivery_is_queued_and_quiet_after_frames_arrive(self):
        from framereviewer.core.qtcompat import QtCore
        from framereviewer.playback.cache import FrameCache, CACHE_OFF
        seen, wakes = [], []

        class ObservedCache(FrameCache):
            def _flush_delivered(self):
                wakes.append(True)
                super()._flush_delivered()

        cache = ObservedCache(FFMPEG, self.info.frame_count, 24, 96, 54,
                              movie=self.path, mode=CACHE_OFF)
        self.addCleanup(cache.dispose)
        cache.frameReady.connect(
            lambda frame: seen.append((frame, QtCore.QThread.currentThread() == self.app.thread())))
        cache.focus(390)
        self.until(lambda: cache.has(390))
        self.assertIn((390, True), seen)
        self.until(lambda: cache._decoder is None)
        self.app.processEvents()
        before = len(wakes)
        until = time.monotonic() + .10
        while time.monotonic() < until:
            self.app.processEvents()
            time.sleep(.002)
        self.assertEqual(len(wakes), before)
        cache.focus(8)
        self.until(lambda: cache.has(8))
        self.assertIn((8, True), seen)

    def test_cache_disposal_waits_for_decoder_retirement(self):
        from framereviewer.core.qtcompat import QtCore
        from framereviewer.playback.cache import FrameCache

        owner = QtCore.QObject()
        cache = FrameCache(FFMPEG, self.info.frame_count, 24, 96, 54, parent=owner)
        worker = object()
        cache._movie_workers.add(worker)
        destroyed = []
        cache.destroyed.connect(lambda: destroyed.append(True))
        cache.dispose()
        owner.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        self.assertEqual(destroyed, [])
        self.assertIs(cache.parent(), self.app)
        with cache._condition:
            cache._movie_workers.discard(worker)

        def retired():
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
            return bool(destroyed)

        self.until(retired)
        self.assertEqual(destroyed, [True])

    def test_rapid_seek_reverse_and_marked_wrap_are_frame_accurate(self):
        cache = self.new_cache()
        cache.focus(10)
        cache.focus(190)
        cache.focus(360, -1)
        self.assert_picture(cache, 360)
        self.assert_picture(cache, 359)
        self.assertFalse(cache.has(10))
        self.assertFalse(cache.has(190))
        cache.set_range(270, 283, loop=True)
        cache.focus(281)
        self.assert_picture(cache, 281)
        self.assert_picture(cache, 270)
        self.assertFalse(cache.has(360))
        self.assertTrue(all(270 <= a <= b <= 283 for a, b in cache.cached_ranges()))

    def test_truncated_tail_does_not_respawn_forever(self):
        cache = self.new_cache()
        cache.frame_count = 500
        errors = []
        cache.failed.connect(errors.append)
        cache.set_range(460, 499, loop=False)
        cache.focus(479)
        self.assert_picture(cache, 479)
        self.until(lambda: bool(errors))
        generation = cache._generation
        for _ in range(20):
            self.app.processEvents()
            time.sleep(.005)
        self.assertEqual(cache._generation, generation)
        self.assertEqual(len(errors), 1)

    def test_image_sequence_cache_and_thumbnail_worker_follow_source(self):
        from framereviewer.playback.cache import FrameCache
        from framereviewer.playback.thumbnails import ThumbnailStripJob

        with tempfile.TemporaryDirectory() as folder:
            paths = []
            for i in range(28):
                image = QtGui.QImage(96, 54, QtGui.QImage.Format_RGB32)
                image.fill(QtGui.QColor(i, 10, 20))
                path = str(Path(folder) / ('shot.%04d.png' % (1001 + i)))
                self.assertTrue(image.save(path))
                paths.append(path)
            info = probe(FFPROBE, QtGui.QImageReader, paths[0])
            self.assertEqual(info.frame_numbers, list(range(1001, 1029)))
            cache = FrameCache(FFMPEG, len(paths), 24, 96, 54, files=paths)
            thumb = ThumbnailStripJob(FFMPEG)
            try:
                cache.focus(1)
                cache.focus(23, -1)
                self.until(lambda: cache.has(23))
                self.assertEqual(cache.get(23).pixelColor(0, 0).red(), 23)
                finished, images = [], {}
                thumb.produced.connect(lambda i, frame: images.update({i: frame}))
                thumb.finished.connect(lambda: finished.append(True))
                thumb.request(info, 7, 36)
                self.until(lambda: bool(finished))
                self.assertEqual(len(images), 7)
                self.assertEqual(images[0].toImage().pixelColor(0, 0).red(), 2)
                self.assertEqual(images[6].height(), 36)
            finally:
                cache.shutdown()
                thumb.cancel(wait=True)

    def test_playlist_cache_releases_inactive_cut_after_a_jump(self):
        from framereviewer.playback.composite import CompositeCache
        from framereviewer.playback.composition import Composition, CompositionMember
        composition = Composition(members=[CompositionMember('a', 480),
                                            CompositionMember('b', 480)])
        cache = CompositeCache(FFMPEG, [self.info, self.info], composition, 24, 96, 54)
        self.addCleanup(cache.shutdown)
        cache.focus(40)
        self.assert_picture(cache, 40)
        self.assertFalse(cache.members[1]._active)
        cache.focus(640)
        self.until(lambda: cache.has(640))
        self.assertEqual(cache.get(640).pixelColor(0, 0).red(), 160)
        self.assertFalse(cache.members[0]._active)
        self.assertEqual(cache.members[0].cached_ranges(), [])
        self.assertFalse(cache.has(40))

    def test_movie_thumbnail_pack_publishes_all_cells_and_reuses_them(self):
        from framereviewer.playback.thumbnails import ThumbnailStripJob
        job = ThumbnailStripJob(FFMPEG, concurrency=2)
        self.addCleanup(job.cancel, True)
        tiles, done = {}, []
        job.produced.connect(lambda index, tile: tiles.update({index: tile}))
        job.finished.connect(lambda: done.append(len(tiles)))
        job.request(self.info, 11, 36)  # includes a partial final group
        self.until(lambda: bool(done))
        self.assertEqual(done, [11])
        self.assertEqual(set(tiles), set(range(11)))
        self.assertTrue(all(tile.width() == 64 and tile.height() == 36
                            for tile in tiles.values()))
        tiles.clear()
        job.request(self.info, 11, 36)
        self.assertEqual(done, [11, 11])  # warm strip needs no new process

    def test_waveform_keeps_audible_high_frequency_audio_off_gui_thread(self):
        from framereviewer.playback.waveform import WaveformJob
        from unittest.mock import patch
        import threading
        worker_thread, done = [], []
        original = WaveformJob._peaks
        def reduce(raw):
            worker_thread.append(threading.current_thread())
            return original(raw)
        with patch.object(WaveformJob, '_peaks', staticmethod(reduce)):
            job = WaveformJob(FFMPEG)
            self.addCleanup(job.cancel, True)
            job.ready.connect(done.append)
            job.request(self.path, self.info.duration)
            self.until(lambda: bool(done))
            self.assertTrue(max(done[0]) > .5)
            self.assertNotEqual(worker_thread[0], threading.current_thread())
            job.request(self.path, self.info.duration)
            self.assertEqual(len(worker_thread), 1)
            self.assertEqual(done[0], done[1])

    def test_waveform_uses_selected_stream_and_does_not_cancel_antiphase_audio(self):
        from framereviewer.playback.waveform import WaveformJob
        with tempfile.TemporaryDirectory() as folder:
            media = str(Path(folder) / 'tracks.mka')
            subprocess.run(
                [FFMPEG, '-v', 'error', '-f', 'lavfi', '-i',
                 'aevalsrc=0.25*sin(2*PI*9500*t)|-0.25*sin(2*PI*9500*t):s=48000:d=0.6',
                 '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=0.6',
                 '-map', '0:a', '-map', '1:a', '-c:a', 'pcm_s16le', media],
                check=True, timeout=15, env=media_environment())
            job = WaveformJob(FFMPEG)
            values = []
            job.ready.connect(values.append)
            try:
                job.request(media, .6, stream_index=0, delay_ms=120)
                self.until(lambda: bool(values))
                self.assertLess(max(values[0][:80]), .001)
                self.assertGreater(max(values[0][160:]), .8)
                job.request(media, .6, stream_index=1)
                self.until(lambda: len(values) == 2)
                self.assertEqual(max(values[1]), 0)
            finally:
                job.cancel(wait=True)

    def test_repeated_timeline_paints_reuse_lanes_until_zoom_or_data_change(self):
        from framereviewer.viewer.timeline import MarkedTimelineSlider
        widget = MarkedTimelineSlider()
        self.addCleanup(widget.close)
        widget.resize(600, 110)
        widget.set_frame_count(480, 24)
        widget.set_waveform([.1, .6, .3, .7, .2] * 40)
        widget.begin_thumbnails(2, 36)
        tile = QtGui.QPixmap(64, 36)
        tile.fill(QtGui.QColor('#9040aa'))
        widget.add_thumbnail(0, tile)
        widget.end_thumbnails()
        dst = QtGui.QPixmap(widget.size())
        widget.render(dst)
        wave_key = widget._wave_layer[1].cacheKey()
        strip_key = widget._thumbnail_layer[1].cacheKey()
        widget.set_frame(70)
        widget.render(dst)
        self.assertEqual(widget._wave_layer[1].cacheKey(), wave_key)
        self.assertEqual(widget._thumbnail_layer[1].cacheKey(), strip_key)
        widget.add_thumbnail(1, tile)
        widget.render(dst)
        self.assertEqual(widget._wave_layer[1].cacheKey(), wave_key)
        self.assertNotEqual(widget._thumbnail_layer[1].cacheKey(), strip_key)
        widget.zoom_by(2, anchor=250)
        widget.render(dst)
        self.assertNotEqual(widget._wave_layer[1].cacheKey(), wave_key)

    def test_temporary_jpeg_index_reads_exact_ordinals_and_closes(self):
        from framereviewer.playback.scrub_index import ScrubIndex, MAX_BYTES
        index = ScrubIndex(FFMPEG, self.info)
        self.addCleanup(index.close)
        self.assertIsNone(index.read(300))
        index.start()
        self.until(lambda: index.status()[1], timeout=10)
        self.assertEqual(index.status()[0], 480)
        self.assertLess(index._written, MAX_BYTES)
        for frame in (0, 390, 14, 240, 479, 15):
            sample, data = index.read(frame)
            self.assertEqual(sample, frame)
            image = QtGui.QImage.fromData(data, 'JPEG')
            color = image.pixelColor(20, 20)
            self.assertLessEqual(abs(color.red() - (frame % 256)), 4)
            self.assertLessEqual(abs(color.green() - (frame // 256)), 4)
        self.assertIsNone(index.read(240, previous=240))
        index.close()
        self.assertIsNone(index.read(240))

    def test_early_keyframes_are_preview_only_and_full_index_takes_over(self):
        from framereviewer.playback.scrub_index import ScrubIndex
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = str(Path(folder.name) / 'keyframes.mp4')
        result = subprocess.run(
            [FFMPEG, '-v', 'error', '-i', self.path, '-an', '-c:v', 'libx264',
             '-threads', '1', '-preset', 'ultrafast', '-g', '24', '-sc_threshold', '0',
             '-pix_fmt', 'yuv420p', path],
            env=media_environment(), capture_output=True, timeout=15)
        if b'Unknown encoder' in result.stderr:
            self.skipTest('FFmpeg libx264 is unavailable')
        self.assertEqual(result.returncode, 0, result.stderr)
        index = ScrubIndex(FFMPEG, probe(FFPROBE, QtGui.QImageReader, path))
        self.addCleanup(index.close)
        index._extract_anchors()
        early = index.read_near(69)
        self.assertIsNotNone(early)
        frame, jpg = early
        self.assertNotEqual(frame, 69)
        self.assertLessEqual(abs(frame - 69), 12)
        color = QtGui.QImage.fromData(jpg, 'JPEG').pixelColor(20, 20)
        self.assertLessEqual(abs(color.red() - frame), 4)
        self.assertIsNone(index.read_near(69, previous=frame))
        self.assertIsNone(index.read(69))
        self.assertFalse(index.is_frame_complete())
        index.start()
        self.until(index.is_frame_complete, timeout=10)
        self.assertEqual(index.read_near(69)[0], 69)
        index.close()
        self.assertIsNone(index.read_near(69))

    def test_scrub_preview_never_becomes_the_committed_picture(self):
        from framereviewer.playback.player import Player
        from framereviewer.playback import player as player_module
        from unittest.mock import patch

        class Surface:
            def __init__(self):
                self.previews = []
                self.active_preview = False
                self.image = None

            def set_native_size(self, *_):
                pass

            def clear(self):
                pass

            def set_display(self, pixmap):
                self.image = pixmap.toImage()

            def set_scrub_preview(self, pixmap, frame):
                self.previews.append(frame)
                self.active_preview = True

            def clear_scrub_preview(self):
                self.active_preview = False

        surface = Surface()
        player = Player(FFMPEG, surface)
        self.addCleanup(player.shutdown)
        shown = []
        player.framePresented.connect(shown.append)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(self.info)
        self.until(lambda: player.cache.has(25))
        player.scrub(17)
        self.assertEqual(shown[-1], 17)  # Synchronous forward cache hit.
        player.scrub(12)
        self.assertEqual(shown[-1], 12)  # And synchronous backwards cache hit.
        player.scrub(390)
        sample = QtGui.QImage(96, 54, QtGui.QImage.Format_RGB32)
        sample.fill(QtGui.QColor(144, 1, 0))
        player._on_scrub_sample(400, sample)
        self.assertEqual(surface.previews, [400])
        self.assertTrue(surface.active_preview)
        self.assertEqual(shown[-1], 12)
        player.scrub(390, final=True)
        self.until(lambda: shown[-1] == 390)
        self.assertFalse(surface.active_preview)
        color = surface.image.pixelColor(0, 0)
        self.assertEqual((color.red(), color.green()), (134, 1))

    def test_held_indexed_scrub_refines_without_waiting_for_release(self):
        from framereviewer.playback.player import Player
        from framereviewer.playback import player as player_module
        from unittest.mock import Mock, patch

        surface = Mock()
        player = Player(FFMPEG, surface)
        self.addCleanup(player.shutdown)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(self.info)
        self.until(lambda: player._presented == 0)
        player._scrub_index.start()
        self.until(player._scrub_index.is_frame_complete, timeout=10)
        self.assertFalse(player.cache.has(390))
        player.scrub(390)
        surface.set_scrub_preview.assert_called_once()
        self.assertTrue(player._show_scrub_samples)
        self.until(lambda: player._presented == 390)
        surface.clear_scrub_preview.assert_called_once()
        color = player.cache.get(390).pixelColor(20, 20)
        self.assertEqual((color.red(), color.green()), (134, 1))
        player.scrub(390, final=True)
        self.assertEqual(player._presented, 390)

    def test_uncached_jump_shows_preview_without_committing_until_exact(self):
        from copy import copy
        from framereviewer.playback.player import Player
        from framereviewer.playback import player as player_module
        from unittest.mock import Mock, patch

        surface = Mock()
        player = Player(FFMPEG, surface)
        self.addCleanup(player.shutdown)
        exact = []
        player.framePresented.connect(exact.append)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(copy(self.info))
        self.until(lambda: player._presented == 0)
        player._scrub_index.start()
        self.until(player._scrub_index.is_frame_complete, timeout=10)
        player.info.width = 3840
        self.assertFalse(player.cache.has(398))
        player.seek(398)
        self.assertEqual(surface.set_seek_preview.call_args.args[1:], (398, 398))
        self.assertEqual(exact, [0])
        self.assertEqual(player._presented, 0)
        # A newer request wins even when both were issued in one Qt turn.
        player.scrub(200, final=True)
        self.assertEqual(surface.set_seek_preview.call_args.args[1:], (200, 200))
        self.until(lambda: player._presented == 200)
        self.assertEqual(exact, [0, 200])
        self.assertFalse(player._seek_preview_timer.isActive())
        color = player.cache.get(200).pixelColor(20, 20)
        self.assertEqual((color.red(), color.green()), (200, 0))

    def test_sparse_jump_probe_is_latest_only_and_closes(self):
        from copy import copy
        from framereviewer.playback.scrub_index import ScrubIndex

        info = copy(self.info)
        info.width = 3840
        index = ScrubIndex(FFMPEG, info)
        self.addCleanup(index.close)
        index.request_keyframe(62)
        index.request_keyframe(310)
        self.until(lambda: index.jump_sample(310) is not None, timeout=4)
        self.assertIsNone(index.jump_sample(62))
        sample, jpeg = index.jump_sample(310)
        self.assertLessEqual(abs(sample - 310), int(info.fps * 2))
        self.assertFalse(QtGui.QImage.fromData(jpeg, 'JPEG').isNull())
        self.assertIsNone(index.read(310))
        index.request_keyframe(390)
        index.close()
        self.until(lambda: not index._jump_running, timeout=3)
        self.assertIsNone(index.jump_sample(390))
        self.assertIsNone(index._jump_proc)

    def test_closing_during_source_priority_wakes_preview_worker(self):
        from copy import copy
        from threading import Event, Thread
        from framereviewer.playback.scrub_index import ScrubIndex

        info = copy(self.info)
        info.width = 3840
        index = ScrubIndex(FFMPEG, info)
        self.addCleanup(index.close)
        started = Event()
        result = []
        def wait_for_background():
            started.set()
            result.append(index._wait_for_dense_slot())

        index.defer_dense_decode()
        worker = Thread(target=wait_for_background)
        worker.start()
        self.assertTrue(started.wait(1))
        index.close()
        worker.join(timeout=1)
        self.assertEqual(result, [False])

    def test_background_soundtrack_is_audio_only_and_keeps_start_offset(self):
        import json
        import wave
        from framereviewer.playback.soundtrack import SoundtrackJob

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = str(Path(folder.name) / "delayed-audio.mkv")
        subprocess.run(
            [FFMPEG, '-v', 'error', '-i', self.path, '-itsoffset', '0.25', '-i', self.path,
             '-map', '0:v:0', '-map', '1:a:0', '-t', '1.0', '-c', 'copy', source],
            env=media_environment(), check=True, timeout=15)
        job = SoundtrackJob(FFMPEG)
        self.addCleanup(job.close)
        done = []
        job.ready.connect(done.append)
        job.start(source, 1, 1)
        self.until(lambda: bool(done), timeout=10)
        soundtrack = Path(done[0])
        self.assertTrue(soundtrack.is_file())
        raw = subprocess.check_output(
            [FFPROBE, '-v', 'error', '-show_entries', 'stream=codec_type',
             '-of', 'json', str(soundtrack)], env=media_environment(), timeout=10)
        self.assertEqual(json.loads(raw)['streams'], [{'codec_type': 'audio'}])
        with wave.open(str(soundtrack), 'rb') as audio:
            self.assertEqual(audio.getframerate(), 48000)
            self.assertEqual(audio.getnchannels(), 1)
            self.assertEqual(audio.getnframes(), 60000)  # 1 s clip + device safety tail
            self.assertEqual(audio.readframes(8000), bytes(16000))
            audio.setpos(16000)
            self.assertNotEqual(audio.readframes(4000), bytes(8000))
        job.close()
        self.assertFalse(soundtrack.exists())

    def test_pcm_payload_offset_and_length(self):
        import wave
        import struct
        from framereviewer.playback.pcm_audio import pcm_wave_layout
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        wav = Path(folder.name) / "short.wav"
        with wave.open(str(wav), "wb") as track:
            track.setparams((2, 2, 48000, 0, 'NONE', 'not compressed'))
            track.writeframes(struct.pack('<hh', -123, 123) * 128)
        channels, rate, stride, count, offset = pcm_wave_layout(str(wav))
        self.assertEqual((channels, rate, stride, count), (2, 48000, 4, 128))
        self.assertEqual(wav.read_bytes()[offset:offset + 4], struct.pack('<hh', -123, 123))

    def test_muted_transport_leaves_audio_unopened_until_requested(self):
        from framereviewer.playback.player import Player
        from unittest.mock import Mock, patch
        player = Player(FFMPEG, Mock())
        self.addCleanup(player.shutdown)
        player.set_muted(True)
        player.load(self.info)
        with patch.object(player, '_build_audio') as build, patch(
                'framereviewer.playback.player.sys.platform', 'other'):
            self.until(lambda: player._presented == 0)
            player.play()
            self.until(lambda:player.current_frame > 1)
            build.assert_not_called()
            self.assertEqual(player._audio_path, self.info.path)
            player.set_muted(False)
            self.until(lambda: build.called)
            build.assert_called_once_with(self.info.path)

    def test_pcm_play_start_anchors_video_to_consumed_audio(self):
        from framereviewer.playback.player import Player
        from unittest.mock import Mock, patch

        player = Player(FFMPEG, Mock())
        audio = Mock()
        player._audio = audio
        player.current_frame = 100
        player._pcm_start = (audio, 1667, 10.12)
        with patch('framereviewer.playback.player.time.perf_counter', return_value=10.05):
            audio.position.return_value = 1667
            self.assertFalse(player._align_pcm_start())
            audio.position.return_value = 1680
            self.assertTrue(player._align_pcm_start())
        self.assertAlmostEqual(player._anchor_time, 10.037)
        self.assertEqual(player._anchor_frame, 100)
        self.assertIsNone(player._pcm_start)

    def test_long_4k_index_reduces_preview_size_not_frame_sampling(self):
        from copy import copy
        from framereviewer.playback.scrub_index import ScrubIndex

        info = copy(self.info)
        info.width, info.height, info.fps, info.frame_count = 3840, 2160, 60, 5760
        index = ScrubIndex(FFMPEG, info)
        self.addCleanup(index.close)
        self.assertEqual(index.stride, 1)
        self.assertLess(index.preview_side, 540)
        self.assertGreaterEqual(index.preview_side, 320)
        self.assertTrue(index.has_early_pass)

    def test_small_audio_drift_uses_rate_instead_of_reseeking(self):
        from framereviewer.playback.player import Player
        from unittest.mock import Mock, patch

        player = Player(FFMPEG, Mock())
        audio = Mock()
        audio.duration.return_value = 10000
        audio.position.return_value = 4900
        audio.playbackRate.return_value = 1.0
        player._audio = audio
        player._audio_only = True
        player.playing = True
        player.current_frame = 120
        with patch.object(player, '_audio_playing', return_value=True):
            player._sync_audio()
            audio.setPosition.assert_not_called()
            self.assertGreater(audio.setPlaybackRate.call_args.args[0], 1)
            player._sync_audio(force=True)
            audio.setPosition.assert_called_once_with(5000)

    def test_open_does_not_initialize_audio_before_picture(self):
        import sys
        from framereviewer.core.qtcompat import QtCore
        from framereviewer.playback.player import Player
        from unittest.mock import Mock, patch
        player = Player(FFMPEG, Mock())
        # A plain processEvents() does not drain DeferredDelete. Force
        # deletion after shutdown to catch PySide audio teardown regressions.
        self.addCleanup(QtCore.QCoreApplication.sendPostedEvents, None,
                        QtCore.QEvent.DeferredDelete)
        self.addCleanup(player.shutdown)
        with patch.object(player, '_build_audio') as audio:
            player.load(self.info)
            audio.assert_not_called()
            self.until(lambda: player.first_picture_ms is not None)
            self.assertTrue(player._audio_timer.isActive())
            audio.assert_not_called()
            player.play()
            self.until(lambda: audio.called, timeout=8)
            audio.assert_called_once()
            if sys.platform == 'darwin':
                soundtrack = Path(audio.call_args.args[0])
                self.assertEqual(soundtrack.suffix, '.wav')
                self.assertNotEqual(soundtrack, Path(self.info.path))
                self.assertTrue(soundtrack.is_file())
            else:
                audio.assert_called_once_with(self.info.path)
            self.assertFalse(player._audio_timer.isActive())

    def test_indexed_4k_reverse_presents_previews_then_commits_the_original(self):
        from copy import copy
        from framereviewer.playback.player import Player
        from framereviewer.playback import player as player_module
        from unittest.mock import Mock, patch

        surface = Mock()
        player = Player(FFMPEG, surface)
        self.addCleanup(player.shutdown)
        exact, preview = [], []
        player.framePresented.connect(exact.append)
        player.playbackPreviewPresented.connect(preview.append)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(copy(self.info))
        self.until(lambda: player.cache.has(0))
        player._scrub_index.start()
        self.until(lambda: player._scrub_index.is_frame_complete(), timeout=12)
        # Keep the byte-identifiable lossless fixture small, but exercise
        # the same proxy-eligibility and presentation path as 4K/60 footage.
        player.info.width = 3840
        player.fps = 60
        player.seek(200)
        self.until(lambda: player._presented == 200)
        player.set_speed(-1)
        player.play()
        self.until(lambda: len(preview) >= 5)
        self.assertEqual(preview[:5], [200, 199, 198, 197, 196])
        self.assertEqual(exact[-1], 200)
        self.assertFalse(player.cache._active)
        player.pause()
        expected = player.current_frame
        self.until(lambda: player._presented == expected)
        self.assertEqual(exact[-1], expected)
        self.assertTrue(player.cache._active)
        self.assertFalse(player._reverse_proxy)
        surface.clear_scrub_preview.assert_called()

    def test_play_preserves_seek_preview_until_exact_and_resumes(self):
        from copy import copy
        from framereviewer.playback.player import Player
        from framereviewer.playback import player as player_module
        from unittest.mock import Mock, patch

        surface = Mock()
        player = Player(FFMPEG, surface)
        self.addCleanup(player.shutdown)
        exact = []
        player.framePresented.connect(exact.append)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(copy(self.info))
        self.until(lambda: player._presented == 0)
        player._scrub_index.start()
        self.until(player._scrub_index.is_frame_complete, timeout=10)
        player.info.width = 3840
        self.assertFalse(player.cache.has(365))
        player.seek(365)
        shown = player._scrub_sample_frame
        self.assertEqual(shown, 365)
        surface.clear_scrub_preview.reset_mock()
        player.play()
        self.assertEqual(player._scrub_sample_frame, shown)
        surface.clear_scrub_preview.assert_not_called()
        self.until(lambda: player._presented is not None and player._presented >= 368)
        self.assertEqual(exact[1], 365)
        surface.clear_scrub_preview.assert_called_once()

    def test_cold_three_speed_movie_stream_resumes_exact_on_pause(self):
        from framereviewer.playback.player import Player
        from framereviewer.playback import player as player_module
        from unittest.mock import Mock, patch

        surface = Mock()
        player = Player(FFMPEG, surface)
        self.addCleanup(player.shutdown)
        player.cache_policy.scrub_previews = False  # no warm index to rely on
        exact, previews = [], []
        player.framePresented.connect(exact.append)
        player.playbackPreviewPresented.connect(previews.append)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(self.info)
        self.until(lambda: player._presented == 0)
        player.set_speed(3)
        player.seek(255)
        player.play()
        self.assertTrue(player._fast_proxy)
        self.assertIsNotNone(player._fast_cache)
        self.until(lambda: len(previews) >= 6)
        self.assertGreater(previews[-1], previews[0])
        self.assertEqual(exact, [0])
        self.assertIsNotNone(surface.set_fast_preview.call_args)
        shown_frame = player.current_frame
        player.pause()
        self.until(lambda: player._presented == shown_frame)
        self.assertFalse(player._fast_proxy)
        self.assertIsNone(player._fast_cache)
        self.assertEqual(exact[-1], shown_frame)
        color = player.cache.get(shown_frame).pixelColor(20, 20)
        self.assertEqual((color.red(), color.green()), (shown_frame % 256, shown_frame // 256))

    def test_three_speed_preview_survives_disabling_navigation_index(self):
        from framereviewer.playback.player import Player
        from framereviewer.playback import player as player_module
        from unittest.mock import Mock, patch

        player = Player(FFMPEG, Mock())
        self.addCleanup(player.shutdown)
        samples = []
        player.playbackPreviewPresented.connect(samples.append)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(self.info)
        self.until(lambda: player._presented == 0)
        player._scrub_index.start()
        self.until(player._scrub_index.is_frame_complete, timeout=10)
        player.set_speed(3)
        player.seek(110)
        player.play()
        self.until(lambda: len(samples) >= 3)
        self.assertTrue(player._fast_proxy)
        self.assertIsNone(player._fast_cache)
        player.set_scrub_previews(False)
        self.assertTrue(player._fast_proxy)
        self.assertIsNotNone(player._fast_cache)
        before = len(samples)
        self.until(lambda: len(samples) >= before + 3)
        player.set_speed(1)
        self.assertFalse(player._fast_proxy)
        self.until(lambda: player._presented is not None and player.cache.has(player._presented))

    def test_cold_reverse_without_preview_does_not_skip_the_waiting_frame(self):
        from framereviewer.playback.player import Player
        from framereviewer.playback import player as player_module
        from unittest.mock import Mock, patch

        player = Player(FFMPEG, Mock())
        player.cache_policy.scrub_previews = False
        self.addCleanup(player.shutdown)
        shown = []
        player.framePresented.connect(shown.append)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(self.info)
        player.seek(285)
        self.until(lambda: player._presented == 285)
        player.set_speed(-1)
        player.play()
        self.until(lambda: len(shown) >= 7)
        self.assertEqual(shown[-7:], list(range(285, 278, -1)))

    def test_play_all_advances_with_cache_off(self):
        from framereviewer.playback.player import CacheSettings, Player, PLAY_ALL
        from framereviewer.playback import player as player_module
        from unittest.mock import patch

        class Surface:
            def set_native_size(self, *_):
                pass

            def clear(self):
                pass

            def set_display(self, pixmap):
                assert not pixmap.isNull()

        player = Player(FFMPEG, Surface(), cache_policy=CacheSettings(cache_mode='off'))
        self.addCleanup(player.shutdown)
        shown = []
        player.framePresented.connect(shown.append)
        with patch.object(player_module, 'HAVE_MULTIMEDIA', False):
            player.load(self.info)
        player.set_playback_policy(PLAY_ALL)
        player.play()
        self.until(lambda: len(shown) >= 4)
        self.assertEqual(shown[:4], [0, 1, 2, 3])
        self.assertLessEqual(len(player.cache._frames), 1)
