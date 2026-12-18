"""Session menu regressions exercised with real offscreen Qt widgets."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_media_environment import ROOT  # noqa: F401; registers checkout alias

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

try:
    from framereviewer.app import window
    from framereviewer.app.session_controller import SessionController
    from framereviewer.core.qtcompat import QtCore, QtGui, QtWidgets
except ImportError:
    QtWidgets = None


@unittest.skipUnless(QtWidgets, 'Qt is required')
class SessionMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.clip = self.dir / 'review.png'
        image = QtGui.QImage(40, 30, QtGui.QImage.Format_RGB32)
        image.fill(QtGui.QColor('blue'))
        self.assertTrue(image.save(str(self.clip)))
        self.window = window.FrameReviewerWindow()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.window.close()
        self.window.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        self.app.processEvents()

    def load_clip(self):
        self.window._load_path(str(self.clip))
        self.assertIsNotNone(self.window.info)
        self.assertIsNotNone(self.window.player.cache)

    def assert_blank(self):
        self.assertIsNone(self.window.info)
        self.assertIsNone(self.window.player.info)
        self.assertIsNone(self.window.player.cache)
        self.assertEqual(self.window.frame_lbl.text(), '0 / 0')
        self.assertFalse(self.window.play_btn.isEnabled())
        self.assertFalse(self.window.session_controller.has_unsaved_changes())

    def test_close_cancel_then_save_reopen(self):
        self.load_clip()
        original = self.window.session_controller
        mb = QtWidgets.QMessageBox
        with patch.object(mb, 'question', return_value=mb.Cancel):
            self.assertFalse(self.window._close_session())
            self.assertIs(self.window.session_controller, original)
            self.assertIsNotNone(self.window.player.cache)

        destination = self.dir / 'Saved.frsession'
        with patch.object(mb, 'question', return_value=mb.Save), patch.object(
                QtWidgets.QFileDialog, 'getSaveFileName', return_value=(str(destination), '')):
            self.assertTrue(self.window._close_session())
        self.assertTrue(destination.is_file())
        self.assert_blank()
        self.assertFalse(self.window.playlist_panel.source_ids())
        self.window._remember_session_view()
        self.assertFalse(self.window.session_controller.has_unsaved_changes())
        self.window._open_session(str(destination))
        self.assertEqual(Path(self.window.info.path), self.clip)
        self.assertIsNotNone(self.window.player.cache)

        with patch.object(mb, 'question') as prompt:
            self.assertTrue(self.window._close_session())
            prompt.assert_not_called()
        self.assert_blank()

    def test_discard_preserves_existing_session_file_and_can_open_other_media(self):
        self.load_clip()
        saved = self.window.session_controller.save(str(self.dir / 'Saved.frsession'))
        before = Path(saved).read_bytes()
        self.window._markers.add(0)
        mb = QtWidgets.QMessageBox
        with patch.object(mb, 'question', return_value=mb.Save), patch.object(
                self.window, '_save_session', return_value=None):
            self.assertFalse(self.window._close_session())
            self.assertIsNotNone(self.window.player.cache)
        with patch.object(mb, 'question', return_value=mb.Discard):
            self.assertTrue(self.window._close_session())
        self.assertEqual(Path(saved).read_bytes(), before)
        self.assert_blank()
        self.load_clip()

    def test_open_session_picker_can_reach_autosaves(self):
        self.load_clip()
        recovery = self.dir / 'recovery'
        autosave = recovery / 'unnamed.frsession'
        self.window.session_controller.save_recovery(str(autosave))
        self.assertTrue(autosave.exists())

        def choose(dialog):
            self.assertTrue(any(u.toLocalFile() == str(recovery)
                                for u in dialog.sidebarUrls()))
            self.assertIn('*.frsession', dialog.nameFilters()[0])
            dialog.selectFile(str(autosave))
            return QtWidgets.QDialog.Accepted

        with patch.object(self.window, '_recovery_directory', return_value=str(recovery)), \
                patch.object(window, 'exec_modal', side_effect=choose):
            self.window._choose_session()
        self.assertEqual(self.window.session_controller.path, str(autosave))
        self.assertEqual(Path(self.window.info.path), self.clip)

    def test_open_empty_session_clears_previous_picture_and_cache(self):
        self.load_clip()
        empty = SessionController().save(str(self.dir / 'Empty.frsession'))
        self.window._open_session(empty)
        self.assertEqual(self.window.session_controller.path, empty)
        self.assert_blank()
