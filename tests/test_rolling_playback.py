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

    def test_open_does_not_initialize_audio_before_picture(self):
        from framereviewer.playback.player import Player
        from unittest.mock import Mock, patch
        player = Player(FFMPEG, Mock())
        self.addCleanup(player.shutdown)
        with patch.object(player, '_build_audio') as audio:
            player.load(self.info)
            audio.assert_not_called()
            self.until(lambda: player.first_picture_ms is not None)
            self.assertTrue(player._audio_timer.isActive())
            audio.assert_not_called()
            player.play()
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
