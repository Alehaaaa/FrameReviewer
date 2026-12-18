"""Qt5/Maya offscreen regression coverage for the playlist sidebar layout."""
from __future__ import absolute_import

import os
import tempfile
import unittest

from test_media_environment import ROOT  # noqa: F401; registers checkout alias

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

try:
    from framereviewer.core.qtcompat import QtCore, QtGui, QtWidgets
    from framereviewer.app.session import Representation, Source
    from framereviewer.app.session_controller import SessionController
    from framereviewer.media.playlist import (PlaylistPanel, _TITLE_ROLE,
                                              _DETAIL_ROLE, _OFFLINE_ROLE,
                                              _ACTIVE_ROLE, _SourceDelegate)
except ImportError:
    QtWidgets = None


@unittest.skipIf(QtWidgets is None, 'Maya Qt/PySide is not available')
class PlaylistUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance()
        if cls.app is None:
            cls.app = QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.paths = [os.path.join(self.temp.name, name) for name in
                      ('sh010_review.mov', 'sh020_proxy.mov', 'sh030_offline.mov')]
        for path in self.paths[:2]:
            with open(path, 'wb') as stream:
                stream.write(b'fake-media')
        self.controller = SessionController()
        a = Source('Shot 010', representations=[Representation(
            'review', self.paths[0])], timing={'frame_count': 100,
                                              'fps': 23.976},
            metadata={'version': 'v012', 'tags': ['hero', 'approved']})
        b = Source('Shot 020', representations=[Representation(
            'proxy', self.paths[1])], timing={'frame_count': 48, 'fps': 24},
            metadata={'tags': ['work-in-progress']})
        c = Source('Shot 030', representations=[Representation(
            'original', self.paths[2])], timing={'frame_count': 36, 'fps': 25},
            metadata={'status': 'pending'})
        for source in (a, b, c):
            self.controller.session.add_source(source)
        self.ids = [a.id, b.id, c.id]
        self.panel = PlaylistPanel()
        self.panel.set_session(self.controller)
        self.panel.resize(330, 680)
        self.panel.show()
        self.app.processEvents()

    def tearDown(self):
        self.panel.close()
        self.panel.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()

    def test_sections_and_flat_buttons_have_visible_hierarchy(self):
        self.assertIsNotNone(self.panel.findChild(
            QtWidgets.QFrame, 'playlistMediaCard'))
        self.assertIsNotNone(self.panel.findChild(
            QtWidgets.QFrame, 'playlistCompareCard'))
        self.assertIsNotNone(self.panel.findChild(
            QtWidgets.QPushButton, 'playlistPrimary'))
        self.assertTrue(self.panel.more_btn.isVisible())
        self.assertIs(self.panel.more_btn.menu(), self.panel.more_menu)
        self.assertEqual([action.text() for action in self.panel.more_menu.actions()
                          if not action.isSeparator()],
                         ['Refresh File Status', 'Relink Selected…',
                          'Remove Selected', 'Clear Other Clips'])
        self.assertLess(self.panel.search.mapTo(self.panel, self.panel.search.rect().center()).y(),
                        self.panel.list.mapTo(self.panel, self.panel.list.rect().topLeft()).y())
        self.assertIsInstance(self.panel.list.itemDelegate(), _SourceDelegate)
        self.assertTrue(self.panel.list.testAttribute(
            QtCore.Qt.WA_StyledBackground) or
            bool(self.panel.styleSheet()))
        self.assertEqual(self.panel.media_summary.text(), '3 clips · 1 offline')

    def test_compact_306px_inspector_has_no_button_overflow(self):
        self.panel.resize(306, 660)
        self.app.processEvents()
        self.assertLessEqual(self.panel.minimumSizeHint().width(), 306)
        self.assertLessEqual(self.panel.width(), 306)
        for button in self.panel.findChildren(QtWidgets.QPushButton):
            if not button.isVisible():
                continue
            right = button.mapTo(self.panel, button.rect().topRight()).x()
            self.assertLessEqual(right, 306, button.text())
            self.assertGreater(button.width(), 40, button.text())

    def test_two_line_rows_show_identity_role_range_version_and_status(self):
        first, second, third = self.panel._items()
        self.assertEqual(first.data(QtCore.Qt.UserRole), self.ids[0])
        self.assertEqual(first.data(_TITLE_ROLE), 'Shot 010')
        self.assertIn('Review', first.data(_DETAIL_ROLE))
        self.assertIn('100f @ 23.976', first.data(_DETAIL_ROLE))
        self.assertIn('v012', first.data(_DETAIL_ROLE))
        self.assertIn('hero', first.data(_DETAIL_ROLE))
        self.assertIn('Proxy', second.data(_DETAIL_ROLE))
        self.assertTrue(third.data(_OFFLINE_ROLE))
        self.assertIn('Status: Offline', third.toolTip())
        self.assertGreaterEqual(self.panel.list.itemDelegate().sizeHint(
            QtWidgets.QStyleOptionViewItem(),
            self.panel.list.model().index(0, 0)).height(), 44)

    def test_current_clip_marker_does_not_change_comparison_selection(self):
        self.panel.list.clearSelection()
        self.panel.set_active_path(self.paths[1])
        self.assertFalse(self.panel._items()[0].data(_ACTIVE_ROLE))
        self.assertTrue(self.panel._items()[1].data(_ACTIVE_ROLE))
        self.assertIn('▶', self.panel._items()[1].text())
        self.assertEqual(self.panel.selected_paths(), [])
        self.assertEqual(self.panel.effective_paths(), self.paths)

    def test_filter_version_tag_role_and_casefold_is_visual_only(self):
        for search, expected in (('V012', 0), ('HERO', 0),
                                 ('WORK-IN-PROGRESS', 1), ('PROXY', 1),
                                 ('shot 030', 2)):
            self.panel.search.setText(search)
            visible = [i for i, item in enumerate(self.panel._items())
                       if not item.isHidden()]
            self.assertEqual(visible, [expected], search)
            self.assertEqual(len(self.panel.effective_paths()), 3)
            self.assertIn('1 of 3', self.panel.media_summary.text())
        self.panel.search.clear()
        self.assertEqual(sum(not item.isHidden()
                             for item in self.panel._items()), 3)

    def test_offline_filter_keeps_hidden_sources_in_sequence(self):
        self.panel.missing_only.setChecked(True)
        visible = [item.data(QtCore.Qt.UserRole) for item in self.panel._items()
                   if not item.isHidden()]
        self.assertEqual(visible, [self.ids[2]])
        self.assertEqual(self.panel.source_ids(), self.ids)
        self.assertEqual(self.panel.effective_paths(), self.paths)
        self.panel.missing_only.setChecked(False)
        self.assertEqual(sum(not item.isHidden()
                             for item in self.panel._items()), 3)

    def test_sequence_selection_does_not_dispatch_or_scan_paths(self):
        from unittest.mock import patch
        events = []
        self.panel.compositionChanged.connect(
            lambda paths, mode: events.append((list(paths), mode)))
        with patch.object(self.panel, 'paths',
                          side_effect=AssertionError('selection scanned all paths')):
            self.panel.list.setCurrentRow(0)
            self.panel.list.setCurrentRow(1)
        self.assertEqual(events, [])
        self.panel.list.insertItem(0, self.panel.list.takeItem(2))
        self.panel._on_rows_moved()
        self.assertEqual(events, [([self.paths[2], *self.paths[:2]], 'sequence')])

    def test_session_rebuild_preserves_only_real_selection(self):
        self.panel.list.clearSelection()
        self.panel.set_session(self.controller)
        self.assertEqual(self.panel.selected_paths(), [])
        self.panel.list.setCurrentRow(1)
        self.panel.set_session(self.controller)
        self.assertEqual(self.panel.selected_paths(), [self.paths[1]])

    def test_live_compare_selection_and_mode_controls(self):
        events = []
        parameters = []
        self.panel.compositionChanged.connect(
            lambda paths, mode: events.append((list(paths), mode)))
        self.panel.comparisonParametersChanged.connect(parameters.append)
        self.panel.mode_combo.setCurrentIndex(
            self.panel.mode_combo.findData('wipe'))
        self.panel.list.item(0).setSelected(True)
        self.panel.list.item(1).setSelected(True)
        self.assertEqual(events[-1], (self.paths[:2], 'wipe'))
        self.assertEqual(self.panel.compare_summary.text(), '2 selected')
        self.assertFalse(self.panel.active_combo.isVisible())
        self.assertTrue(self.panel.orientation_combo.isVisible())
        self.assertTrue(self.panel.parameter_slider.isVisible())
        self.panel.parameter_slider.setValue(70)
        self.assertEqual(parameters[-1]['wipe'], .7)
        self.panel.orientation_combo.setCurrentIndex(1)
        self.assertEqual(parameters[-1]['orientation'], 'horizontal')
        self.panel.mode_combo.setCurrentIndex(
            self.panel.mode_combo.findData('checker'))
        self.assertTrue(self.panel.checker_size.isVisible())
        self.assertFalse(self.panel.parameter_slider.isVisible())
        self.panel.mode_combo.setCurrentIndex(0)
        self.assertEqual(events[-1], (self.paths, 'sequence'))

    def test_role_request_and_relink_preserve_stable_source_ids(self):
        roles = []
        relinks = []
        self.panel.roleRequested.connect(lambda identity, role:
                                         roles.append((identity, role)))
        self.panel.relinkRequested.connect(relinks.append)
        self.panel.list.item(0).setSelected(True)
        self.assertEqual(self.panel.role_combo.currentData(), 'review')
        self.panel.role_combo.setCurrentIndex(
            self.panel.role_combo.findData('proxy'))
        self.assertEqual(roles[-1], (self.ids[0], 'proxy'))
        self.panel._relink_selected()
        self.assertEqual(relinks, [self.ids[0]])
        self.assertEqual(self.panel.source_ids(), self.ids)

    def test_reorder_model_and_active_source_are_stable(self):
        self.panel.set_active_path(self.paths[0])
        self.panel.list.insertItem(0, self.panel.list.takeItem(2))
        changed = []
        self.panel.sourcesChanged.connect(lambda ids: changed.append(ids))
        self.panel._on_rows_moved()
        self.assertEqual(self.panel.source_ids(),
                         [self.ids[2], self.ids[0], self.ids[1]])
        self.assertEqual(changed[-1], self.panel.source_ids())
        self.assertEqual([source.id for source in
                          self.controller.session.sources], self.panel.source_ids())
        self.assertTrue(self.panel._items()[1].data(_ACTIVE_ROLE))

    def test_restore_comparison_parameters_avoids_emitting_noise(self):
        events = []
        self.panel.comparisonParametersChanged.connect(events.append)
        self.panel.mode_combo.setCurrentIndex(
            self.panel.mode_combo.findData('blend'))
        self.panel.set_comparison_parameters({
            'blend': .25, 'active': 1, 'orientation': 'horizontal',
            'checker_size': 24, 'flicker_frames': 9})
        self.assertEqual(self.panel.comparison_parameters()['blend'], .25)
        self.assertEqual(self.panel.comparison_parameters()['active'], 1)
        self.assertEqual(self.panel.checker_size.value(), 24)
        self.assertEqual(self.panel.flicker_frames.value(), 9)
        self.assertEqual(events, [])


if __name__ == '__main__':
    unittest.main()
