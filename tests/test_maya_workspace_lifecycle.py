"""Qt lifecycle checks with Maya's workspace calls stubbed."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_media_environment import ROOT  # registers checkout alias

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
try:
    from framereviewer.app import window as viewer
    from framereviewer.core import qtcompat
    from framereviewer.core.qtcompat import QtCore, QtGui, QtWidgets
except ImportError:
    QtWidgets = None


@unittest.skipUnless(QtWidgets, 'Qt is required')
class MayaWorkspaceLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        viewer.FrameReviewerWindow._instance = None

    def tearDown(self):
        viewer.FrameReviewerWindow._instance = None
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        self.app.processEvents()

    def test_retained_restore_uses_child_pointer_not_a_registered_control(self):
        class MayaQtStub:
            @staticmethod
            def getCurrentParent():
                return 123

            @staticmethod
            def addWidgetToMayaLayout(child, parent):
                self.assertEqual((child, parent), (456, 123))

        with patch.object(qtcompat, 'omui', SimpleNamespace(MQtUtil=MayaQtStub)), patch.object(
                qtcompat, 'getCppPointer', return_value=(456, 999)):
            self.assertTrue(qtcompat.add_to_current_maya_layout(QtWidgets.QWidget()))

    def test_legacy_close_command_and_dock_hook_only_schedule_cleanup(self):
        with patch.object(viewer, 'add_to_current_maya_layout', return_value=True):
            reviewer = viewer.FrameReviewerWindow.restore_ui()
        self.assertTrue(reviewer._maya_workspace_owned)
        self.addCleanup(reviewer.deleteLater)

        with patch.object(reviewer, 'close', side_effect=AssertionError('child close')), \
                patch.object(reviewer, 'deleteLater', side_effect=AssertionError('child delete')):
            self.assertTrue(viewer.shutdown_ui())  # legacy persisted workspace closeCommand
            reviewer.dockCloseEventTriggered()
            event = QtGui.QCloseEvent()
            reviewer.closeEvent(event)
            self.assertTrue(event.isAccepted())
            self.assertFalse(reviewer._closed)
            self.assertTrue(reviewer._dock_close_timer.isActive())
            self.app.processEvents()
        self.assertTrue(reviewer._closed)
        self.assertIsNone(viewer.FrameReviewerWindow._instance)

    def test_file_close_requests_maya_host_close_not_child_close(self):
        reviewer = viewer.FrameReviewerWindow()
        reviewer._maya_workspace_owned = True
        self.addCleanup(reviewer.deleteLater)
        with patch.object(viewer, 'cmds') as cmds, patch.object(
                reviewer, 'close', side_effect=AssertionError('child close')):
            reviewer._close_viewer()
        cmds.workspaceControl.assert_called_once_with(
            reviewer._workspace_control, edit=True, close=True)
        reviewer.shutdown()

    def test_explicit_reload_deletes_host_without_closing_its_child(self):
        reviewer = viewer.FrameReviewerWindow()
        reviewer._maya_workspace_owned = True
        viewer.FrameReviewerWindow._instance = reviewer
        self.addCleanup(reviewer.deleteLater)
        calls = []

        class MayaCommandsStub:
            @staticmethod
            def workspaceControl(*_args, **_kw):
                return True

            @staticmethod
            def deleteUI(*args, **kw):
                calls.append((args, kw))
                self.assertTrue(viewer.shutdown_ui())  # native re-entry into legacy closeCommand
                self.assertFalse(reviewer._dock_close_timer.isActive())

        with patch.object(viewer, 'cmds', MayaCommandsStub()), patch.object(
                reviewer, 'close', side_effect=AssertionError('child close')), patch.object(
                reviewer, 'deleteLater', side_effect=AssertionError('child delete')):
            self.assertTrue(viewer.shutdown_ui(delete_workspace=True))
        self.assertEqual(calls, [((reviewer._workspace_control,), {'control': True})])
        self.assertTrue(reviewer._closed)

    def test_failed_attachment_does_not_recreate_workspace_from_restore_script(self):
        with patch.object(viewer, 'add_to_current_maya_layout', return_value=False), \
                patch.object(viewer.FrameReviewerWindow, 'show_ui') as show:
            self.assertIsNone(viewer.FrameReviewerWindow.restore_ui())
        show.assert_not_called()
        self.assertIsNone(viewer.FrameReviewerWindow._instance)
