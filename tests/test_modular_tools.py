"""Contracts for the modular tool panels, workflow helpers and export queue."""

from types import SimpleNamespace
import unittest

from test_media_environment import ROOT  # noqa: F401; registers checkout alias
from framereviewer.viewer import tracking_geometry

try:
    from framereviewer.app.tool_panels import build_panels, expose_controls
    from framereviewer.core.qtcompat import QtCore, QtGui, QtWidgets, Signal, quiet_signals
    from framereviewer.exporting.queue import ExportQueue
    from framereviewer.tools import TOOL_SPECS, WORKSPACE_TOOLS
    from framereviewer.widgets.sidebar import SidebarBuilder
except ImportError:
    QtCore = QtWidgets = None


class FakeExportJob(QtCore.QObject if QtCore else object):
    if QtCore:
        progress = Signal(int)
        error = Signal(str)
        finished = Signal()

    def __init__(self):
        super().__init__()
        self.started = self.cancelled = self.killed = False

    def start(self):
        self.started = True

    def requestInterruption(self):
        self.cancelled = True

    def stop_now(self):
        self.killed = True


@unittest.skipUnless(QtWidgets, 'Qt is required')
class ModularToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_sidebar_modules_build_seven_local_views_with_stable_names(self):
        stack = QtWidgets.QStackedWidget()
        pages = {}
        owner = SimpleNamespace()
        settings = SimpleNamespace(get_bool=lambda _key, default: default)
        expose_controls(owner, build_panels(SidebarBuilder(stack, pages),
                                          lambda _key: QtGui.QIcon(), settings,
                                          tracking_available=False))
        self.assertEqual(set(pages), {spec.key for spec in TOOL_SPECS} - {'shotgrid'})
        self.assertEqual(set(pages), {row[0] for row in WORKSPACE_TOOLS} - {'shotgrid'})
        self.assertIsNotNone(owner._draw_mode_buttons['brush'])
        self.assertFalse(owner.track_btn.isEnabled())

    def test_export_queue_orders_outputs_and_stops_after_cancel(self):
        queue = ExportQueue()
        jobs, starts, successes, failures, progress = [], [], [], [], []
        queue.started.connect(lambda *args: starts.append(args))
        queue.completed.connect(successes.append)
        queue.failed.connect(lambda *args: failures.append(args))
        queue.progress.connect(progress.append)

        def create(spec):
            jobs.append((spec.path, FakeExportJob()))
            return jobs[-1][1]

        queue.start([SimpleNamespace(path=name) for name in ('a.mp4', 'b.mp4', 'c.mp4')], create)
        self.assertEqual(starts, [(1, 3, 'a.mp4')])
        jobs[0][1].progress.emit(43)
        self.assertEqual(progress, [43])
        jobs[0][1].finished.emit()
        self.assertEqual([path for path, _ in jobs], ['a.mp4', 'b.mp4'])
        queue.cancel()
        self.assertTrue(jobs[1][1].cancelled and jobs[1][1].killed)
        jobs[1][1].finished.emit()
        self.assertEqual(failures, [('Export cancelled', ('a.mp4',), True)])
        self.assertEqual(successes, [])
        self.assertIsNone(queue.job)

    def test_detach_ignores_late_job_signals(self):
        queue = ExportQueue()
        job = FakeExportJob()
        ended = []
        queue.completed.connect(ended.append)
        queue.start([SimpleNamespace(path='clip.mp4')], lambda _spec: job)
        self.assertIs(queue.detach(), job)
        job.finished.emit()
        self.assertEqual(ended, [])
        self.assertIsNone(queue.job)

    def test_quiet_signals_preserves_nested_blocks_even_after_an_error(self):
        one, two = QtCore.QObject(), QtCore.QObject()
        one.blockSignals(True)
        with self.assertRaises(RuntimeError):
            with quiet_signals(one, two):
                self.assertTrue(one.signalsBlocked() and two.signalsBlocked())
                with quiet_signals(two):
                    raise RuntimeError('test')
        self.assertTrue(one.signalsBlocked())
        self.assertFalse(two.signalsBlocked())


class TrackingGeometryTests(unittest.TestCase):
    def test_tracking_geometry_uses_native_pixel_bounds(self):
        self.assertEqual(tracking_geometry.centered_crop((99, 2), (20, 10), (100, 50)),
                         (80, 0, 20, 10))
        self.assertEqual(tracking_geometry.quad_crop(
            ((10, 4), (30, 4), (30, 14), (10, 14)), (100, 50)), (10, 4, 20, 10))
        points = tracking_geometry.artist_seed_points(4, (5, 5, 20, 20), (100, 50))
        flipped = tracking_geometry.mirror_points(points, (100, 50), (True, True))
        restored = tracking_geometry.mirror_points(flipped, (100, 50), (True, True))
        for (x, y), (rx, ry) in zip(points, restored):
            self.assertAlmostEqual(x, rx)
            self.assertAlmostEqual(y, ry)
