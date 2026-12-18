"""Headless viewer navigation through the Qt viewport and window shortcut."""
import os
import unittest

from test_media_environment import ROOT  # noqa: F401

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from framereviewer.core.qtcompat import QtCore, QtGui, QtWidgets
except ImportError:
    QtCore = QtGui = QtWidgets = None


@unittest.skipUnless(QtWidgets, 'PySide is required')
class ViewerNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        from framereviewer.viewer.surface import PlaybackSurface
        self.surface = PlaybackSurface()
        self.surface.resize(600, 450)
        self.surface.show()
        self.app.processEvents()
        self.surface.set_native_size(800, 600)

    def tearDown(self):
        self.surface.close()

    def wheel(self, angle=0, pixel=0, modifiers=None, phase=None,
              point=(230, 170)):
        qt = QtCore.Qt
        local = QtCore.QPointF(*point)
        global_pos = QtCore.QPointF(self.surface.viewport().mapToGlobal(
            local.toPoint()))
        event = QtGui.QWheelEvent(
            local, global_pos, QtCore.QPoint(0, pixel),
            QtCore.QPoint(0, angle), qt.NoButton,
            qt.NoModifier if modifiers is None else modifiers,
            qt.NoScrollPhase if phase is None else phase, False)
        self.app.sendEvent(self.surface.viewport(), event)
        self.assertTrue(event.isAccepted())

    def test_ctrl_and_cmd_zoom_at_event_position_without_scrub(self):
        signals = []
        self.surface.scrubRequested.connect(signals.append)
        point = QtCore.QPointF(230, 170)
        for modifier in (QtCore.Qt.ControlModifier, QtCore.Qt.MetaModifier):
            before = self.surface.mapToScene(point.toPoint())
            scale = self.surface._view_zoom_scale()
            self.wheel(120, modifiers=modifier)
            self.assertGreater(self.surface._view_zoom_scale(), scale)
            after = self.surface.viewportTransform().map(before)
            self.assertLessEqual((after - point).manhattanLength(), 2.0)
        self.assertEqual(signals, [])

    def test_high_resolution_wheel_scrubs_while_zoomed_and_fits_steps(self):
        self.surface.zoom_by(2)
        nav = self.surface.viewportTransform()
        signals = []
        self.surface.scrubRequested.connect(signals.append)
        for _ in range(3):
            self.wheel(30)
        self.assertEqual(signals, [])
        self.wheel(30)
        self.wheel(-240)
        self.wheel(-120, modifiers=QtCore.Qt.ShiftModifier)
        for _ in range(4):
            self.wheel(120, pixel=10)
        self.assertEqual(signals, [1, -2, -10, 1])
        self.assertEqual(nav, self.surface.viewportTransform())

    def test_scroll_gestures_do_not_reuse_fractional_motion(self):
        qt = QtCore.Qt
        signals = []
        self.surface.scrubRequested.connect(signals.append)
        self.wheel(pixel=30, phase=qt.ScrollUpdate)
        self.wheel(phase=qt.ScrollEnd)
        self.wheel(phase=qt.ScrollBegin)
        self.wheel(pixel=15, phase=qt.ScrollUpdate)
        self.assertEqual(signals, [])
        self.wheel(pixel=25, phase=qt.ScrollUpdate)
        self.assertEqual(signals, [1])

    def test_middle_drag_pans_and_fit_recenters(self):
        qt = QtCore.Qt
        self.surface.zoom_by(3)
        viewport = self.surface.viewport()
        origin = viewport.rect().center()
        snapshot = self.surface.mapToScene(origin)
        for kind, at, button, buttons in (
                (QtCore.QEvent.MouseButtonPress, origin, qt.MiddleButton,
                 qt.MiddleButton),
                (QtCore.QEvent.MouseMove, origin + QtCore.QPoint(36, 24),
                 qt.NoButton, qt.MiddleButton),
                (QtCore.QEvent.MouseButtonRelease,
                 origin + QtCore.QPoint(36, 24), qt.MiddleButton, qt.NoButton)):
            event = QtGui.QMouseEvent(
                kind, QtCore.QPointF(at), QtCore.QPointF(viewport.mapToGlobal(at)),
                button, buttons, qt.NoModifier)
            self.app.sendEvent(viewport, event)
        self.assertLess(self.surface.mapToScene(origin).x(), snapshot.x())
        self.assertFalse(self.surface._panning)
        self.surface.fit_view()
        self.assertAlmostEqual(self.surface._view_zoom_scale(),
                               self.surface._fit_scale())
        difference = self.surface.mapToScene(origin) - QtCore.QPointF(400, 300)
        self.assertLess(difference.manhattanLength(), 5)

    def test_held_notes_reuse_drawing_and_onion_items_until_next_key(self):
        stroke = {'kind': 'brush', 'color': '#ff6464', 'width': 4, 'opacity': 1,
                  'points': [(20, 20, 1.), (60, 55, 1.)]}
        surface = self.surface
        surface.set_drawing_data({0: [stroke], 3: [], 8: [stroke]})
        surface.set_onion_skin(True, 1, 1, .4)
        committed = surface._drawing_items[0]
        ghosts = tuple(surface._onion_items)
        labels = []
        surface.activeAnnotationChanged.connect(lambda key, count: labels.append((key,count)))
        surface.set_current_frame(1)
        surface.set_current_frame(2)
        self.assertIs(surface._drawing_items[0], committed)
        self.assertEqual(tuple(surface._onion_items), ghosts)
        self.assertEqual(labels, [(0, 1)])
        surface.set_current_frame(3)
        self.assertFalse(surface._drawing_items)
        self.assertEqual(labels[-1], (3, 0))
        surface.set_current_frame(2)
        self.assertTrue(surface._drawing_items)
        self.assertEqual(labels[-1], (0, 1))

    def test_playlist_filter_and_active_highlight_are_not_file_reads(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from framereviewer.media.playlist import PlaylistPanel, _ACTIVE_ROLE

        panel = PlaylistPanel()
        self.addCleanup(panel.close)
        panel.add_paths([])
        with TemporaryDirectory() as folder:
            a = Path(folder) / 'Shot A.mov'
            b = Path(folder) / 'Shot B.mov'
            a.touch()
            b.touch()
            panel.add_paths([str(a), str(b)], emit=False)
            panel.list.item(1).setSelected(True)
            ids = panel.source_ids()
            selected = panel.effective_source_ids()
            with patch('framereviewer.media.playlist.os.path.exists',
                       side_effect=AssertionError('UI action rechecked on-disk files')):
                panel.search.setText('shot b')
                self.assertTrue(panel.list.item(0).isHidden())
                self.assertFalse(panel.list.item(1).isHidden())
                panel.set_active_path(str(a))
                self.assertTrue(panel.list.item(0).data(_ACTIVE_ROLE))
                panel.search.clear()
            self.assertEqual(panel.source_ids(), ids)
            self.assertEqual(panel.effective_source_ids(), selected)

    def test_f_shortcut_fits_inside_reviewer_window(self):
        from importlib import import_module
        from unittest.mock import patch
        from framereviewer.app import scene_state, window as window_module
        from framereviewer.core.qtcompat import BINDING
        qtest = import_module(BINDING + '.QtTest').QTest
        reviewer = window_module.FrameReviewerWindow
        # The unit suite can import Autodesk bindings without initializing
        # Maya's scene engine. Never register native callbacks in that state.
        with patch.object(scene_state, 'om', None), patch.object(scene_state, 'cmds', None), \
                patch.object(window_module, 'cmds', None), \
                patch.object(reviewer, 'setVisible', QtWidgets.QDialog.setVisible):
            window = reviewer()
            try:
                QtWidgets.QDialog.show(window)
                window.activateWindow()
                window.surface.setFocus()
                self.app.processEvents()
                window.surface.set_native_size(800, 600)
                window.surface.zoom_by(3)
                self.assertTrue(window.surface._is_zoomed())
                qtest.keyClick(window.surface, QtCore.Qt.Key_F)
                self.assertFalse(window.surface._is_zoomed())
            finally:
                window.close()
