# -*- coding: utf-8 -*-
"""Qt binding shim.

Resolves PySide6 (Maya 2025+) or PySide2 (Maya 2024) once, so the rest of the
package imports Qt from a single place and never branches on the binding again.
Multimedia is optional: HAVE_MULTIMEDIA tells the player whether the smooth
QMediaPlayer path is available or whether it must fall back to frame stepping.
"""
from __future__ import absolute_import

from contextlib import contextmanager

try:
    from PySide6 import QtCore, QtGui, QtWidgets
    from shiboken6 import getCppPointer, wrapInstance
    BINDING = 'PySide6'
except ImportError:  # Maya 2024 and earlier
    from PySide2 import QtCore, QtGui, QtWidgets
    from shiboken2 import getCppPointer, wrapInstance
    BINDING = 'PySide2'

Signal = QtCore.Signal
Slot = QtCore.Slot

# QAction/QActionGroup/QShortcut moved from QtWidgets (Qt5) to QtGui (Qt6).
QAction = QtGui.QAction if hasattr(QtGui, 'QAction') else QtWidgets.QAction
QActionGroup = QtGui.QActionGroup if hasattr(QtGui, 'QActionGroup') else QtWidgets.QActionGroup
QShortcut = QtGui.QShortcut if hasattr(QtGui, 'QShortcut') else QtWidgets.QShortcut

# Qt 5 and Qt 6 diverge across the whole multimedia API, so the player adapter
# keys every difference off this one flag.
IS_QT5 = QtCore.qVersion().startswith('5.')

# Multimedia is deliberately lazy. A Maya UI can review silent media and
# stills without loading the audio/video framework at tool startup.
_MEDIA_NAMES = ('QMediaPlayer', 'QAudioOutput', 'QMediaContent', 'QVideoSink',
                'QVideoFrame', 'QAbstractVideoSurface', 'QAbstractVideoBuffer')
_media_api = None


def multimedia():
    global _media_api
    if _media_api is None:
        from importlib import import_module
        try:
            module = import_module(BINDING + '.QtMultimedia')
        except Exception:
            module = None
        api = {name: getattr(module, name, None) for name in _MEDIA_NAMES}
        api['HAVE_MULTIMEDIA'] = api['QMediaPlayer'] is not None
        _media_api = api
    return _media_api


def __getattr__(name):
    # Preserve the existing qtcompat imports for support tools and extensions.
    if name == 'HAVE_MULTIMEDIA' or name in _MEDIA_NAMES:
        return multimedia()[name]
    raise AttributeError(name)

try:
    import maya.cmds as cmds
    import maya.OpenMayaUI as omui
    from maya.app.general.mayaMixin import MayaQWidgetDockableMixin
    HAVE_MAYA_DOCKING = True
except ImportError:
    cmds = None
    omui = None
    HAVE_MAYA_DOCKING = False

    class MayaQWidgetDockableMixin(object):
        """Standalone-compatible substitute preserving the Maya class MRO."""
        def __init__(self, parent=None, *args, **kwargs):
            super(MayaQWidgetDockableMixin, self).__init__(parent)


def maya_main_window():
    """Return Maya's main window as a QWidget, or None when standalone."""
    if omui is None:
        return None
    try:
        ptr = omui.MQtUtil.mainWindow()
        return wrapInstance(int(ptr), QtWidgets.QWidget) if ptr else None
    except Exception:
        return None


def add_to_current_maya_layout(widget):
    """Attach an existing mixin widget during workspace-control restoration."""
    if omui is None:
        return False
    try:
        parent = omui.MQtUtil.getCurrentParent()
        pointer, *_ = getCppPointer(widget)
        if pointer and parent:
            omui.MQtUtil.addWidgetToMayaLayout(int(pointer), int(parent))
            return True
    except Exception:
        pass
    return False


@contextmanager
def quiet_signals(*objects):
    """Temporarily block Qt signals, preserving an outer block or an exception."""
    previous = []
    try:
        for obj in objects:
            previous.append((obj, obj.blockSignals(True)))
        yield
    finally:
        for obj, blocked in reversed(previous):
            obj.blockSignals(blocked)


def exec_modal(widget, *args):
    """Run a Qt dialog or menu under either supported binding."""
    return (getattr(widget, 'exec', None) or widget.exec_)(*args)
