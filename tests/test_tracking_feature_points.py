"""Measured optical-flow feature points and their exact-frame Qt overlay."""
import os
from types import SimpleNamespace
import unittest

from test_media_environment import ROOT  # noqa: F401

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from framereviewer.core.qtcompat import QtCore, QtGui, QtWidgets
except ImportError:
    QtCore = QtGui = QtWidgets = None


@unittest.skipUnless(QtWidgets, 'PySide is required')
class TrackingOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_surface_paints_noninteractive_features_and_clears(self):
        from framereviewer.viewer.surface import PlaybackSurface
        surface = PlaybackSurface()
        surface.set_native_size(96, 80)
        surface.set_tracking_feature_points([(20.0, 15.0), (50.0, 40.0)])
        overlay = surface._tracking_points
        self.assertTrue(overlay.isVisible())
        self.assertEqual(overlay.acceptedMouseButtons(), QtCore.Qt.NoButton)
        self.assertEqual(overlay._points[0], QtCore.QPointF(20, 15))
        image = QtGui.QImage(96, 80, QtGui.QImage.Format_ARGB32)
        image.fill(QtCore.Qt.transparent)
        painter = QtGui.QPainter(image)
        surface.scene().render(painter, QtCore.QRectF(0, 0, 96, 80),
                               QtCore.QRectF(0, 0, 96, 80))
        painter.end()
        self.assertGreater(image.pixelColor(20, 15).green(), 150)
        surface.set_tracking_feature_points([(20.0, 15.0)], True, True, True)
        self.assertEqual(overlay._points[0], QtCore.QPointF(76, 65))
        surface.clear()
        self.assertFalse(overlay.isVisible())

    def test_window_uses_exact_frame_and_hides_loss_manual_toggle(self):
        from framereviewer.app.window import FrameReviewerWindow
        calls = []
        check = SimpleNamespace(on=True)
        check.isChecked = lambda: check.on
        fake = SimpleNamespace(
            surface=SimpleNamespace(set_tracking_feature_points=lambda *args: calls.append(args)),
            player=SimpleNamespace(current_frame=9), show_track_points_cb=check,
            tracked_quality={9: {'status': 'tracked'}, 10: {'status': 'manual'},
                             11: {'status': 'lost_flow', 'lost': True},
                             12: {'status': 'tracked'}},
            tracked_feature_points={9: (False, ((8.0, 3.0),)),
                                    10: (False, ((9.0, 2.0),)),
                                    11: (False, ((2.0, 1.0),))},
            tracking_enabled=True, _track_point_flips=(False, False),
            _track_point_overlay_key=None)
        update = lambda: FrameReviewerWindow._update_tracking_feature_points(fake)
        update()
        update()
        self.assertEqual(calls, [(((8.0, 3.0),), False, False, False)])
        for frame in (10, 11, 12):
            fake.player.current_frame = frame
            update()
        self.assertEqual(calls[1:], [()])  # One clear; no guessed or nearest-frame points.
        fake.player.current_frame = 9
        fake._current_flip_h = True
        update()
        self.assertEqual(calls[-1][-2:], (True, False))
        check.on = False
        update()
        self.assertEqual(calls[-1], ())

    def test_cancel_keeps_previous_track_and_resets_the_action(self):
        from framereviewer.app.window import FrameReviewerWindow
        calls = []
        signal = SimpleNamespace(disconnect=lambda: None)
        job = SimpleNamespace(isRunning=lambda: True, progress=signal,
                              result=signal, error=signal,
                              requestInterruption=lambda: calls.append('interrupt'),
                              stop_now=lambda: calls.append('stop_decoder'))
        previous = {3: {'status': 'tracked'}}
        owner = SimpleNamespace(
            _closed=False, _tracking_job=job, _pending_tracking_quality=None,
            info=object(), _tracking_available=True, tracking_enabled=True,
            tracked_quality=previous, track_btn=QtWidgets.QPushButton(),
            tracking_mode=QtWidgets.QComboBox(), tracking_lbl=QtWidgets.QLabel(),
            status_lbl=QtWidgets.QLabel(), _task_end=lambda name: calls.append(name),
            _refresh_artist_tracking_points=lambda: None)
        owner._set_tracking_running = lambda running: FrameReviewerWindow._set_tracking_running(
            owner, running)
        owner._cancel_tracking_job = lambda: FrameReviewerWindow._cancel_tracking_job(owner)
        owner._set_tracking_running(True)
        self.assertEqual(owner.track_btn.text(), 'Cancel Tracking')
        self.assertFalse(owner.tracking_mode.isEnabled())

        # Quality can arrive before geometry; cancelling in between must
        # not mix observations from two separately measured tracks.
        FrameReviewerWindow._on_tracking_quality(owner, job, {4: {'lost': True}})
        self.assertIs(owner.tracked_quality, previous)
        FrameReviewerWindow._track_or_cancel(owner)
        self.assertEqual(calls, ['interrupt', 'stop_decoder', 'track'])
        self.assertIsNone(owner._tracking_job)
        self.assertIsNone(owner._pending_tracking_quality)
        self.assertIs(owner.tracked_quality, previous)
        self.assertEqual(owner.track_btn.text(), 'Track Forward')
        self.assertTrue(owner.track_btn.isEnabled())
        self.assertTrue(owner.tracking_mode.isEnabled())

    def test_exact_lookup_never_iterates_over_a_dense_track(self):
        from framereviewer.app.window import FrameReviewerWindow

        class ExactOnly(dict):
            def __iter__(self):
                raise AssertionError('Track was scanned instead of looked up')

        owner = SimpleNamespace(
            tracked_centers=ExactOnly({91: (10, 12)}),
            tracked_quads=ExactOnly({91: [(2, 4), (6, 4), (6, 8), (2, 8)]}))
        self.assertEqual(FrameReviewerWindow._nearest_center(owner, 91), (10, 12))
        self.assertEqual(len(FrameReviewerWindow._nearest_quad(owner, 91)), 4)

    def test_artist_models_recover_the_four_distinct_transform_types(self):
        from framereviewer.viewer import tracking
        if not tracking.HAVE_CV2:
            self.skipTest('OpenCV and NumPy are required')
        np = tracking.np
        square = np.float32(((35, 38), (88, 42), (86, 90), (32, 85)))
        matrices = (
            [[1, 0, 3], [0, 1, -2], [0, 0, 1]],
            [[1.05, -.13, 3], [.13, 1.05, -2], [0, 0, 1]],
            [[1.01, .05, 2], [-.02, 1.04, 1], [0, 0, 1]],
            [[1.02, .012, 2], [-.015, 1.03, 1], [.0002, -.0001, 1]],
        )
        for mode, matrix in enumerate(matrices, 1):
            with self.subTest(mode=mode):
                matrix = np.asarray(matrix)
                before = square[:mode]
                after = tracking._transformed_points(matrix, before)
                restored = tracking._fit_artist_motion(before, after, mode)
                np.testing.assert_allclose(restored, matrix, atol=1e-4)
        with self.assertRaisesRegex(ValueError, 'straight line'):
            tracking._validate_artist_points(((1, 1), (12, 12), (25, 25)), 3)
        with self.assertRaisesRegex(ValueError, 'farther apart'):
            tracking._validate_artist_points(((4, 5), (5, 6)), 2)
        with self.assertRaisesRegex(ValueError, 'inside'):
            tracking._validate_artist_points(((130, 30),), 1, 100, 100)

    def test_artist_worker_uses_the_placed_points_and_never_reseeds(self):
        from framereviewer.viewer import tracking
        if not tracking.HAVE_CV2:
            self.skipTest('OpenCV and NumPy are required')
        cv2, np = tracking.cv2, tracking.np
        rng = np.random.default_rng(42)
        image = rng.integers(0, 256, (144, 144, 3), dtype=np.uint8)
        move = np.float32([[1, 0, 3], [0, 1, 2]])
        shifted = cv2.warpAffine(image, move, (144, 144))
        blank = np.zeros_like(image)
        positions = ((43, 42), (100, 43), (97, 103), (42, 105))
        for mode in range(1, 5):
            with self.subTest(mode=mode):
                job = tracking.TrackingJob(
                    'ffmpeg', '/unused', [], 24, 0, 3, (20, 20, 104, 104),
                    False, False, mode=mode, frame_size=(144, 144),
                    manual_points=positions[:mode])
                job._frames = lambda: iter((image, shifted, blank, shifted))
                def forbidden(*_):
                    self.fail('artist-led tracking must not reseed from automatic features')
                job._features = forbidden
                errors, results = [], []
                job.error.connect(errors.append)
                job.result.connect(lambda *args: results.append(args))
                job.run()
                self.assertEqual(errors, [])
                self.assertEqual(job.quality_by_frame[1]['inlier_count'], mode)
                np.testing.assert_array_equal(job.feature_points_by_frame[0][1], positions[:mode])
                np.testing.assert_allclose(job.feature_points_by_frame[1][1],
                                           np.asarray(positions[:mode]) + (3, 2), atol=.4)
                self.assertTrue(job.quality_by_frame[2]['lost'])
                self.assertTrue(job.quality_by_frame[3]['lost'])
                self.assertEqual(results[0][0][2], results[0][0][1])
                self.assertNotIn(3, job.feature_points_by_frame)

    def test_mouse_drag_repositions_a_numbered_handle_in_native_space(self):
        try:
            from PySide6.QtTest import QTest
        except ImportError:
            from PySide2.QtTest import QTest
        from framereviewer.viewer.surface import PlaybackSurface

        surface = PlaybackSurface()
        self.addCleanup(surface.close)
        surface.resize(320, 260)
        surface.set_native_size(120, 100)
        surface.set_tool('crop')
        surface.show()
        self.app.processEvents()
        moved = []
        surface.artistTrackPointsChanged.connect(moved.append)
        for count in range(1, 5):
            surface.set_artist_track_points(((20 + i * 18, 30) for i in range(count)))
            self.assertEqual(len(surface.artist_track_points()), count)
        start = surface.mapFromScene(QtCore.QPointF(20, 30))
        end = surface.mapFromScene(QtCore.QPointF(43, 67))
        QTest.mousePress(surface.viewport(), QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, start)
        QTest.mouseRelease(surface.viewport(), QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, end)
        self.assertEqual(len(moved), 1)
        self.assertAlmostEqual(moved[0][0][0], 43, delta=1)
        self.assertAlmostEqual(moved[0][0][1], 67, delta=1)
        self.assertEqual(moved[0][1:], ((38, 30), (56, 30), (74, 30)))
        self.assertIsNone(surface.crop())

    def test_tracking_worker_only_records_seeds_and_accepted_observations(self):
        from framereviewer.viewer import tracking
        if not tracking.HAVE_CV2:
            self.skipTest('OpenCV and NumPy are required')
        cv2, np = tracking.cv2, tracking.np
        rng = np.random.default_rng(42)
        image = rng.integers(0, 256, (128, 128, 3), dtype=np.uint8)
        move = np.float32([[1, 0, 3], [0, 1, 2]])
        shifted = cv2.warpAffine(image, move, (128, 128))
        blank = np.zeros_like(image)
        job = tracking.TrackingJob('ffmpeg', '/unused', [], 24, 0, 2,
                                   (12, 12, 96, 96), False, False)
        job.validate_range = lambda: None
        job._frames = lambda: iter((image, shifted, blank))
        errors = []
        job.error.connect(errors.append)
        job.run()
        self.assertEqual(errors, [])
        self.assertTrue(job.feature_points_by_frame[0][0])
        self.assertFalse(job.feature_points_by_frame[1][0])
        self.assertEqual(job.quality_by_frame[1]['status'], 'tracked')
        accepted = job.feature_points_by_frame[1][1]
        self.assertEqual(len(accepted), min(120, job.quality_by_frame[1]['inlier_count']))
        self.assertFalse(accepted.flags.writeable)
        self.assertTrue(job.quality_by_frame[2]['lost'])
        self.assertNotIn(2, job.feature_points_by_frame)
