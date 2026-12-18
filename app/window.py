# -*- coding: utf-8 -*-
"""FrameReviewer: a dock-free Maya media review and finishing player.

The layout follows RV's shape -- a menu bar on top where every visual item and
playback setting has a home, a maximal central viewer, a slim side panel for
crop/output data, and a thin transport at the bottom. The window owns no
playback logic; it binds widgets and menu actions to the Player's state and to
the ffmpeg jobs (waveform, thumbnails, tracking, export).
"""
from __future__ import absolute_import

import bisect
import copy
import html
import json
import os
import shutil
import tempfile
import glob
import sys

from ..core.qtcompat import (QtCore, QtGui, QtWidgets, QAction, QActionGroup, QShortcut,
                       HAVE_MAYA_DOCKING,
                       MayaQWidgetDockableMixin, maya_main_window,
                       add_to_current_maya_layout, cmds)
from .. import style
from ..core import utils
from ..core.scratch import start_scratch_sweep
from ..media import ffmpeg as ffmpegtools
from ..media.background import LatestMediaWork
from ..viewer.surface import PlaybackSurface
from ..viewer.timeline import MarkedTimelineSlider
from ..playback.player import Player, CacheSettings, display_files
from ..playback.composite import CompositeCache
from ..playback.waveform import WaveformJob
from ..playback.thumbnails import ThumbnailStripJob
from ..viewer.tracking_options import TRACKING_MODES, tracking_installed
from .settings import Settings
from ..core.undo import UndoStack
from . import scene_state
from .scene_state import ScenePersistence
from .session_controller import SessionController
from ..media.resolver import SourceResolver, collapse_sequences, folder_media
from ..viewer.surface import dropped_paths
from ..media.playlist import PlaylistPanel
from ..playback import composition as composition_mod
from ..notes import serialization as note_serialization
from ..notes.tool_registry import TOOL_SPECS as NOTE_TOOL_SPECS, TOOL_BY_ID, tool_defaults
from ..tools import WORKSPACE_TOOLS
from ..widgets import CompactStack, OptionBoxAction, VolumeButton
from ..widgets.sidebar import SidebarBuilder, sidebar_field, sidebar_scroll
from ..widgets.sidebar_style import sidebar_stylesheet

THUMB_LANE_H = 36
SPEEDS = (0.25, 0.5, 1.0, 1.5, 2.0, 3.0)
ICON_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'icons')


def _probe_open_request(binary, path, options):
    """Probe an already-resolved user open or resolve a startup source."""
    if isinstance(options, SourceResolver):
        item = options.resolve(path)
        if item.kind not in ('media', 'sequence') or not item.exists:
            raise OSError('Saved media unavailable: {}'.format(path))
        path, options = item.local_path, item.sequence_pattern
    return ffmpegtools.probe(binary, QtGui.QImageReader, path,
                             sequence_pattern=options)


class FrameReviewerWindow(MayaQWidgetDockableMixin, QtWidgets.QDialog):
    _instance = None
    _object_name = 'FramestoreFrameReviewer'
    _workspace_control = _object_name + 'WorkspaceControl'

    def __init__(self, parent=None):
        super(FrameReviewerWindow, self).__init__(parent=parent)
        self.setObjectName(self._object_name)
        self.setWindowTitle('FrameReviewer')
        self.resize(1180, 700)
        self.setAttribute(QtCore.Qt.WA_DeleteOnClose, True)
        self.setAcceptDrops(True)
        start_scratch_sweep()

        self.ffmpeg = ffmpegtools.find_binary('ffmpeg', verify=False)
        self.ffprobe = ffmpegtools.find_binary('ffprobe', verify=False)

        self.info = None
        # A/B review: a user-set reference clip and the latest playblast, which
        # the Toggle Reference action swaps the viewer between.
        self._reference_path = None
        self._playblast_path = None
        # True while restoring saved scene state, so loading media then does not
        # overwrite the scene's stored state with the half-restored values.
        self._restoring_scene_state = False
        self._scene_restore_generation = 0
        self._scene_restore_loading = False
        self._navigation_generation = 0
        self._media_open_generation = 0
        probe_binary = self.ffprobe
        self._launch_state = None
        self._launch_media = None
        self._open_probe = LatestMediaWork(
            lambda path, options: _probe_open_request(probe_binary, path, options))
        self._open_probe_timer = QtCore.QTimer(self)
        self._open_probe_timer.setInterval(12)
        self._open_probe_timer.timeout.connect(self._finish_media_probe)
        self._lane_timer = QtCore.QTimer(self)
        self._lane_timer.setSingleShot(True)
        self._lane_timer.setInterval(120)
        self._lane_timer.timeout.connect(self._start_open_lanes)
        self._needs_open_lanes = False
        self._crop_edit_generation = 0
        self._pending_crop_track = None
        self._closed = False
        self._shutting_down = False
        self._shutdown_clean = None
        self._shutdown_pending_jobs = []
        self._markers = set()

        # The one persisted-state store, created before any widget so their
        # build-time signals can read and write it without ordering guards.
        self.settings = Settings()
        self.session_controller = SessionController()
        self.source_resolver = SourceResolver(self.session_controller.mapper)
        self._restoring_review = False

        # tracking state
        self.tracking_enabled = False
        self.tracked_centers = {}
        self.tracked_quads = {}
        self.tracked_quality = {}
        self.tracked_feature_points = {}
        self._artist_seed_layouts = {}
        self._artist_track_result_mode = None
        self._track_point_flips = (False, False)
        self._track_point_overlay_key = None
        self._stabilization_plan = None
        self.tracking_size = None
        self.tracking_base_size = None
        self.tracking_offset = QtCore.QPointF(0.0, 0.0)
        self._applying_tracked = False
        self._tracking_job = None
        self._pending_tracking_quality = None
        self._tracking_available = tracking_installed()

        # lane generation state
        self._waveform_ready = False
        self._thumbs_ready = False

        # export state
        self._export_job = None
        self._direct_export_pending = []
        self._direct_export_done = []
        self._direct_export_failed = False
        self._direct_export_error = None
        self._direct_export_cancelled = False

        # status-bar task progress (export, tracking, thumbnails, waveform, ...)
        self._tasks = {}
        self._task_order = []
        self._thumb_total = 1
        self._thumb_done = 0

        # undo/redo of drawings, erasings and range edits
        self._undo = UndoStack()
        self._drawing_snapshot = {}
        self._range_snapshot = (0, 0)
        self._suspend_undo = False
        self._history_frame = 0
        self._recent_drawing_edit = False
        self._navigation_step = None
        self._current_draw_mode = 'brush'
        self._draw_tool_sizes = tool_defaults()
        # Shared by the main Tools menu, tool rail and its context menu.
        self._tool_specs = WORKSPACE_TOOLS

        self.surface = PlaybackSurface()
        # Keyboard shortcuts are window-subtree scoped (WidgetWithChildrenShortcut)
        # so they work while docked. That needs a focus target inside the panel:
        # let both the window and the viewer accept focus.
        self.setFocusPolicy(QtCore.Qt.StrongFocus)
        self.surface.setFocusPolicy(QtCore.Qt.StrongFocus)
        # Must exist before _build_ui(): _build_side() assigns playlist_panel
        # and later load reconciliation reads _composition.
        self.playlist_panel = None          # embedded sidebar playlist
        self._composition = None            # active multi-clip composition, if any
        self._applying_composition = False  # guards load<->playlist recursion
        self._build_ui()
        # Scope the inspector theme; Maya's menus, viewer, transport and color
        # management retain their own palette and rendering behavior.
        self.setStyleSheet(sidebar_stylesheet())

        self.cache_policy = CacheSettings.from_settings(self.settings)
        self.player = Player(
            self.ffmpeg, self.surface, self, self.cache_policy)
        self.waveform_job = WaveformJob(self.ffmpeg, self)
        self.thumb_job = ThumbnailStripJob(self.ffmpeg, self)
        self._sync_offset = None
        self._sync_updating = False
        self._last_maya_frame = None
        self._queued_maya_frame = None
        self._queued_player_frame = None
        self._maya_sync_timer = QtCore.QTimer(self)
        self._maya_sync_timer.setInterval(20)
        self._maya_sync_timer.timeout.connect(self._sync_from_maya)
        # Writing Maya's currentTime synchronously inside a video frameChanged
        # callback re-enters Maya's evaluation and can crash during scrub/play.
        # Defer writes and cap their rate; likewise coalesce Maya scrub reads.
        self._maya_write_timer = QtCore.QTimer(self)
        self._maya_write_timer.setSingleShot(True)
        self._maya_write_timer.timeout.connect(self._flush_maya_write)
        self._maya_read_timer = QtCore.QTimer(self)
        self._maya_read_timer.setSingleShot(True)
        self._maya_read_timer.timeout.connect(self._flush_maya_scrub)

        # Save review state into the Maya scene on write; restore it on open.
        self._scene_persistence = ScenePersistence(self)
        # Recovery is deliberately infrequent. ScenePersistence already writes
        # fileInfo on Maya's actual scene save and we flush on window shutdown.
        # Normal navigation does not qualify as an edit or start this timer.
        self._scene_state_timer = QtCore.QTimer(self)
        self._scene_state_timer.setSingleShot(True)
        self._scene_state_timer.setInterval(120000)
        self._scene_state_timer.timeout.connect(self._write_scene_state)

        # Project the session onto the playlist immediately. SessionController
        # predates all UI construction and survives decoder/representation swaps.
        self.playlist_panel.set_session(self.session_controller)

        self._connect()
        self._restore_preferences()
        self._update_tracking_input()
        self._current_flip_h = self.act_flip_h.isChecked()
        self._current_flip_v = self.act_flip_v.isChecked()
        self._connect_preference_saving()
        # Restore persisted onion settings after UI wiring; these settings are
        # display-only and never modify the exported annotation data.
        for control, setting in (
                (self.onion_enable, self.settings.get_bool('onion/enabled', False)),
                (self.onion_before, self.settings.get_int('onion/before', 2)),
                (self.onion_after, self.settings.get_int('onion/after', 2)),
                (self.onion_opacity, self.settings.get_int('onion/opacity', 35)),
                (self.onion_falloff, self.settings.get_bool('onion/falloff', True)),
                (self.onion_tint, self.settings.get_bool('onion/tint', True))):
            control.blockSignals(True)
            if isinstance(control, QtWidgets.QCheckBox):
                control.setChecked(setting)
            else:
                control.setValue(setting)
            control.blockSignals(False)
        self._update_onion_skin()
        self._set_enabled(False)
        self.surface.set_placeholder_visible(True)
        # Restore any media the current scene was reviewing (and arm the
        # save/open callbacks for subsequent scene writes and opens).
        self._scene_persistence.install()
        self._restore_scene_state_on_launch()

    # ------------------------------------------------------------------ UI
    def _restore_preferences(self):
        settings = self.settings
        # First launch defaults to Loop ON. Once changed, respect the user.
        loop_default = 'loop' if settings.get_bool('playback/loop', True) else 'once'
        loop_mode = settings.get_str('playback/loop_mode', loop_default)
        if loop_mode not in ('once', 'loop', 'ping_pong'):
            loop_mode = loop_default
        self.act_loop.setChecked(loop_mode == 'loop')
        self.act_ping_pong.setChecked(loop_mode == 'ping_pong')
        self.player.set_loop_mode(loop_mode)
        playback_policy = settings.get_str('playback/policy', 'realtime')
        if playback_policy not in ('realtime', 'play_all'):
            playback_policy = 'realtime'
        self.act_realtime.setChecked(playback_policy == 'realtime')
        self.act_play_all.setChecked(playback_policy == 'play_all')
        self.player.set_playback_policy(playback_policy)
        self.act_scrub_previews.setChecked(self.cache_policy.scrub_previews)
        decode_action = self.decode_actions.get(self.cache_policy.decode_width)
        if decode_action is not None:
            decode_action.setChecked(True)
        cache_mode = self.cache_policy.cache_mode
        self.cache_mode_actions[cache_mode].setChecked(True)
        self.player.set_cache_mode(cache_mode)
        selected_mode = settings.get_int('tracking/mode', 1)
        selected_index = self.tracking_mode.findData(selected_mode)
        if selected_index >= 0:
            self.tracking_mode.setCurrentIndex(selected_index)
        self.act_thumbs.setChecked(settings.get_bool('view/thumbnails', True))
        self.act_wave.setChecked(settings.get_bool('view/waveform', True))
        first_organized_launch = not settings.contains('ui/organized_layout_v2')
        self.act_side.setChecked(
            True if first_organized_launch else
            settings.get_bool('view/side_panel', True))
        for act, key in ((self.act_toolbar, 'view/toolbar'),
                         (self.act_timeline, 'view/timeline'),
                         (self.act_transport, 'view/transport'),
                         (self.act_statusbar, 'view/statusbar')):
            act.setChecked(settings.get_bool(key, True))
        settings.set('ui/organized_layout_v2', True)
        self.act_crop.setChecked(settings.get_bool('view/crop_overlay', True))
        self.reference_point_cb.setChecked(
            self._tracking_available and settings.get_bool('tracking/reference_point', False))
        composition_mode = settings.get_str(
            'view/composition',
            'safe' if settings.get_bool('view/safe_areas', False) else 'off')
        composition_index = self.composition_combo.findData(composition_mode)
        self.composition_combo.setCurrentIndex(max(0, composition_index))
        self.surface.set_composition_mode(self.composition_combo.currentData())
        self._set_muted(settings.get_bool('playback/muted', False))
        self.volume_slider.setValue(
            int(utils.clamp(settings.get_int('playback/volume', 50), 0, 100)))
        for mode, default in tuple(self._draw_tool_sizes.items()):
            key = 'draw/width' if mode == 'brush' else 'draw/width/' + mode
            maximum = TOOL_BY_ID[mode].max_size
            self._draw_tool_sizes[mode] = int(utils.clamp(
                settings.get_int(key, default), 1, maximum))
        for control, key, default in (
            (self.draw_opacity, 'draw/opacity', 100),
            (self.draw_smoothing, 'draw/smoothing', 20),
        ):
            control.setValue(settings.get_int(key, default))
        self.draw_width.setValue(self._draw_tool_sizes['brush'])
        self.pressure_size_check.setChecked(settings.get_bool('draw/pressure_size', True))
        self.pressure_opacity_check.setChecked(settings.get_bool('draw/pressure_opacity', False))
        self._set_drawing_color(settings.get_str('draw/color', style.DRAW_DEFAULT))
        self._set_draw_mode('brush')
        self.sync_player_to_maya.setChecked(settings.get_bool('sync/player_to_maya', True))
        self.sync_maya_to_player.setChecked(settings.get_bool('sync/maya_to_player', True))
        self.sync_offset_spin.blockSignals(True)
        self.sync_offset_spin.setValue(settings.get_int('sync/offset', 0))
        self.sync_offset_spin.blockSignals(False)
        # The widget may start in its default state and never emit toggled.
        self.timeline.set_thumbnails_visible(self.act_thumbs.isChecked())
        self.timeline.set_waveform_visible(self.act_wave.isChecked())
        self.review_thumbs_check.setChecked(self.act_thumbs.isChecked())
        self.review_wave_check.setChecked(self.act_wave.isChecked())
        self.crop_overlay_check.setChecked(self.act_crop.isChecked())
        self.side.setVisible(self.act_side.isChecked())
        self.surface.set_crop_visible(self.act_crop.isChecked())
        self._apply_tool_visibility()
        desired_speed = settings.get_float('playback/speed', 1.0)
        self._set_speed(min(SPEEDS, key=lambda speed: abs(speed - desired_speed)))
        geometry = settings.get_bytes('window/geometry')
        if geometry is not None:
            self.restoreGeometry(geometry)
        splitter_state = settings.get_bytes('window/splitter_state')
        if splitter_state is not None:
            self._splitter.restoreState(splitter_state)

    def _connect_preference_saving(self):
        for action, key in (
            (self.act_loop, 'playback/loop'),
            (self.act_thumbs, 'view/thumbnails'),
            (self.act_wave, 'view/waveform'),
            (self.act_side, 'view/side_panel'),
            (self.act_toolbar, 'view/toolbar'),
            (self.act_timeline, 'view/timeline'),
            (self.act_transport, 'view/transport'),
            (self.act_statusbar, 'view/statusbar'),
            (self.act_crop, 'view/crop_overlay'),
            (self.sync_player_to_maya, 'sync/player_to_maya'),
            (self.sync_maya_to_player, 'sync/maya_to_player'),
        ):
            action.toggled.connect(
                lambda enabled, name=key: self.settings.set(name, bool(enabled)))
        self.act_realtime.toggled.connect(
            lambda enabled: enabled and
            self.settings.set('playback/policy', 'realtime'))
        self.act_play_all.toggled.connect(
            lambda enabled: enabled and
            self.settings.set('playback/policy', 'play_all'))
        for mode, cache_action in self.cache_mode_actions.items():
            cache_action.toggled.connect(
                lambda enabled, value=mode: enabled and
                self.settings.set('cache/mode', value))
        self.speed_combo.currentIndexChanged.connect(
            lambda *_: self.settings.set('playback/speed',
                 float(self.speed_combo.currentData() or 1.0)))
        self.tracking_mode.currentIndexChanged.connect(
            lambda *_: self.settings.set('tracking/mode',
                                        int(self.tracking_mode.currentData() or 1)))
        self.volume_slider.valueChanged.connect(
            lambda value: self.settings.set('playback/volume', int(value)))
        for control, key in (
            (self.draw_opacity, 'draw/opacity'),
            (self.draw_smoothing, 'draw/smoothing'),
        ):
            control.valueChanged.connect(
                lambda value, name=key: self.settings.set(name, int(value)))
        self.pressure_size_check.toggled.connect(
            lambda value: self.settings.set('draw/pressure_size', bool(value)))
        self.pressure_opacity_check.toggled.connect(
            lambda value: self.settings.set('draw/pressure_opacity', bool(value)))
        # Speed menu selection calls _set_speed() with combo signals blocked.
        for speed, action in self.speed_actions.items():
            action.triggered.connect(
                lambda _checked=False, value=speed:
                    self.settings.set('playback/speed', float(value)))

    def _save_preferences(self):
        self.settings.set('window/geometry', self.saveGeometry())
        self.settings.set('window/splitter_state', self._splitter.saveState())
        self.settings.sync()

    def _set_media_window_title(self, path=None):
        """Sync Qt's caption with Maya's separately managed workspace title.

        Maya retains workspaceControl labels independently of QWidget title and
        QSettings geometry, so always explicitly reset it for a fresh window.
        """
        title = ('FrameReviewer: ' + os.path.basename(path)) if path else 'FrameReviewer'
        self.setWindowTitle(title)
        if cmds is not None:
            try:
                if cmds.workspaceControl(self._workspace_control, query=True, exists=True):
                    cmds.workspaceControl(self._workspace_control, edit=True, label=title)
            except (RuntimeError, ValueError):
                pass

    def _reset_preferences(self):
        result = QtWidgets.QMessageBox.question(
            self, 'Reset FrameReviewer Preferences',
            'Clear saved FrameReviewer preferences? Defaults will be restored '
            'the next time you open FrameReviewer.',
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No)
        if result == QtWidgets.QMessageBox.Yes:
            # Wipe the store, then stop this live session from writing anything
            # back (its widgets keep their current state until the next launch).
            self.settings.clear()
            self.settings.suspend(True)
            self._populate_recent_menu()

    def _build_ui(self):
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(3)
        root.setMenuBar(self._build_menu())

        self._splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        self._splitter.addWidget(self._build_workspace())
        self.side = self._build_side()
        self._splitter.addWidget(self.side)
        self._splitter.setSizes([820, 360])
        self.side.hide()
        root.addWidget(self._splitter, 1)

        self.timeline = MarkedTimelineSlider()
        root.addWidget(self.timeline)
        self.transport_bar = QtWidgets.QWidget()
        self.transport_bar.setLayout(self._build_transport())
        root.addWidget(self.transport_bar)

        self.progress = QtWidgets.QProgressBar()
        self.progress.setFixedWidth(210)
        self.progress.setTextVisible(True)
        self.progress.setAlignment(QtCore.Qt.AlignCenter)
        self.progress.hide()

        self.status_lbl = QtWidgets.QLabel('Import media to begin.')
        self.status_lbl.setOpenExternalLinks(True)
        self.status_lbl.setTextFormat(QtCore.Qt.RichText)
        self.progress.setFixedHeight(self.status_lbl.sizeHint().height())
        self.status_bar = QtWidgets.QWidget()
        status_row = QtWidgets.QHBoxLayout(self.status_bar)
        status_row.setContentsMargins(4, 1, 4, 1)
        status_row.setSpacing(8)
        status_row.addWidget(self.progress, 0, QtCore.Qt.AlignVCenter)
        status_row.addWidget(self.status_lbl, 1, QtCore.Qt.AlignVCenter)
        root.addWidget(self.status_bar)

    def _build_workspace(self):
        workspace = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(workspace)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)

        rail = QtWidgets.QFrame()
        rail.setObjectName('vcToolRail')
        self.toolbar = rail
        rail.setFixedWidth(50)
        tools = QtWidgets.QVBoxLayout(rail)
        tools.setContentsMargins(4, 9, 4, 7)
        tools.setSpacing(4)
        self._tool_buttons = {}
        self._tool_group = QtWidgets.QButtonGroup(self)
        self._tool_group.setExclusive(True)
        for key, _name, tooltip in self._tool_specs:
            if key in ('draw', 'crop', 'export'):
                divider = QtWidgets.QFrame()
                divider.setObjectName('vcRailDivider')
                divider.setFixedHeight(1)
                tools.addSpacing(6)
                tools.addWidget(divider)
                tools.addSpacing(6)
            button = QtWidgets.QToolButton()
            button.setObjectName('vcToolButton')
            button.setAutoRaise(True)          # flat; the stylesheet draws state
            button.setIcon(self._icon(key))
            button.setIconSize(QtCore.QSize(21, 21))
            button.setToolTip(tooltip)
            button.setAccessibleName(_name)
            button.setCheckable(True)
            button.setFixedSize(40, 40)
            font = button.font()
            font.setBold(True)
            button.setFont(font)
            button.clicked.connect(lambda _checked=False, name=key: self._show_tool(name))
            self._tool_group.addButton(button)
            self._tool_buttons[key] = button
            tools.addWidget(button)
        tools.addStretch(1)

        # Right-click the rail to choose which tools it shows.
        rail.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        rail.customContextMenuRequested.connect(
            lambda pos: self._show_toolbar_menu(rail.mapToGlobal(pos)))

        row.addWidget(rail)
        row.addWidget(self.surface, 1)
        self._tool_buttons['media'].setChecked(True)
        return workspace

    def _tool_enabled(self, key):
        """Whether a rail tool is turned on (settings are the source of truth)."""
        return self.settings.get_bool('toolbar/%s' % key, True)

    def _enabled_tools(self):
        return [key for key, _n, _t in self._tool_specs if self._tool_enabled(key)]

    def _apply_tool_visibility(self):
        """Show/hide each rail button to match its persisted enabled state."""
        for key, button in self._tool_buttons.items():
            button.setVisible(self._tool_enabled(key))

    def _show_toolbar_menu(self, global_pos):
        menu = QtWidgets.QMenu(self)
        header = menu.addAction('Tools')
        header.setEnabled(False)
        menu.addSeparator()
        for key, name, _tooltip in self._tool_specs:
            act = menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(self._tool_enabled(key))
            act.toggled.connect(
                lambda enabled, k=key: self._set_tool_enabled(k, enabled))
        menu.exec_(global_pos) if hasattr(menu, 'exec_') else menu.exec(global_pos)

    def _set_tool_enabled(self, key, enabled):
        # Keep at least one tool in the rail.
        if not enabled and self._enabled_tools() == [key]:
            return
        self.settings.set('toolbar/%s' % key, bool(enabled))
        self._tool_buttons[key].setVisible(enabled)
        # If the active tool was just hidden, fall back to the first enabled one.
        if not enabled and self._tool_buttons[key].isChecked():
            for other in self._enabled_tools():
                self._show_tool(other)
                break

    def _icon(self, name):
        png = os.path.join(ICON_DIR, '{}.png'.format(name))
        return QtGui.QIcon(png if os.path.isfile(png) else
                           os.path.join(ICON_DIR, '{}.svg'.format(name)))

    def _add_option_box_item(self, menu, text, primary_slot, option_slot):
        """Add a menu row with a native-style option box (the square at right).

        Qt's QMenu has no native ``optionBox`` like Maya's MEL menus, so an
        OptionBoxAction renders one. The slots run deferred so the menu fully
        unwinds (and any dialog opens cleanly) after the click.
        """
        action = OptionBoxAction(text, menu)
        action.primaryTriggered.connect(
            lambda: QtCore.QTimer.singleShot(0, primary_slot))
        action.optionsTriggered.connect(
            lambda: QtCore.QTimer.singleShot(0, option_slot))
        menu.addAction(action)
        return action

    def _build_menu(self):
        bar = QtWidgets.QMenuBar(self)
        # Keep the menu inside the panel. On macOS a window QMenuBar otherwise
        # becomes the native global menu, where submenu aboutToShow does not
        # fire reliably -- which left Recent Media perpetually empty.
        bar.setNativeMenuBar(False)

        def action(menu, text, slot=None, checkable=False, checked=False, shortcut=None):
            act = QAction(text, self)
            act.setCheckable(checkable)
            act.setChecked(checked)
            if shortcut:
                shortcuts = shortcut if isinstance(shortcut, (tuple, list)) else (shortcut,)
                act.setShortcuts([QtGui.QKeySequence(value) for value in shortcuts])
                act.setShortcutContext(QtCore.Qt.WidgetWithChildrenShortcut)
                # A QAction added only to a menu scopes its shortcut to that
                # (never-focused) menu. Docked in Maya, FrameReviewer is not the
                # active top-level window, so the shortcut never resolves. Also
                # registering the action on the window makes the shortcut fire
                # whenever focus is anywhere inside the panel's widget tree.
                self.addAction(act)
            if slot is not None:
                if checkable:
                    act.toggled.connect(slot)
                else:
                    # triggered(checked) passes a bool; swallow it for no-arg slots.
                    act.triggered.connect(lambda *_: slot())
            menu.addAction(act)
            return act

        # Task-oriented Maya menu hierarchy. Common actions stay one click
        # away; submenus group less frequent options but never nest further.
        # Preserve shortcut ownership and QAction references while moving items.
        file_menu = bar.addMenu('File')
        self.act_open = action(file_menu, 'Open Media or Review…', self._choose_open,
                               shortcut='Ctrl+O')
        self.act_import = action(file_menu, 'Add Media…', self._choose_media, shortcut='I')
        self.recent_menu = file_menu.addMenu('Open Recent')
        self.recent_menu.aboutToShow.connect(self._populate_recent_menu)
        self._populate_recent_menu()
        file_menu.addSeparator()
        action(file_menu, 'Open Session…', self._choose_session)
        action(file_menu, 'Save Session', self._save_session, shortcut='Ctrl+S')
        action(file_menu, 'Save Session As…', self._save_session_as,
               shortcut='Ctrl+Shift+S')
        action(file_menu, 'Recover Session…', self._choose_recovery)
        file_menu.addSeparator()
        notes_menu = file_menu.addMenu('Notes Files')
        action(notes_menu, 'Import Notes…', self._import_notes)
        action(notes_menu, 'Export Notes…', self._export_notes)
        file_menu.addSeparator()
        self.act_export = action(file_menu, 'Export Media…', self._export, shortcut='Ctrl+E')
        file_menu.addSeparator()
        action(file_menu, 'Close FrameReviewer', self.close, shortcut='Ctrl+W')

        edit_menu = bar.addMenu('Edit')
        self.act_undo = action(edit_menu, 'Undo', self._undo_action,
                               shortcut=('Ctrl+Z', 'Z'))
        self.act_redo = action(edit_menu, 'Redo', self._redo_action,
                               shortcut=('Ctrl+Shift+Z', 'Ctrl+Y'))
        edit_menu.addSeparator()
        action(edit_menu, 'Delete Selected', self.surface.delete_selected_strokes)
        action(edit_menu, 'Clear Current Frame', self.surface.clear_current_drawing)
        action(edit_menu, 'Insert Blank Frame', self.surface.create_blank_drawing)
        edit_menu.addSeparator()
        action(edit_menu, 'Delete All Notes…', self._delete_all_notes)
        edit_menu.addSeparator()
        action(edit_menu, 'Reset Preferences…', self._reset_preferences)

        play_menu = bar.addMenu('Playback')
        action(play_menu, 'Play / Pause', lambda: self.player.toggle(), shortcut='Space')
        action(play_menu, 'Previous Frame', lambda: self._scrub(self.player.current_frame - 1),
               shortcut='Left')
        action(play_menu, 'Next Frame', lambda: self._scrub(self.player.current_frame + 1),
               shortcut='Right')
        play_menu.addSeparator()
        action(play_menu, 'Reverse', self._play_reverse, shortcut='J')
        action(play_menu, 'Pause', lambda: self.player.pause(), shortcut='K')
        action(play_menu, 'Forward', self._play_forward, shortcut='L')
        speed_menu = play_menu.addMenu('Playback Speed')
        self._speed_group = QActionGroup(self)
        self.speed_actions = {}
        for value in SPEEDS:
            act = QAction('{:g}×'.format(value), self)
            act.setCheckable(True)
            if value == 3.0:
                act.setToolTip('Movie preview while playing; exact frame when paused')
            act.setChecked(value == 1.0)
            act.triggered.connect(lambda _=False, v=value: self._set_speed(v))
            self._speed_group.addAction(act)
            speed_menu.addAction(act)
            self.speed_actions[value] = act
        play_menu.addSeparator()
        self.act_loop = action(play_menu, 'Loop', self.player_set_loop, checkable=True,
                               shortcut='Shift+L')
        self.act_ping_pong = action(
            play_menu, 'Ping-Pong', self._set_ping_pong, checkable=True)
        range_menu = play_menu.addMenu('In / Out Range')
        action(range_menu, 'Set In Point', self._mark_in, shortcut='[')
        action(range_menu, 'Set Out Point', self._mark_out, shortcut=']')
        action(range_menu, 'Reset In / Out', self._reset_marked_range, shortcut='Shift+R')
        markers_menu = play_menu.addMenu('Frame Markers')
        self.act_toggle_marker = action(
            markers_menu, 'Toggle Marker', self._toggle_frame_marker, shortcut='M')
        self.act_previous_marker = action(
            markers_menu, 'Previous Marker', self._previous_frame_marker,
            shortcut='Ctrl+Left')
        self.act_next_marker = action(
            markers_menu, 'Next Marker', self._next_frame_marker,
            shortcut='Ctrl+Right')
        markers_menu.addSeparator()
        self.act_clear_markers = action(
            markers_menu, 'Clear Markers', self._clear_frame_markers)
        play_menu.addSeparator()
        policy_menu = play_menu.addMenu('Playback Timing')
        self._playback_policy_group = QActionGroup(self)
        self._playback_policy_group.setExclusive(True)
        self.act_realtime = action(
            policy_menu, 'Realtime (audio clock; video may skip)',
            lambda enabled: enabled and
            self.player.set_playback_policy('realtime'),
            checkable=True, checked=True)
        self.act_play_all = action(
            policy_menu, 'Play All Frames',
            lambda enabled: enabled and
            self.player.set_playback_policy('play_all'),
            checkable=True, checked=False)
        self._playback_policy_group.addAction(self.act_realtime)
        self._playback_policy_group.addAction(self.act_play_all)
        decode_menu = play_menu.addMenu('Decode Resolution (Next Open)')
        self._decode_group = QActionGroup(self)
        self._decode_group.setExclusive(True)
        self.decode_actions = {}
        for width, label in ((1280, 'Fast · 1280 px'), (2048, 'Balanced · 2048 px'),
                             (3840, 'Sharp · 3840 px')):
            preset = action(decode_menu, label,
                            lambda enabled, value=width: enabled and self._set_decode_width(value),
                            checkable=True)
            self._decode_group.addAction(preset)
            self.decode_actions[width] = preset
        cache_menu = play_menu.addMenu('Cache')
        self._cache_mode_group = QActionGroup(self)
        self._cache_mode_group.setExclusive(True)
        self.cache_mode_actions = {}
        for key, label in (('off', 'Off'), ('region', 'Region Cache'),
                           ('lookahead', 'Look-Ahead Cache')):
            cache_action = action(
                cache_menu, label,
                lambda enabled, value=key: enabled and
                self.player.set_cache_mode(value),
                checkable=True, checked=key == 'lookahead')
            self._cache_mode_group.addAction(cache_action)
            self.cache_mode_actions[key] = cache_action
        cache_menu.addSeparator()
        self.act_scrub_previews = action(
            cache_menu, 'Instant Scrub Previews',
            self._set_scrub_previews, checkable=True)
        self.act_scrub_previews.setToolTip(
            'Build temporary navigation previews without changing review or export frames.')
        # A source-owned interpretation choice, not a global preference. The
        # default explicitly keeps legacy skip-holes playback; other choices
        # play an actual signed source-frame timeline with visible holes.
        missing_menu = play_menu.addMenu('Missing Sequence Frames')
        self._missing_group = QActionGroup(self)
        self._missing_group.setExclusive(True)
        self.missing_actions = {}
        for mode, label in (('skip', 'Skip Missing (Existing Frames)'),
                            ('hold', 'Hold Previous Frame'),
                            ('black', 'Black'), ('checker', 'Checker'),
                            ('error', 'Error Placeholder')):
            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(mode == 'skip')
            act.setEnabled(False)
            act.triggered.connect(lambda _=False, value=mode:
                                  self._set_missing_frame_policy(value))
            self._missing_group.addAction(act)
            missing_menu.addAction(act)
            self.missing_actions[mode] = act

        view_menu = bar.addMenu('View')
        action(view_menu, 'Fit Media to View', self.surface.fit_view, shortcut='F')
        action(view_menu, 'Zoom In', lambda: self.surface.zoom_by(1.25), shortcut='Ctrl++')
        action(view_menu, 'Zoom Out', lambda: self.surface.zoom_by(0.8), shortcut='Ctrl+-')
        self.act_fullscreen = action(view_menu, 'Full Screen', self._toggle_fullscreen,
                                     checkable=True, checked=False, shortcut='F11')
        view_menu.addSeparator()
        action(view_menu, 'Open Playlist', self._show_playlist)
        panels_menu = view_menu.addMenu('Show Panels')
        self.act_toolbar = action(panels_menu, 'Tool Rail', self._toggle_toolbar,
                                  checkable=True, checked=True)
        self.act_side = action(panels_menu, 'Properties', self._toggle_side,
                               checkable=True, checked=False)
        self.act_timeline = action(panels_menu, 'Timeline', self._toggle_timeline,
                                   checkable=True, checked=True)
        self.act_transport = action(panels_menu, 'Playback Controls', self._toggle_transport,
                                    checkable=True, checked=True)
        self.act_statusbar = action(panels_menu, 'Status Bar', self._toggle_statusbar,
                                    checkable=True, checked=True)
        view_menu.addSeparator()
        overlays_menu = view_menu.addMenu('Overlays')
        self.act_thumbs = action(overlays_menu, 'Timeline Thumbnails', self._toggle_thumbnails,
                                 checkable=True, checked=True)
        self.act_wave = action(overlays_menu, 'Audio Waveform', self._toggle_waveform,
                               checkable=True, checked=True)
        self.act_onion = action(overlays_menu, 'Neighboring Notes (Onion Skin)',
                                self._toggle_onion, checkable=True,
                                shortcut='Ctrl+Shift+O')
        self.act_crop = action(overlays_menu, 'Crop Overlay', self.surface.set_crop_visible,
                               checkable=True, checked=True)
        view_menu.addSeparator()
        self.act_flip_h = action(view_menu, 'Flip Horizontally', self._on_flip_changed,
                                 checkable=True, shortcut='Shift+X')
        self.act_flip_v = action(view_menu, 'Flip Vertically', self._on_flip_changed,
                                 checkable=True, shortcut='Shift+Y')
        action(view_menu, 'Rotate View 90° Clockwise',
               lambda: self._rotate_view(90))
        action(view_menu, 'Rotate View 90° Counterclockwise',
               lambda: self._rotate_view(-90))
        action(view_menu, 'Reset View Rotation',
               lambda: self._set_view_rotation(0))
        tools_menu = bar.addMenu('Tools')
        for key, name, tooltip in self._tool_specs:
            shortcut = {'media': 'V', 'playlist': 'P', 'crop': 'C', 'draw': 'D',
                        'track': 'T', 'review': 'R', 'export': 'X',
                        'shotgrid': 'G'}.get(key)
            act = action(tools_menu, name, lambda selected=key: self._show_tool(selected),
                         shortcut=shortcut)
            act.setToolTip(tooltip)
        tools_menu.addSeparator()
        annotation_tools = tools_menu.addMenu('Annotation Tools')
        action(annotation_tools, 'Brush', lambda: self._activate_draw_mode('brush'),
               shortcut='B')
        action(annotation_tools, 'Eraser', lambda: self._activate_draw_mode('eraser'),
               shortcut='E')
        reference_menu = tools_menu.addMenu('Reference / Compare')
        self.act_set_reference = action(
            reference_menu, 'Set Current as Reference', self._set_reference)
        self.act_toggle_reference = action(
            reference_menu, 'Toggle Reference / Playblast',
            self._toggle_reference_playblast)
        self.act_toggle_reference.setEnabled(False)
        maya_menu = tools_menu.addMenu('Maya Integration')
        self._add_option_box_item(
            maya_menu, 'Playblast Current Shot',
            self._playblast_current_shot, self._show_playblast_options)
        action(maya_menu, 'Build Camera Sequencer Playlist…',
               self._build_sequencer_playlist)

        help_menu = bar.addMenu('Help')
        action(help_menu, 'Playback Diagnostics…', self._show_playback_diagnostics)
        action(help_menu, 'Capabilities / Support Report…', self._support_report)
        action(help_menu, 'About FrameReviewer', self._about)
        # Qt/PySide2 can garbage-collect Python-owned QMenu wrappers created
        # through addMenu(str), leaving QAction.menu() with a deleted QObject.
        # Keep all menus alive for the entire window, especially nested menus.
        self._menu_bar = bar
        self._menus_keepalive = (
            file_menu, self.recent_menu, notes_menu,
            edit_menu, play_menu, speed_menu,
            range_menu, markers_menu, policy_menu, cache_menu,
            missing_menu,
            view_menu, panels_menu, overlays_menu, tools_menu,
            annotation_tools, reference_menu, maya_menu, help_menu)
        return bar

    def _build_side(self):
        side = QtWidgets.QWidget()
        side.setObjectName('vcSide')
        side.setMinimumWidth(306)
        side.setMaximumWidth(460)
        column = QtWidgets.QVBoxLayout(side)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)

        header_frame = QtWidgets.QFrame()
        header_frame.setObjectName('vcSideHeader')
        header = QtWidgets.QVBoxLayout(header_frame)
        header.setContentsMargins(12, 7, 10, 7)
        heading_row = QtWidgets.QHBoxLayout()
        heading_row.setSpacing(10)
        self.tool_header_icon = QtWidgets.QLabel()
        self.tool_header_icon.setObjectName('vcSideIcon')
        self.tool_header_icon.setFixedSize(30, 30)
        self.tool_header_icon.setAlignment(QtCore.Qt.AlignCenter)
        self.tool_header_icon.setPixmap(self._icon('media').pixmap(21, 21))
        heading_row.addWidget(self.tool_header_icon)
        heading_text = QtWidgets.QVBoxLayout()
        heading_text.setContentsMargins(0, 0, 0, 0)
        heading_text.setSpacing(1)
        self.tool_title = QtWidgets.QLabel('Media')
        self.tool_title.setObjectName('vcSideTitle')
        self.tool_title.setTextFormat(QtCore.Qt.PlainText)
        heading_text.addWidget(self.tool_title)
        self.tool_subtitle = QtWidgets.QLabel('Source and clip information')
        self.tool_subtitle.setObjectName('vcToolSubtitle')
        self.tool_subtitle.setTextFormat(QtCore.Qt.PlainText)
        self.tool_subtitle.setWordWrap(True)
        heading_text.addWidget(self.tool_subtitle)
        heading_row.addLayout(heading_text, 1)
        self.tool_shortcut_hint = QtWidgets.QLabel('V')
        self.tool_shortcut_hint.setObjectName('vcSideShortcut')
        self.tool_shortcut_hint.setToolTip('Tool shortcut')
        self.tool_shortcut_hint.setAlignment(QtCore.Qt.AlignCenter)
        heading_row.addWidget(self.tool_shortcut_hint)
        close = QtWidgets.QToolButton()
        close.setObjectName('vcSideClose')
        close.setText('×')
        close.setFixedSize(29, 29)
        close.setAccessibleName('Close Properties')
        close.setToolTip('Hide Properties panel')
        close.clicked.connect(lambda: self.act_side.setChecked(False))
        heading_row.addWidget(close, 0, QtCore.Qt.AlignTop)
        header.addLayout(heading_row)
        column.addWidget(header_frame)

        self.tool_stack = QtWidgets.QStackedWidget()
        column.addWidget(self.tool_stack, 1)
        self._tool_pages = {}
        sidebar = SidebarBuilder(self.tool_stack, self._tool_pages)
        page, section, hint = sidebar.page, sidebar.section, sidebar.hint
        numeric_control = sidebar.numeric_control

        media_page = page('media')
        source = section(media_page, None)
        self.media_name = QtWidgets.QLabel('No media')
        self.media_name.setObjectName('vcSideTitle')
        self.media_name.setTextFormat(QtCore.Qt.PlainText)
        self.media_name.setWordWrap(True)
        source.addWidget(self.media_name)
        self.media_lbl = QtWidgets.QLabel()
        self.media_lbl.setProperty('dim', True)
        self.media_lbl.setWordWrap(True)
        source.addWidget(self.media_lbl)
        self.media_import_btn = QtWidgets.QPushButton('Open Media…')
        self.media_import_btn.setIcon(self._icon('media'))
        self.media_import_btn.setProperty('role', 'primary')
        sidebar.action_bar('media').addWidget(self.media_import_btn)
        sidebar.rule(media_page)
        navigation = section(media_page, 'Markers')
        self.media_prev_marker_btn = QtWidgets.QPushButton('Previous Marker')
        self.media_next_marker_btn = QtWidgets.QPushButton('Next Marker')
        self.media_prev_marker_btn.setIcon(self._icon('previous'))
        self.media_next_marker_btn.setIcon(self._icon('next'))
        marker_row = QtWidgets.QHBoxLayout()
        marker_row.addWidget(self.media_prev_marker_btn)
        marker_row.addWidget(self.media_next_marker_btn)
        navigation.addLayout(marker_row)
        media_page.addStretch(1)

        playlist_page = page('playlist', scrollable=False)
        playlist_page.setContentsMargins(0, 0, 0, 0)
        self.playlist_panel = PlaylistPanel()
        self.playlist_panel.compositionChanged.connect(
            self._on_composition_changed)
        self.playlist_panel.comparisonParametersChanged.connect(
            self._on_comparison_parameters_changed)
        self.playlist_panel.sourcesChanged.connect(
            lambda _ids: self._schedule_scene_state_save())
        self.playlist_panel.relinkRequested.connect(self._relink_source)
        self.playlist_panel.activateRequested.connect(self._activate_source)
        self.playlist_panel.roleRequested.connect(self._switch_source_role)
        playlist_page.addWidget(self.playlist_panel, 1)

        crop_page = page('crop')
        crop_options = section(crop_page, 'Frame bounds')
        self.crop_help = hint('Drag on the image or enter exact pixel values.')
        crop_options.addWidget(self.crop_help)
        self.crop_lbl = QtWidgets.QLabel('Full frame')
        self.crop_lbl.setWordWrap(True)
        self.crop_lbl.setProperty('dim', True)
        grid = QtWidgets.QGridLayout()
        self._crop_fields = []
        for i, caption in enumerate(('Left', 'Top', 'Width', 'Height')):
            label = QtWidgets.QLabel(caption)
            label.setProperty('dim', True)
            field = QtWidgets.QSpinBox()
            field.setRange(0 if i < 2 else 2, 32768)
            field.setKeyboardTracking(False)
            field.setAccessibleName('Crop ' + caption + ' in pixels')
            field.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
            label.setBuddy(field)
            row, col = divmod(i, 2)
            grid.addWidget(label, row * 2, col)
            grid.addWidget(field, row * 2 + 1, col)
            self._crop_fields.append(field)
        crop_options.addLayout(grid)
        self.crop_overlay_check = QtWidgets.QCheckBox('Show crop overlay')
        self.crop_overlay_check.setChecked(True)
        self.clear_crop_btn = QtWidgets.QPushButton('Full Frame')
        self.clear_crop_btn.setToolTip('Remove the crop and return to the full frame')
        self.apply_crop_btn = QtWidgets.QPushButton('Apply Crop')
        self.apply_crop_btn.setProperty('role', 'primary')
        self.apply_crop_btn.setEnabled(False)
        self.clear_crop_btn.setEnabled(False)
        crop_actions = QtWidgets.QHBoxLayout()
        crop_actions.addWidget(self.apply_crop_btn, 1)
        crop_actions.addWidget(self.clear_crop_btn)
        crop_options.addWidget(self.crop_overlay_check)
        crop_footer = sidebar.action_bar('crop')
        crop_footer.addWidget(self.crop_lbl)
        crop_footer.addLayout(crop_actions)
        crop_page.addStretch(1)

        draw_page = page('draw')
        tools_box = section(draw_page, None)
        tool_row = QtWidgets.QHBoxLayout()
        tool_row.setSpacing(3)
        self._draw_mode_buttons = {}
        for spec in NOTE_TOOL_SPECS:
            button = QtWidgets.QToolButton()
            if spec.icon:
                button.setIcon(self._icon(spec.icon))
            else:
                button.setText(spec.label[:1])
                font = button.font()
                font.setBold(True)
                font.setPointSize(font.pointSize() + 2)
                button.setFont(font)
            button.setCheckable(True)
            button.setAutoRaise(False)
            button.setProperty('toolMode', True)
            button.setFixedSize(32, 34)
            button.setIconSize(QtCore.QSize(19, 19))
            button.setToolTip(spec.tooltip)
            button.setAccessibleName(spec.label)
            tool_row.addWidget(button)
            self._draw_mode_buttons[spec.id] = button
        # Compatibility names keep signal wiring and third-party scripts stable
        # while new tools only need one registry entry above.
        self.select_mode_btn = self._draw_mode_buttons['select']
        self.brush_mode_btn = self._draw_mode_buttons['brush']
        self.eraser_mode_btn = self._draw_mode_buttons['eraser']
        self.rect_mode_btn = self._draw_mode_buttons['rectangle']
        self.ellipse_mode_btn = self._draw_mode_buttons['ellipse']
        self.arrow_mode_btn = self._draw_mode_buttons['arrow']
        self.text_mode_btn = self._draw_mode_buttons['text']
        mode_buttons = tuple(self._draw_mode_buttons[spec.id]
                             for spec in NOTE_TOOL_SPECS)
        tool_row.addStretch(1)
        self.brush_mode_btn.setChecked(True)
        self.draw_mode_group = QtWidgets.QButtonGroup(self)
        self.draw_mode_group.setExclusive(True)
        for button in mode_buttons:
            self.draw_mode_group.addButton(button)
        tools_box.addLayout(tool_row)

        sidebar.rule(draw_page)
        brush = section(draw_page, 'Brush')
        sidebar.rule(draw_page)
        keys = section(draw_page, 'Frame notes')
        sidebar.rule(draw_page)
        note_options = section(draw_page, 'Annotation Settings')
        self.draw_tip_title = brush.heading
        self.draw_settings_stack = CompactStack()
        brush.addWidget(self.draw_settings_stack)

        select_settings = QtWidgets.QWidget()
        select_layout = QtWidgets.QVBoxLayout(select_settings)
        select_layout.setContentsMargins(0, 0, 0, 0)
        select_layout.setSpacing(4)
        select_hint = QtWidgets.QLabel(
            'Click a note or drag around several. Shift-click changes the selection.')
        select_hint.setWordWrap(True)
        select_hint.setProperty('dim', True)
        self.delete_selected_btn = QtWidgets.QPushButton('Delete Selected')
        self.delete_selected_btn.setIcon(self._icon('clear-note'))
        select_layout.addWidget(select_hint)
        select_layout.addWidget(self.delete_selected_btn)
        self.draw_settings_stack.addWidget(select_settings)

        draw_settings = QtWidgets.QWidget()
        draw_settings_layout = QtWidgets.QVBoxLayout(draw_settings)
        draw_settings_layout.setContentsMargins(0, 0, 0, 0)
        draw_settings_layout.setSpacing(4)
        self.draw_settings_stack.addWidget(draw_settings)

        self.draw_color_panel = QtWidgets.QWidget()
        color_row = QtWidgets.QHBoxLayout(self.draw_color_panel)
        color_row.setContentsMargins(0, 0, 0, 0)
        color_row.setSpacing(6)
        self.draw_color_btn = QtWidgets.QToolButton()
        self.draw_color_btn.setFixedSize(34, 24)
        self.draw_color_btn.setToolTip('Brush color')
        popup_mode = getattr(QtWidgets.QToolButton, 'InstantPopup', None)
        if popup_mode is None:
            popup_mode = QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup
        self.draw_color_btn.setPopupMode(popup_mode)
        self.draw_color_menu = QtWidgets.QMenu(self.draw_color_btn)
        self.draw_color_picker = None
        self._draw_color = QtGui.QColor(style.DRAW_DEFAULT)
        self.draw_color_menu.aboutToShow.connect(self._ensure_draw_color_picker)
        self.draw_color_btn.setMenu(self.draw_color_menu)
        color_row.addWidget(self.draw_color_btn)
        self.draw_swatches = []
        for color in style.DRAW_SWATCHES:
            swatch = QtWidgets.QToolButton()
            swatch.setFixedSize(22, 22)
            swatch.setToolTip(color)
            swatch.setStyleSheet('background:%s; border:1px solid %s;'
                                 % (color, style.SWATCH_BORDER))
            swatch.setProperty('brushColor', color)
            self.draw_swatches.append(swatch)
            color_row.addWidget(swatch)
        color_row.addStretch(1)
        draw_settings_layout.addWidget(self.draw_color_panel)

        (self.draw_width_slider, self.draw_width,
         self.draw_width_caption, self.draw_width_panel) = numeric_control(
            draw_settings_layout, 'Size', 1, 100, 6, ' px')
        (self.draw_opacity_slider, self.draw_opacity,
         self.draw_opacity_caption, self.draw_opacity_panel) = numeric_control(
            draw_settings_layout, 'Opacity', 1, 100, 100, '%')
        (self.draw_smoothing_slider, self.draw_smoothing,
         self.draw_smoothing_caption, self.draw_smoothing_panel) = numeric_control(
            draw_settings_layout, 'Smooth', 0, 100, 20, '%')

        dynamics = sidebar.subgroup(note_options, 'Pen Pressure')
        self.pressure_card = dynamics.parentWidget()
        dynamics_row = QtWidgets.QHBoxLayout()
        self.pressure_size_check = QtWidgets.QCheckBox('Pressure controls size')
        self.pressure_size_check.setChecked(True)
        self.pressure_opacity_check = QtWidgets.QCheckBox('Pressure controls opacity')
        self.pressure_size_check.setAccessibleName('Pen pressure controls size')
        self.pressure_opacity_check.setAccessibleName('Pen pressure controls opacity')
        self.pressure_size_check.setText('Size')
        self.pressure_opacity_check.setText('Opacity')
        dynamics_row.addWidget(self.pressure_size_check)
        dynamics_row.addWidget(self.pressure_opacity_check)
        dynamics.addLayout(dynamics_row)
        pressure_row = QtWidgets.QHBoxLayout()
        pressure_row.addWidget(QtWidgets.QLabel('Pressure'))
        self.pressure_meter = QtWidgets.QProgressBar()
        self.pressure_meter.setRange(0, 100)
        self.pressure_meter.setValue(0)
        self.pressure_meter.setTextVisible(False)
        pressure_row.addWidget(self.pressure_meter, 1)
        dynamics.addLayout(pressure_row)
        self.tablet_status_lbl = QtWidgets.QLabel('Tablet pressure ready')
        self.tablet_status_lbl.setWordWrap(True)
        self.tablet_status_lbl.setProperty('dim', True)
        dynamics.addWidget(self.tablet_status_lbl)
        draw_nav = QtWidgets.QHBoxLayout()
        self.prev_drawing_btn = QtWidgets.QToolButton()
        self.prev_drawing_btn.setIcon(self._icon('previous'))
        self.prev_drawing_btn.setToolTip('Previous annotated frame')
        self.next_drawing_btn = QtWidgets.QToolButton()
        self.next_drawing_btn.setIcon(self._icon('next'))
        self.next_drawing_btn.setToolTip('Next annotated frame')
        self.drawing_lbl = QtWidgets.QLabel('No notes on this frame')
        self.drawing_lbl.setAlignment(QtCore.Qt.AlignCenter)
        self.drawing_lbl.setWordWrap(True)
        draw_nav.addWidget(self.prev_drawing_btn)
        draw_nav.addWidget(self.drawing_lbl, 1)
        draw_nav.addWidget(self.next_drawing_btn)
        keys.addLayout(draw_nav)

        edit_row = QtWidgets.QHBoxLayout()
        self.undo_drawing_btn = QtWidgets.QToolButton()
        self.undo_drawing_btn.setIcon(self._icon('undo'))
        self.undo_drawing_btn.setToolTip('Undo stroke')
        self.clear_drawing_btn = QtWidgets.QToolButton()
        self.clear_drawing_btn.setIcon(self._icon('clear-note'))
        self.clear_drawing_btn.setToolTip('Remove the current annotation key')
        self.blank_drawing_btn = QtWidgets.QPushButton('Blank Key')
        self.blank_drawing_btn.setProperty('role', 'primary')
        self.blank_drawing_btn.setToolTip(
            'Stop the previous annotation from holding past this frame')
        edit_row.addWidget(self.undo_drawing_btn)
        edit_row.addWidget(self.clear_drawing_btn)
        edit_row.addWidget(self.blank_drawing_btn, 1)
        keys.addLayout(edit_row)

        for button in (self.prev_drawing_btn, self.next_drawing_btn,
                       self.undo_drawing_btn, self.clear_drawing_btn):
            button.setFixedSize(29, 27)
            button.setIconSize(QtCore.QSize(16, 16))
        onion = sidebar.subgroup(note_options, 'Onion Skin')
        self.onion_enable = QtWidgets.QCheckBox('Show neighboring notes')
        onion.addWidget(self.onion_enable)
        depth_row = QtWidgets.QHBoxLayout()
        self.onion_before = QtWidgets.QSpinBox()
        self.onion_after = QtWidgets.QSpinBox()
        self.onion_before.setAccessibleName('Previous annotation keys')
        self.onion_after.setAccessibleName('Next annotation keys')
        for control in (self.onion_before, self.onion_after):
            control.setRange(0, 20)
            control.setValue(2)
        depth_row.addWidget(QtWidgets.QLabel('Before'))
        depth_row.addWidget(self.onion_before)
        depth_row.addWidget(QtWidgets.QLabel('After'))
        depth_row.addWidget(self.onion_after)
        onion.addLayout(depth_row)
        opacity_row = QtWidgets.QHBoxLayout()
        self.onion_opacity = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.onion_opacity.setRange(0, 100)
        self.onion_opacity.setValue(35)
        self.onion_opacity_label = QtWidgets.QLabel('35%')
        opacity_row.addWidget(QtWidgets.QLabel('Opacity'))
        opacity_row.addWidget(self.onion_opacity, 1)
        opacity_row.addWidget(self.onion_opacity_label)
        onion.addLayout(opacity_row)
        option_row = QtWidgets.QHBoxLayout()
        self.onion_falloff = QtWidgets.QCheckBox('Fade distance')
        self.onion_falloff.setChecked(True)
        self.onion_tint = QtWidgets.QCheckBox('Color sides')
        self.onion_tint.setChecked(True)
        option_row.addWidget(self.onion_falloff)
        option_row.addWidget(self.onion_tint)
        onion.addLayout(option_row)
        manage = sidebar.subgroup(note_options, 'Files')
        file_row = QtWidgets.QHBoxLayout()
        self.import_notes_btn = QtWidgets.QToolButton()
        self.import_notes_btn.setIcon(self._icon('import-notes'))
        self.import_notes_btn.setText('Import')
        self.export_notes_btn = QtWidgets.QToolButton()
        self.export_notes_btn.setIcon(self._icon('save-notes'))
        self.export_notes_btn.setText('Export')
        for button in (self.import_notes_btn, self.export_notes_btn):
            button.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
            button.setToolTip(button.text() + ' annotation notes')
            file_row.addWidget(button, 1)
        manage.addLayout(file_row)
        self.delete_all_notes_btn = QtWidgets.QPushButton('Delete All Notes')
        self.delete_all_notes_btn.setIcon(self._icon('clear-note'))
        self.delete_all_notes_btn.setProperty('role', 'danger')
        self.delete_all_notes_btn.setToolTip('Permanently remove every annotation key')
        manage.addWidget(self.delete_all_notes_btn)
        draw_page.addStretch(1)

        track_page = page('track')
        tracker = section(track_page, 'Set up the track')
        track_footer = sidebar.action_bar('track')
        self.tracking_mode = QtWidgets.QComboBox()
        for value, description in TRACKING_MODES:
            self.tracking_mode.addItem(description, value)
        self.tracking_mode.setToolTip(
            'The number of transform constraints. Perspective fits 4 or more '
            'optical-flow image features, with outlier rejection.')
        tracker.addWidget(self.tracking_mode)
        self.track_btn = QtWidgets.QPushButton('Track Forward')
        self.track_btn.setIcon(self._icon('track'))
        self.track_btn.setProperty('role', 'primary')
        self.clear_track_btn = QtWidgets.QPushButton('Clear Track')
        track_footer.addWidget(self.track_btn)
        self.correct_track_btn = QtWidgets.QPushButton('Correct Frame')
        self.correct_track_btn.setToolTip(
            'Position the tracked crop, then bake its offset into THIS '
            'source-frame key only (translation mode). No motion is invented '
            'for other frames; the correction can be undone.')
        self.correct_track_btn.setProperty('role', 'utility')
        self.clear_track_btn.setProperty('role', 'utility')
        track_actions = QtWidgets.QHBoxLayout()
        track_actions.addWidget(self.correct_track_btn)
        track_actions.addWidget(self.clear_track_btn)
        track_options = tracker
        track_footer.addLayout(track_actions)
        sidebar.rule(track_page)
        preview_track = section(track_page, 'Viewer preview')
        self.stabilize_view_cb = QtWidgets.QCheckBox('Stabilize view (preview only)')
        self.stabilize_view_cb.setToolTip(
            'Opt-in preview from verified translation tracks, including the '
            'image, crop, notes and pixel probes in the same native scene. '
            'No pixels are baked or exported; unsupported tracks refuse. '
            'Disable before media delivery.')
        preview_track.addWidget(self.stabilize_view_cb)
        self.artist_points_cb = QtWidgets.QCheckBox('Place points by hand')
        self.artist_points_cb.setChecked(self.settings.get_bool('tracking/place_points', True))
        self.artist_points_cb.setToolTip(
            'Drag the numbered handles onto distinct, high-contrast details. '
            'Turn this off to let the tracker pick its own image features.')
        point_row = QtWidgets.QHBoxLayout()
        point_row.addWidget(self.artist_points_cb, 1)
        self.reset_artist_points_btn = QtWidgets.QPushButton('Reset Points')
        self.reset_artist_points_btn.setToolTip('Reposition the numbered points inside the crop.')
        self.reset_artist_points_btn.setProperty('role', 'utility')
        point_row.addWidget(self.reset_artist_points_btn)
        track_options.addLayout(point_row)
        self.reference_point_cb = QtWidgets.QCheckBox('Use reference point')
        self.reference_point_cb.setToolTip(
            'Show a reference point inside the crop. Drag it onto the detail '
            'to follow; tracking locks onto the area around it and the crop '
            'moves with it.')
        track_options.addWidget(self.reference_point_cb)
        self.show_track_points_cb = QtWidgets.QCheckBox('Show Tracking Points')
        self.show_track_points_cb.setChecked(
            self.settings.get_bool('tracking/show_points', True))
        self.show_track_points_cb.setToolTip(
            'Preview only. Green: accepted optical-flow points. Amber: detected reference points. '
            'Lost or manually corrected frames have no measured points.')
        preview_track.addWidget(self.show_track_points_cb)
        self.tracking_lbl = QtWidgets.QLabel('No track yet')
        self.tracking_lbl.setWordWrap(True)
        self.tracking_lbl.setProperty('dim', True)
        track_footer.insertWidget(0, self.tracking_lbl)
        self.tracking_unavailable_hint = hint(
            'Crop tracking requires OpenCV (cv2) and NumPy in Maya Python. '
            'Install those modules to enable optical-flow tracking.')
        tracker.addWidget(self.tracking_unavailable_hint)
        self.tracking_unavailable_hint.setVisible(not self._tracking_available)
        if not self._tracking_available:
            self.track_btn.setEnabled(False)
            self.clear_track_btn.setEnabled(False)
            self.tracking_mode.setEnabled(False)
            self.reference_point_cb.setEnabled(False)
            self.artist_points_cb.setEnabled(False)
            self.reset_artist_points_btn.setEnabled(False)
            self.show_track_points_cb.setEnabled(False)
            self.tracking_lbl.setText('Tracking unavailable')
        self.tracking_mode.setToolTip(
            self.tracking_mode.toolTip() +
            ' Create a crop, move to its first frame, then track forward.')
        track_page.addStretch(1)

        review_page = page('review')
        view_box = section(review_page, 'Image')
        zoom_row = QtWidgets.QHBoxLayout()
        self.zoom_out_btn = QtWidgets.QPushButton('−')
        self.zoom_out_btn.setAccessibleName('Zoom out')
        self.fit_btn = QtWidgets.QPushButton('Fit to View')
        self.zoom_in_btn = QtWidgets.QPushButton('+')
        self.zoom_in_btn.setAccessibleName('Zoom in')
        self.fit_btn.setToolTip('Fit the image to the viewer (F)')
        zoom_row.addWidget(self.zoom_out_btn)
        zoom_row.addWidget(self.fit_btn)
        zoom_row.addWidget(self.zoom_in_btn)
        view_box.addLayout(zoom_row)
        self.review_flip_h = QtWidgets.QCheckBox('Flip horizontally')
        self.review_flip_v = QtWidgets.QCheckBox('Flip vertically')
        overlays = view_box
        self.composition_combo = QtWidgets.QComboBox()
        for value, label in (('off', 'Off'), ('thirds', 'Rule of thirds'),
                             ('golden', 'Golden ratio'), ('diagonal', 'Diagonals'),
                             ('center', 'Center cross'), ('safe', 'Safe areas')):
            self.composition_combo.addItem(label, value)
        self.composition_combo.setToolTip('Framing guides drawn over the image')
        sidebar_field(overlays, 'Composition', self.composition_combo)
        self.review_thumbs_check = QtWidgets.QCheckBox('Thumbnail timeline')
        self.review_wave_check = QtWidgets.QCheckBox('Audio waveform')
        overlays.addWidget(self.review_flip_h)
        overlays.addWidget(self.review_flip_v)
        sidebar.rule(review_page)
        timeline_options = section(review_page, 'Timeline')
        timeline_options.addWidget(self.review_thumbs_check)
        timeline_options.addWidget(self.review_wave_check)
        review_page.addStretch(1)

        export_page = page('export')
        range_box = sidebar.action_bar('export')
        self.export_range_lbl = QtWidgets.QLabel('No media loaded')
        self.export_range_lbl.setWordWrap(True)
        range_box.addWidget(self.export_range_lbl)
        self.export_btn = QtWidgets.QPushButton('Export Media…')
        self.export_btn.setIcon(self._icon('export'))
        self.export_btn.setProperty('role', 'primary')
        self.export_btn.setMinimumHeight(30)
        range_box.addWidget(self.export_btn)
        self.export_cancel_btn = QtWidgets.QPushButton('Cancel Export')
        self.export_cancel_btn.setEnabled(False)
        self.export_cancel_btn.hide()
        self.export_cancel_btn.clicked.connect(self._cancel_direct_export)
        range_box.addWidget(self.export_cancel_btn)
        output = section(export_page, 'Video format')
        resolution = QtWidgets.QHBoxLayout()
        self.out_w_le = QtWidgets.QLineEdit()
        self.out_h_le = QtWidgets.QLineEdit()
        size_validator = QtGui.QIntValidator(2, 32768, self)
        self.out_w_le.setValidator(size_validator)
        self.out_h_le.setValidator(size_validator)
        self.out_w_le.setPlaceholderText('Width')
        self.out_h_le.setPlaceholderText('Height')
        resolution.addWidget(self.out_w_le)
        resolution.addWidget(QtWidgets.QLabel('×'))
        resolution.addWidget(self.out_h_le)
        sidebar_field(output, 'Size', resolution, label_width=46,
                      buddy=self.out_w_le)
        self.fps_combo = QtWidgets.QComboBox()
        self.fps_combo.addItem('24 fps', '24')
        self.fps_combo.addItem('Source frame rate', 'source')
        sidebar_field(output, 'Rate', self.fps_combo, label_width=46)
        export_page.addStretch(1)

        # ShotGrid lives in its own scrollable panel widget rather than the
        # shared page() scaffold, so the browser/notes manage their own layout.
        sg_scroll = sidebar_scroll()
        self.shotgrid_panel = None
        # Always remove the legacy plaintext fields, even if Flow is never
        # opened. Only the optional browser and its SDK wait until selected.
        self.settings.remove('shotgrid/api_key')
        self.settings.remove('shotgrid/remember')
        self.tool_stack.addWidget(sg_scroll)
        self._tool_pages['shotgrid'] = sg_scroll

        # Importance hierarchy: primary actions (Import, Blank Here, Track
        # Forward, Export) stay prominent; these secondary/utility actions are
        # demoted to the quiet, compact "utility" tier so they stop competing
        # with the main action in each pane.
        for button in (self.media_prev_marker_btn, self.media_next_marker_btn,
                       self.clear_crop_btn, self.delete_selected_btn,
                       self.clear_track_btn, self.zoom_out_btn, self.fit_btn,
                       self.zoom_in_btn):
            button.setProperty('role', 'utility')

        return side

    def _build_transport(self):
        """Balanced transport: playback left, exact frame center, range right."""
        outer = QtWidgets.QGridLayout()
        outer.setContentsMargins(1, 0, 1, 0)
        outer.setHorizontalSpacing(6)
        left_widget = QtWidgets.QWidget()
        left = QtWidgets.QHBoxLayout(left_widget)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(3)
        right_widget = QtWidgets.QWidget()
        right = QtWidgets.QHBoxLayout(right_widget)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(3)

        def separator():
            line = QtWidgets.QFrame()
            line.setFrameShape(QtWidgets.QFrame.VLine)
            line.setFrameShadow(QtWidgets.QFrame.Sunken)
            line.setFixedHeight(18)
            return line

        buttons = (
            ('first_btn', 'SP_MediaSkipBackward', 'Go to In'),
            ('prev_btn', 'SP_MediaSeekBackward', 'Previous frame'),
            ('play_btn', 'SP_MediaPlay', 'Play / pause (Space)'),
            ('next_btn', 'SP_MediaSeekForward', 'Next frame'),
            ('last_btn', 'SP_MediaSkipForward', 'Go to Out'),
        )
        for name, icon_name, hint in buttons:
            btn = QtWidgets.QToolButton()
            btn.setFixedSize(38 if name == 'play_btn' else 34, 34)
            btn.setIconSize(QtCore.QSize(26 if name == 'play_btn' else 23,
                                         26 if name == 'play_btn' else 23))
            btn.setAutoRaise(True)
            btn.setToolTip(hint)
            btn.setIcon(self._transport_icon(icon_name))
            setattr(self, name, btn)
            left.addWidget(btn)

        left.addSpacing(3)
        left.addWidget(separator())
        left.addSpacing(3)
        self.speed_combo = QtWidgets.QComboBox()
        for value in SPEEDS:
            self.speed_combo.addItem('{:g}×'.format(value), value)
        self.speed_combo.setCurrentIndex(SPEEDS.index(1.0))
        self.speed_combo.setFixedWidth(64)
        self.speed_combo.setToolTip('Playback speed')
        left.addWidget(self.speed_combo)

        self.loop_btn = QtWidgets.QToolButton()
        self.loop_btn.setText('Loop')
        self.loop_btn.setCheckable(True)
        self.loop_btn.setChecked(self.act_loop.isChecked())
        self.loop_btn.setFixedSize(48, 32)
        loop_shortcut = self.act_loop.shortcut().toString(QtGui.QKeySequence.NativeText)
        self.loop_btn.setToolTip('Loop inside the marked range ({})'.format(loop_shortcut))

        self.sync_btn = QtWidgets.QToolButton()
        self.sync_btn.setText('Sync')
        self.sync_btn.setCheckable(True)
        self.sync_btn.setFixedHeight(32)
        self.sync_btn.setToolTip('Keep FrameReviewer and Maya on a fixed frame offset')
        popup_mode = getattr(QtWidgets.QToolButton, 'MenuButtonPopup', None)
        if popup_mode is None:
            popup_mode = QtWidgets.QToolButton.ToolButtonPopupMode.MenuButtonPopup
        self.sync_btn.setPopupMode(popup_mode)
        sync_menu = QtWidgets.QMenu(self.sync_btn)
        self.sync_player_to_maya = QAction('Sync player to Maya', self)
        self.sync_player_to_maya.setCheckable(True)
        self.sync_player_to_maya.setChecked(True)
        sync_menu.addAction(self.sync_player_to_maya)
        self.sync_maya_to_player = QAction('Sync Maya to player', self)
        self.sync_maya_to_player.setCheckable(True)
        self.sync_maya_to_player.setChecked(True)
        sync_menu.addAction(self.sync_maya_to_player)
        # The frame offset belongs to the Sync workflow, so it lives inside the
        # Sync button's menu rather than as a standalone widget that does
        # nothing while Sync is off. Maya frame = video frame + offset.
        sync_menu.addSeparator()
        offset_row = QtWidgets.QWidget()
        offset_layout = QtWidgets.QHBoxLayout(offset_row)
        offset_layout.setContentsMargins(10, 4, 10, 6)
        offset_layout.setSpacing(6)
        offset_label = QtWidgets.QLabel('Frame offset')
        self.sync_offset_spin = QtWidgets.QSpinBox()
        self.sync_offset_spin.setRange(-1000000, 1000000)
        self.sync_offset_spin.setValue(0)
        self.sync_offset_spin.setMaximumWidth(90)
        self.sync_offset_spin.setToolTip(
            'Frames to shift the video against Maya (Maya frame = video frame '
            '+ offset)')
        offset_layout.addWidget(offset_label)
        offset_layout.addStretch(1)
        offset_layout.addWidget(self.sync_offset_spin)
        offset_action = QtWidgets.QWidgetAction(sync_menu)
        offset_action.setDefaultWidget(offset_row)
        sync_menu.addAction(offset_action)
        self.sync_btn.setMenu(sync_menu)

        self.mute_btn = VolumeButton()
        self.mute_btn.setFixedSize(34, 34)
        self.mute_btn.setIconSize(QtCore.QSize(23, 23))
        self.mute_btn.setAutoRaise(True)
        self.mute_btn.setIcon(self._icon('volume'))
        self.mute_btn.setToolTip(
            'Click for volume · Double-click to mute or unmute')

        self.volume_menu = QtWidgets.QMenu(self.mute_btn)
        volume_widget = QtWidgets.QWidget()
        volume_layout = QtWidgets.QVBoxLayout(volume_widget)
        volume_layout.setContentsMargins(8, 8, 8, 8)
        self.volume_value_lbl = QtWidgets.QLabel('50')
        self.volume_value_lbl.setAlignment(QtCore.Qt.AlignCenter)
        self.volume_slider = QtWidgets.QSlider(QtCore.Qt.Vertical)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(50)
        self.volume_slider.setFixedHeight(120)
        self.volume_slider.setToolTip('Playback volume')
        volume_layout.addWidget(self.volume_value_lbl)
        volume_layout.addWidget(self.volume_slider, 1, QtCore.Qt.AlignHCenter)
        volume_action = QtWidgets.QWidgetAction(self.volume_menu)
        volume_action.setDefaultWidget(volume_widget)
        self.volume_menu.addAction(volume_action)
        # Playback settings: speed, volume and loop belong together.
        left.addWidget(self.mute_btn)
        left.addWidget(self.loop_btn)
        # Maya synchronization is a separate workflow from local playback.
        left.addSpacing(3)
        left.addWidget(separator())
        left.addSpacing(3)
        left.addWidget(self.sync_btn)
        left.addStretch(1)

        self.frame_lbl = QtWidgets.QLabel('0 / 0')
        self.frame_lbl.setAlignment(QtCore.Qt.AlignCenter)
        self.frame_lbl.setMinimumWidth(88)
        self.frame_lbl.setToolTip('Current frame / final frame')

        def marker_label(name):
            label = QtWidgets.QLabel(name)
            font = label.font()
            font.setBold(True)
            label.setFont(font)
            return label

        self.set_in_btn = QtWidgets.QToolButton()
        self.set_in_btn.setText('[')
        self.set_in_btn.setFixedSize(23, 24)
        self.set_in_btn.setToolTip('Mark In at playhead ([)')
        right.addWidget(self.set_in_btn)
        right.addWidget(marker_label('IN'))

        self.in_spin = QtWidgets.QSpinBox()
        self.in_spin.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
        self.in_spin.setAlignment(QtCore.Qt.AlignRight)
        self.in_spin.setFixedWidth(66)
        self.in_spin.setToolTip('Editable In frame')
        right.addWidget(self.in_spin)
        right.addSpacing(3)
        right.addWidget(separator())
        right.addSpacing(3)

        right.addWidget(marker_label('OUT'))
        self.out_spin = QtWidgets.QSpinBox()
        self.out_spin.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
        self.out_spin.setAlignment(QtCore.Qt.AlignRight)
        self.out_spin.setFixedWidth(66)
        self.out_spin.setToolTip('Editable Out frame')
        right.addWidget(self.out_spin)

        self.set_out_btn = QtWidgets.QToolButton()
        self.set_out_btn.setText(']')
        self.set_out_btn.setFixedSize(23, 24)
        self.set_out_btn.setToolTip('Mark Out at playhead (])')
        right.addWidget(self.set_out_btn)

        self.reset_range_btn = QtWidgets.QToolButton()
        self.reset_range_btn.setText('Reset')
        self.reset_range_btn.setFixedSize(42, 24)
        self.reset_range_btn.setToolTip('Restore full frame range (Shift+R)')
        right.addSpacing(3)
        right.addWidget(separator())
        right.addSpacing(3)
        right.addWidget(self.reset_range_btn)

        outer.addWidget(left_widget, 0, 0)
        outer.addWidget(self.frame_lbl, 0, 1, QtCore.Qt.AlignCenter)
        outer.addWidget(right_widget, 0, 2, QtCore.Qt.AlignRight)
        flank_width = max(left_widget.sizeHint().width(), right_widget.sizeHint().width())
        outer.setColumnMinimumWidth(0, flank_width)
        outer.setColumnMinimumWidth(2, flank_width)
        outer.setColumnStretch(0, 1)
        outer.setColumnStretch(2, 1)
        return outer

    def _transport_icon(self, name):
        return self._icon({
            'SP_MediaSkipBackward': 'first',
            'SP_MediaSeekBackward': 'previous',
            'SP_MediaPlay': 'play',
            'SP_MediaPause': 'pause',
            'SP_MediaSeekForward': 'next',
            'SP_MediaSkipForward': 'last',
        }.get(name, name))

    # -------------------------------------------------------------- wiring
    def _connect(self):
        self.player.frameChanged.connect(self._on_frame_changed)
        self.player.framePresented.connect(self._on_picture_for_lanes)
        self.player.framePresented.connect(self._refresh_artist_tracking_points)
        self.player.cacheChanged.connect(self.timeline.set_cache_ranges)
        self.player.bufferProgressChanged.connect(self.timeline.set_buffer_progress)
        self.player.playingChanged.connect(self._on_playing_changed)
        self.player.errorText.connect(
            lambda m: self.status_lbl.setText('Playback error: ' + html.escape(m)))

        self.surface.cropChanged.connect(self._on_crop_changed)
        self.surface.cropDragFinished.connect(self._finish_crop_drag)
        self.surface.scrubRequested.connect(lambda d: self._scrub(self.player.current_frame + d))
        # A real artist drag/drop is a user open. Programmatic media loads
        # (scene restoration, composition placeholders and automated tests)
        # are NOT evidence that a file belongs in Open Recent.
        self.surface.mediaDropped.connect(self._open_dropped)
        self.surface.importRequested.connect(self._choose_media)
        self.surface.edited.connect(self._on_surface_edited)
        self.timeline.scrubbed.connect(self._scrub_timeline)
        self.timeline.scrubFinished.connect(self._finish_timeline_scrub)
        custom_menu = getattr(QtCore.Qt, 'CustomContextMenu', None)
        if custom_menu is None:
            custom_menu = QtCore.Qt.ContextMenuPolicy.CustomContextMenu
        self.timeline.setContextMenuPolicy(custom_menu)
        self.timeline.customContextMenuRequested.connect(self._show_timeline_menu)

        self.in_spin.valueChanged.connect(self._range_changed)
        self.out_spin.valueChanged.connect(self._range_changed)
        # Record one undo step per committed edit, not per keystroke.
        self.in_spin.editingFinished.connect(self._commit_range_undo)
        self.out_spin.editingFinished.connect(self._commit_range_undo)
        self.first_btn.clicked.connect(lambda: self._scrub(self.player.in_frame))
        self.last_btn.clicked.connect(lambda: self._scrub(self.player.out_frame))
        self.prev_btn.clicked.connect(lambda: self._scrub(self.player.current_frame - 1))
        self.next_btn.clicked.connect(lambda: self._scrub(self.player.current_frame + 1))
        self.play_btn.clicked.connect(self.player.toggle)
        self.loop_btn.toggled.connect(self.act_loop.setChecked)
        self.act_loop.toggled.connect(self.loop_btn.setChecked)
        self.sync_btn.toggled.connect(self._toggle_maya_sync)
        self.sync_offset_spin.valueChanged.connect(self._on_sync_offset_changed)
        self.mute_btn.singleClicked.connect(self._show_volume_popup)
        self.mute_btn.doubleClicked.connect(self._toggle_audio_mute)
        self.volume_slider.valueChanged.connect(
            lambda value: self.player.set_volume(value / 100.0))
        self.volume_slider.valueChanged.connect(
            lambda value: self.volume_value_lbl.setText(str(int(value))))
        self.set_in_btn.clicked.connect(self._mark_in)
        self.set_out_btn.clicked.connect(self._mark_out)
        self.reset_range_btn.clicked.connect(self._reset_marked_range)
        self.speed_combo.currentIndexChanged.connect(
            lambda: self._set_speed(float(self.speed_combo.currentData() or 1.0)))

        if self.track_btn is not None:
            self.track_btn.clicked.connect(self._track_or_cancel)
            self.clear_track_btn.clicked.connect(lambda: self._clear_tracking())
            self.correct_track_btn.clicked.connect(self._correct_current_track_frame)
            self.stabilize_view_cb.toggled.connect(self._set_stabilization_preview)
            self.show_track_points_cb.toggled.connect(self._update_tracking_feature_points)
            self.show_track_points_cb.toggled.connect(
                lambda checked: self.settings.set('tracking/show_points', bool(checked)))
            self.artist_points_cb.toggled.connect(self._update_tracking_input)
            self.artist_points_cb.toggled.connect(
                lambda checked: self.settings.set('tracking/place_points', bool(checked)))
            self.reset_artist_points_btn.clicked.connect(self._reset_artist_tracking_points)
            self.surface.artistTrackPointsChanged.connect(self._store_artist_tracking_points)
            self.reference_point_cb.toggled.connect(self._set_reference_point_enabled)
            self.surface.anchorChanged.connect(self._on_anchor_moved)

        self.media_import_btn.clicked.connect(self._choose_media)
        self.media_prev_marker_btn.clicked.connect(self._previous_frame_marker)
        self.media_next_marker_btn.clicked.connect(self._next_frame_marker)
        self.clear_crop_btn.clicked.connect(lambda: self.surface.set_crop(None))
        self.apply_crop_btn.clicked.connect(self._apply_crop_fields)
        self.crop_overlay_check.toggled.connect(self.act_crop.setChecked)
        self.act_crop.toggled.connect(self.crop_overlay_check.setChecked)

        for mode, button in (
                ('select', self.select_mode_btn),
                ('brush', self.brush_mode_btn),
                ('eraser', self.eraser_mode_btn),
                ('rectangle', self.rect_mode_btn),
                ('ellipse', self.ellipse_mode_btn),
                ('arrow', self.arrow_mode_btn),
                ('text', self.text_mode_btn)):
            button.toggled.connect(
                lambda checked, name=mode: checked and self._set_draw_mode(name))
        for swatch in self.draw_swatches:
            swatch.clicked.connect(
                lambda _checked=False, button=swatch:
                    self._set_drawing_color(button.property('brushColor')))
        for control in (self.draw_width, self.draw_opacity, self.draw_smoothing,
                        self.pressure_size_check, self.pressure_opacity_check):
            if hasattr(control, 'valueChanged'):
                control.valueChanged.connect(self._update_brush_style)
            else:
                control.toggled.connect(self._update_brush_style)
        self._update_brush_style()
        self.draw_width.valueChanged.connect(self._on_draw_size_changed)
        self.clear_drawing_btn.clicked.connect(self.surface.clear_current_drawing)
        self.undo_drawing_btn.clicked.connect(self.surface.undo_drawing_stroke)
        self.delete_selected_btn.clicked.connect(self.surface.delete_selected_strokes)
        self.blank_drawing_btn.clicked.connect(self.surface.create_blank_drawing)
        self.delete_all_notes_btn.clicked.connect(self._delete_all_notes)
        self.prev_drawing_btn.clicked.connect(lambda: self._step_drawing(-1))
        self.next_drawing_btn.clicked.connect(lambda: self._step_drawing(1))
        for control in (self.onion_enable, self.onion_falloff, self.onion_tint):
            control.toggled.connect(self._update_onion_skin)
        for control in (self.onion_before, self.onion_after, self.onion_opacity):
            control.valueChanged.connect(self._update_onion_skin)
        self.import_notes_btn.clicked.connect(self._import_notes)
        self.export_notes_btn.clicked.connect(self._export_notes)
        self.surface.drawingChanged.connect(self._on_drawing_changed)
        self.surface.activeAnnotationChanged.connect(self._on_active_annotation_changed)
        self.surface.annotationFramesChanged.connect(
            self.timeline.set_annotation_frames)
        self.surface.tabletPressureChanged.connect(self._on_tablet_pressure)
        self.composition_combo.currentIndexChanged.connect(
            lambda *_: self.surface.set_composition_mode(
                self.composition_combo.currentData()))
        self.composition_combo.currentIndexChanged.connect(
            lambda *_: self.settings.set(
                'view/composition', self.composition_combo.currentData()))
        self.review_thumbs_check.toggled.connect(self.act_thumbs.setChecked)
        self.act_thumbs.toggled.connect(self.review_thumbs_check.setChecked)
        self.review_wave_check.toggled.connect(self.act_wave.setChecked)
        self.act_wave.toggled.connect(self.review_wave_check.setChecked)
        self.review_flip_h.toggled.connect(self.act_flip_h.setChecked)
        self.act_flip_h.toggled.connect(self.review_flip_h.setChecked)
        self.review_flip_v.toggled.connect(self.act_flip_v.setChecked)
        self.act_flip_v.toggled.connect(self.review_flip_v.setChecked)
        self.tracking_mode.currentIndexChanged.connect(
            self._tracking_mode_changed)
        self.fit_btn.clicked.connect(self.surface.fit_view)
        self.zoom_out_btn.clicked.connect(lambda: self.surface.zoom_by(0.8))
        self.zoom_in_btn.clicked.connect(lambda: self.surface.zoom_by(1.25))
        self.export_btn.clicked.connect(self._export)

        self.waveform_job.ready.connect(self.timeline.set_waveform)
        self.waveform_job.ready.connect(lambda *_: self._task_end('waveform'))
        self.thumb_job.started.connect(
            lambda total: self.timeline.begin_thumbnails(total, THUMB_LANE_H))
        self.thumb_job.started.connect(self._on_thumbs_started)
        self.thumb_job.produced.connect(self.timeline.add_thumbnail)
        self.thumb_job.produced.connect(lambda *_: self._on_thumb_produced())
        self.thumb_job.finished.connect(self.timeline.end_thumbnails)
        self.thumb_job.finished.connect(lambda: self._task_end('thumbs'))

        self._shortcuts = []
        for keys, callback in (
            ('Up', lambda: self._focus_clip(+1)),
            ('Down', lambda: self._focus_clip(-1)),
            ('Home', lambda: self._scrub(self.player.in_frame)),
            ('End', lambda: self._scrub(self.player.out_frame)),
        ):
            shortcut = QShortcut(QtGui.QKeySequence(keys), self)
            shortcut.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    # --------------------------------------------------------- media load
    def _choose_open(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, 'Open media or review', self._notes_directory(),
            'Media / FrameReviewer Notes '
            '(*.frsession *.json *.mp4 *.mov *.mkv *.webm *.avi *.m4v '
            '*.jpg *.jpeg *.png *.tga *.exr);;All files (*)')
        if path:
            self._load_path(path, remember_recent=True)

    def _show_playblast_options(self):
        """Native-style option box for Playblast Current Shot.

        A small Qt dialog mirroring the handful of Maya playblast settings
        FrameReviewer uses, persisted and fed to :meth:`_playblast_current_shot`.
        """
        if cmds is None:
            QtWidgets.QMessageBox.warning(self, 'Playblast unavailable', 'Maya is required.')
            return
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle('Playblast Options')
        form = QtWidgets.QFormLayout(dialog)

        source_combo = QtWidgets.QComboBox()
        source_combo.addItem('Current Camera Sequencer shot', 'shot')
        source_combo.addItem('Playback range', 'range')
        source_index = source_combo.findData(
            self.settings.get_str('playblast/source', 'shot'))
        source_combo.setCurrentIndex(max(0, source_index))

        scale = QtWidgets.QSpinBox()
        scale.setRange(10, 100)
        scale.setSuffix(' %')
        scale.setValue(self.settings.get_int('playblast/scale', 100))
        quality = QtWidgets.QSpinBox()
        quality.setRange(1, 100)
        quality.setValue(self.settings.get_int('playblast/quality', 90))
        ornaments = QtWidgets.QCheckBox('Show ornaments')
        ornaments.setChecked(self.settings.get_bool('playblast/ornaments', False))
        offscreen = QtWidgets.QCheckBox('Render off-screen')
        offscreen.setChecked(self.settings.get_bool('playblast/offscreen', True))

        form.addRow('Source', source_combo)
        form.addRow('Scale', scale)
        form.addRow('Quality', quality)
        form.addRow('', ornaments)
        form.addRow('', offscreen)

        buttons = QtWidgets.QDialogButtonBox()
        run_btn = buttons.addButton('Playblast', QtWidgets.QDialogButtonBox.AcceptRole)
        buttons.addButton('Save', QtWidgets.QDialogButtonBox.ApplyRole)
        buttons.addButton('Close', QtWidgets.QDialogButtonBox.RejectRole)
        form.addRow(buttons)

        def persist():
            self.settings.set('playblast/source', source_combo.currentData())
            self.settings.set('playblast/scale', int(scale.value()))
            self.settings.set('playblast/quality', int(quality.value()))
            self.settings.set('playblast/ornaments', bool(ornaments.isChecked()))
            self.settings.set('playblast/offscreen', bool(offscreen.isChecked()))

        def on_click(button):
            role = buttons.buttonRole(button)
            if role == QtWidgets.QDialogButtonBox.ApplyRole:
                persist()
            elif role == QtWidgets.QDialogButtonBox.AcceptRole:
                persist()
                dialog.accept()
            else:
                dialog.reject()

        buttons.clicked.connect(on_click)
        accepted = dialog.exec() if hasattr(dialog, 'exec') else dialog.exec_()
        if accepted:
            self._playblast_current_shot()

    def _playblast_current_shot(self):
        """Capture Maya's active camera/time-slider range as a JPEG sequence."""
        if cmds is None:
            QtWidgets.QMessageBox.warning(self, 'Playblast unavailable', 'Maya is required.')
            return
        if self._closed or (self._export_job is not None and self._export_job.isRunning()):
            return
        settings = self.settings
        use_shot = settings.get_str('playblast/source', 'shot') != 'range'
        percent = int(utils.clamp(settings.get_int('playblast/scale', 100), 10, 100))
        quality = int(utils.clamp(settings.get_int('playblast/quality', 90), 1, 100))
        show_ornaments = settings.get_bool('playblast/ornaments', False)
        off_screen = settings.get_bool('playblast/offscreen', True)
        folder = None
        handed_off = False
        try:
            folder = tempfile.mkdtemp(prefix='framereviewer_playblast_')
            prefix = os.path.join(folder, 'shot')
            # Prefer the current Camera Sequencer shot. Outside a sequencer
            # shot Maya's playblast defaults to the playback slider range.
            range_args = {}
            if use_shot:
                current = float(cmds.currentTime(query=True))
                shots = []
                for shot in cmds.ls(type='shot') or []:
                    start = float(cmds.shot(shot, query=True, startTime=True))
                    end = float(cmds.shot(shot, query=True, endTime=True))
                    if start <= current <= end:
                        shots.append((end - start, start, end))
                if shots:
                    _, start, end = min(shots)
                    range_args = {'startTime': start, 'endTime': end}
            # Maya's image playblast is portable across Linux, macOS and Windows;
            # FrameReviewer already supports numbered image sequences.
            result = cmds.playblast(
                format='image', compression='jpg', filename=prefix,
                forceOverwrite=True, viewer=False, showOrnaments=show_ornaments,
                offScreen=off_screen, percent=percent, quality=quality,
                clearCache=True, sequenceTime=False, **range_args)
            files = sorted(glob.glob(prefix + '*.jpg') + glob.glob(prefix + '*.jpeg'))
            if not files and result:
                files = sorted(glob.glob(os.path.splitext(str(result))[0] + '*.jpg'))
            if not files:
                raise RuntimeError('Maya did not create playblast frames.')
            # As soon as this can be a review/reference source, preserve it
            # even if a later load or UI step fails.
            handed_off = True
            self._playblast_path = files[0]
            self._load_path(files[0])
            self._update_reference_actions()
        except Exception as exc:
            if folder and not handed_off:
                shutil.rmtree(folder, ignore_errors=True)
            QtWidgets.QMessageBox.critical(self, 'Playblast failed', str(exc))

    def _build_sequencer_playlist(self):
        """Cache Maya Sequencer shots and show them on one ordered timeline."""
        if cmds is None:
            QtWidgets.QMessageBox.information(
                self, 'Camera Sequencer', 'Open FrameReviewer inside Maya.')
            return
        from ..integrations import maya_sequencer
        shots = maya_sequencer.inventory(cmds)
        if not shots:
            self.status_lbl.setText('No Camera Sequencer shots found in the scene.')
            return
        refresh = QtWidgets.QMessageBox.question(
            self, 'Build Camera Sequencer Playlist',
            'Add {} Sequencer shots as stable review sources?\n\n'
            'Saved, unchanged scenes can reuse verified cached playblasts. '
            'Unsaved scene edits or untitled scenes require fresh renders; '
            'save the scene first for repeatable caching. Existing reviewed '
            'versions are retained.'.format(len(shots)),
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.Cancel,
            QtWidgets.QMessageBox.Yes)
        if refresh != QtWidgets.QMessageBox.Yes:
            return
        progress = QtWidgets.QProgressDialog('Preparing Sequencer playblasts…',
                                             'Cancel remaining shots', 0,
                                             len(shots), self)
        progress.setWindowModality(QtCore.Qt.WindowModal)
        progress.setMinimumDuration(0)
        self._capture_current_review()
        controller = self.session_controller
        sources = maya_sequencer.add_to_session(controller, shots)
        failures = []
        completed = 0
        for index, (shot, source) in enumerate(zip(shots, sources)):
            if self._closed or progress.wasCanceled():
                break
            progress.setLabelText('Playblast {} ({}/{})'.format(
                shot.node, index + 1, len(shots)))
            QtWidgets.QApplication.processEvents()
            try:
                path = maya_sequencer.render(
                    shot, cmds, percent=self.settings.get_int('playblast/scale', 100),
                    quality=self.settings.get_int('playblast/quality', 90),
                    show_ornaments=self.settings.get_bool('playblast/ornaments', False),
                    off_screen=self.settings.get_bool('playblast/offscreen', True))
                maya_sequencer.attach_playblast(source, path)
                controller.dirty = True
                completed += 1
            except (OSError, IOError, RuntimeError, TypeError, ValueError) as exc:
                failures.append('{}: {}'.format(shot.node, exc))
            progress.setValue(index + 1)
        progress.close()
        controller.reorder([shot.source_id for shot in shots])
        if completed:
            self.info = None
            first_ready = next(
                (source for source in sources if source.active_path() and
                 os.path.isfile(source.active_path())), None)
            if first_ready is not None:
                controller.set_current(first_ready.id)
        self.playlist_panel.set_session(controller)
        self._show_playlist()
        if completed:
            sequence_index = self.playlist_panel.mode_combo.findData('sequence')
            self.playlist_panel.mode_combo.setCurrentIndex(sequence_index)
            if not failures:
                self.playlist_panel._emit_composition()
            else:
                self.status_lbl.setText('Some shots are offline; relink missing '
                                        'shots before building the full sequence.')
        self.status_lbl.setText('Sequencer: {} of {} shots with playblasts{}.'.format(
            completed, len(shots), ' · {} need attention'.format(len(failures))
            if failures else ''))
        if failures:
            dialog = QtWidgets.QMessageBox(self)
            dialog.setWindowTitle('Sequencer playblast results')
            dialog.setText('{} shot(s) could not be rendered.'.format(len(failures)))
            dialog.setDetailedText('\n'.join(failures))
            dialog.exec_()
        self._schedule_scene_state_save()

    def _set_reference(self):
        """Mark the currently loaded media as the A/B reference clip."""
        if self.info is None:
            self.status_lbl.setText('Load media first to set it as the reference.')
            return
        self._reference_path = self.info.path
        self.status_lbl.setText(
            'Reference set: ' + os.path.basename(self._reference_path))
        self._update_reference_actions()

    def _toggle_reference_playblast(self):
        """Swap the viewer between the reference clip and the latest playblast."""
        reference, playblast = self._reference_path, self._playblast_path
        if not (reference and playblast):
            self.status_lbl.setText(
                'Set a reference and create a playblast to A/B between them.')
            return
        current = self.info.path if self.info is not None else None
        on_reference = (current and
                        os.path.normpath(current) == os.path.normpath(reference))
        target = playblast if on_reference else reference
        if not os.path.exists(target):
            self.status_lbl.setText('Toggle target no longer exists:\n' + target)
            return
        frame = self.player.current_frame
        self._load_path(target)
        # Hold the playhead across a successful reference swap only. Qt may
        # deliver this after another source switch, scrub or Play action:
        # never move that newer source back to the original A/B playhead.
        loaded = self.info
        if (loaded is not None and os.path.normcase(os.path.normpath(loaded.path)) ==
                os.path.normcase(os.path.normpath(target))):
            generation = self._navigation_generation
            current = self.session_controller.current
            source_id = current.id if current is not None else None

            def _retain_reference_frame():
                if (self._closed or self._shutting_down or
                        self._navigation_generation != generation or
                        self.info is not loaded or self.player.playing):
                    return
                now = self.session_controller.current
                if (now.id if now is not None else None) != source_id:
                    return
                if self.player.frame_count > 0:
                    self.player.seek(max(0, min(frame, self.player.frame_count - 1)))

            QtCore.QTimer.singleShot(0, _retain_reference_frame)
        self._update_reference_actions()

    def _update_reference_actions(self):
        both = bool(self._reference_path and self._playblast_path)
        self.act_toggle_reference.setEnabled(both)
        on_reference = (self.info is not None and self._reference_path and
                        os.path.normpath(self.info.path) ==
                        os.path.normpath(self._reference_path))
        self.act_toggle_reference.setText(
            'Toggle Reference / Playblast'
            + ('  (showing Reference)' if both and on_reference else
               '  (showing Playblast)' if both else ''))

    def _choose_media(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, 'Import media', os.path.expanduser('~'),
            'Media (*.mp4 *.mov *.mkv *.webm *.avi *.m4v '
            '*.jpg *.jpeg *.png *.tga *.exr);;All files (*)')
        if path:
            self._load_path(path, remember_recent=True)

    def _remember_recent(self, path):
        self.settings.add_recent(path)
        self._populate_recent_menu()  # reflect the new entry immediately

    def _populate_recent_menu(self):
        if self._closed:
            return
        try:
            # Recents may be corrected in another Maya process (for example
            # after removing an accidentally persisted QA fixture). Re-read
            # QSettings rather than holding stale menu actions indefinitely.
            self.settings.sync()
            self.recent_menu.clear()
            paths = self.settings.prune_expired_test_recents()
            if not paths:
                empty = self.recent_menu.addAction('No Recent Media')
                empty.setEnabled(False)
                return
            for path in paths:
                label = os.path.basename(path) or path
                present = os.path.exists(path)
                recent_action = self.recent_menu.addAction(
                    label if present else '{}  (unavailable)'.format(label))
                recent_action.setToolTip(
                    path if present else
                    '{}\nCurrently unavailable. Retained for removable or '
                    'network media; reconnect and reopen this menu.'.format(path))
                recent_action.setEnabled(present)
                if present:
                    recent_action.triggered.connect(
                        lambda _checked=False, media_path=path:
                            self._open_recent(media_path))
            self.recent_menu.addSeparator()
            self.recent_menu.addAction('Clear Recent Media', self._clear_recent_media)
        except RuntimeError:
            # The menu's C++ object was torn down (workspace-control close or
            # hot reload) while its aboutToShow slot was still connected.
            return

    def _open_recent(self, path):
        if os.path.exists(path):
            self._load_path(path, remember_recent=True)
            return
        # The path may have vanished AFTER opening the menu. Preserve true
        # user opens for offline disks; only historical expired QA artifacts
        # are safe to remove automatically.
        if self.settings._expired_test_recent(path):
            self.settings.remove_recent(path)
        self._populate_recent_menu()
        self.status_lbl.setText(
            'Recent media is currently unavailable; original history kept '
            'for reconnection: {}'.format(path))

    def _clear_recent_media(self):
        self.settings.clear_recent()
        self._populate_recent_menu()

    def _load_path(self, path, remember_recent=False):
        """Resolve a media path; only explicit artist opens enter Open Recent.

        Auto-restores and test-driven internal load calls use the default
        False. The file chooser, Open Recent and viewport drop explicitly opt
        in; recents must never become a log of every temporary decoder path.
        """
        if self._closed or (self._export_job is not None and self._export_job.isRunning()):
            return
        if self._launch_media is not None:
            self._launch_media = None
            scene_state.invalidate_pending_restore(self)
        self._media_open_generation += 1
        try:
            resolved = self.source_resolver.resolve(path)
            if resolved.kind == 'session':
                self._open_session(resolved.local_path,
                                   remember_recent=remember_recent)
                return
            if resolved.kind == 'notes':
                self._open_notes_path(resolved.local_path,
                                      remember_recent=remember_recent)
                return
            if resolved.kind == 'folder':
                if not resolved.candidates:
                    raise ValueError('No supported media in this folder.')
                self._queue_playlist_paths(resolved.candidates)
                path = resolved.candidates[0]
                resolved = self.source_resolver.resolve(path)
            if resolved.kind in ('audio', 'color'):
                raise ValueError('Open this asset from its audio or color controls.')
            if not resolved.exists:
                raise IOError('Missing media: ' + resolved.authored_path)
            if remember_recent:
                self.status_lbl.setText('Opening media…')
                self._open_probe.submit(self._media_open_generation,
                                        resolved.local_path, resolved.sequence_pattern)
                self._open_probe_timer.start()
                return
            info = self._probe_source_media(
                resolved.local_path, sequence_pattern=resolved.sequence_pattern,
                ask_exr_selection=True)
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, 'Import failed', str(exc))
            return
        self._load(info)

    def _queue_launch_media(self, path, ready):
        self._media_open_generation += 1
        token = self._media_open_generation
        self._launch_media = (token, self._scene_restore_generation, ready)
        self.status_lbl.setText('Restoring media…')
        self._open_probe.submit(token, path, self.source_resolver)
        self._open_probe_timer.start()

    def _finish_media_probe(self):
        result, running = self._open_probe.poll()
        if not running:
            self._open_probe_timer.stop()
        if result is None:
            return
        token, info, error = result
        launch = self._launch_media
        if launch is not None and launch[0] == token:
            self._launch_media = None
            if (self._closed or token != self._media_open_generation or
                    launch[1] != self._scene_restore_generation):
                return
            if error is not None:
                self._restoring_scene_state = False
                self.status_lbl.setText(html.escape(error))
                return
            self._scene_restore_loading = True
            try:
                self._load(info)
                launch[2]()
            except (OSError, ValueError, RuntimeError) as exc:
                self._restoring_scene_state = False
                self.status_lbl.setText('Could not restore saved review: ' + html.escape(str(exc)))
            finally:
                self._scene_restore_loading = False
            return
        if self._closed or token != self._media_open_generation:
            return
        if self._export_job is not None and self._export_job.isRunning():
            return
        if error is not None:
            self.status_lbl.setText('Could not open media.')
            QtWidgets.QMessageBox.critical(self, 'Import failed', error)
            return
        self._load(info)
        if self.info is not None and self.info.path == info.path:
            self._remember_recent(info.path)

    # -- drag and drop -------------------------------------------------
    # The whole window takes drops (viewer, panels, timeline), not only the
    # image area. Child widgets that take text drops keep their own.
    def dragEnterEvent(self, event):
        event.acceptProposedAction() if dropped_paths(event) else event.ignore()

    def dragMoveEvent(self, event):
        event.acceptProposedAction() if dropped_paths(event) else event.ignore()

    def dropEvent(self, event):
        paths = dropped_paths(event)
        if not paths:
            event.ignore()
            return
        event.acceptProposedAction()
        # Let the drag finish in the source app before a slow probe/load.
        QtCore.QTimer.singleShot(0, lambda: self._open_dropped(paths))

    def _open_dropped(self, paths):
        """One item opens directly; several go to the playlist.

        Frames of one image sequence count as one item; folders contribute
        their movies and sequences.
        """
        if self._closed:
            return
        media = []
        for path in paths:
            if os.path.isdir(path):
                media.extend(folder_media(path))
            elif utils.is_media(path):
                media.append(path)
        media = collapse_sequences(media)
        others = [path for path in paths
                  if not os.path.isdir(path) and not utils.is_media(path)]
        if others and not media:
            self._load_path(others[0], remember_recent=True)
            return
        if not media:
            self.status_lbl.setText('No supported media in the dropped items.')
            return
        if len(media) > 1:
            self._queue_playlist_paths(media)
        self._load_path(media[0], remember_recent=True)

    def _probe_source_media(self, path, sequence_pattern=None, **_ignored):
        return ffmpegtools.probe(self.ffprobe, QtGui.QImageReader, path,
                                 sequence_pattern=sequence_pattern)

    def _recovery_path(self):
        """Use a discoverable recovery file without overwriting an explicit save."""
        controller = self.session_controller
        if controller.path:
            return controller.path + '.autosave.frsession'
        folder = os.path.join(os.path.expanduser('~'), '.framereviewer', 'recovery')
        return os.path.join(folder, controller.session.id + '.frsession')

    def _link_shotgrid_version(self, version, site, project, shot, path):
        """Attach real Flow Version identity to an existing logical Source."""
        source = self.session_controller.current
        if source is None or self.info is None or not version.get('id'):
            return
        # Stale async remote result must not attach to whichever local Source
        # happened to become active after a separate user-initiated load.
        if os.path.normcase(os.path.abspath(self.info.path)) != os.path.normcase(
                os.path.abspath(path)):
            return
        from ..integrations.shotgrid.client import normalize_site
        reference = {
            'site': normalize_site(site),
            'version_id': int(version['id']),
            'version_code': version.get('code') or '',
            'version_status': version.get('sg_status_list'),
            'project_id': int(project['id']) if project and project.get('id') else None,
            'shot_id': int(shot['id']) if shot and shot.get('id') else None,
        }
        self.session_controller.update_source_metadata({'shotgrid': reference},
                                                       source_id=source.id)
        self._schedule_scene_state_save()

    def _capture_current_review(self):
        """Save live widget state in the current Source using source-frame keys."""
        if (self.info is None or self._restoring_review or
                self._restoring_scene_state or self._composition is not None):
            return
        controller = self.session_controller
        source = controller.current
        if source is None:
            return
        if self._pending_crop_track is not None and self.surface._drag is None:
            self._finish_crop_drag()
        mapping = self.info.frame_mapping()
        def to_source(display_index):
            return mapping.display_to_source(display_index)
        drawing_data = self.surface.drawing_data()
        drawings = {str(to_source(int(frame))): strokes
                    for frame, strokes in drawing_data.items()}
        review_data = {
            'frame': int(self.player.current_frame),
            'source_frame': to_source(self.player.current_frame),
            'in_frame': int(self.player.in_frame),
            'out_frame': int(self.player.out_frame),
            'source_in': to_source(self.player.in_frame),
            'source_out': to_source(self.player.out_frame),
            'markers': sorted(int(frame) for frame in self._markers),
            'source_markers': sorted(to_source(frame) for frame in self._markers),
            'drawings': drawings,
            'crop': list(self.surface.crop()) if self.surface.crop() else None,
            'flip_h': bool(self.act_flip_h.isChecked()),
            'flip_v': bool(self.act_flip_v.isChecked()),
        }
        controller.update_review(review_data, source_id=source.id)

    def _restore_current_review(self, source):
        """Restore per-source annotations/crop/marks after decoder replacement."""
        review = source.review
        if not review or self.info is None:
            return
        self._restoring_review = True
        try:
            mapping = self.info.frame_mapping()
            def to_display(source_key, display_key, default):
                if source_key in review:
                    return mapping.source_to_display(review[source_key])
                return int(review.get(display_key, default))
            lo = to_display('source_in', 'in_frame', 0)
            hi = to_display('source_out', 'out_frame', self.player.frame_count - 1)
            self._set_marked_range(lo, max(lo, hi))
            markers = (mapping.source_to_display(frame)
                       for frame in review.get('source_markers',
                                               review.get('markers', [])))
            self._markers = set(markers)
            self.timeline.set_markers(self._markers)
            self.act_flip_h.setChecked(bool(review.get('flip_h', False)))
            self.act_flip_v.setChecked(bool(review.get('flip_v', False)))
            drawings = review.get('drawings')
            if isinstance(drawings, dict):
                display_drawings = {
                    mapping.source_to_display(int(frame)): strokes
                    for frame, strokes in drawings.items()}
                self.surface.set_drawing_data(display_drawings, replace=True)
            frame = to_display('source_frame', 'frame', 0)
            self.player.seek(max(0, min(self.player.frame_count - 1, frame)))
            crop = review.get('crop')
            if crop:
                expected_id = source.id
                expected_info = self.info
                expected_generation = self._navigation_generation
                expected_crop_edit = self._crop_edit_generation
                def restore_crop():
                    if (not self._closed and not self._shutting_down and
                            self._navigation_generation == expected_generation and
                            self._crop_edit_generation == expected_crop_edit and
                            self.info is expected_info and
                            self.session_controller.current is not None and
                            self.session_controller.current.id == expected_id):
                        if self.tracking_enabled:
                            # A deferred scene restore must not overwrite the
                            # saved track's correct crop at the new playhead.
                            self._apply_tracked_crop()
                        else:
                            self.surface.set_crop(crop, notify=False)
                restore_crop()
                QtCore.QTimer.singleShot(0, restore_crop)
                QtCore.QTimer.singleShot(250, restore_crop)
            saved_track = review.get('tracking_v1')
            if saved_track:
                self._restore_tracking_record(source.id, saved_track)
            saved_stabilization = review.get('stabilization_preview')
            if (isinstance(saved_stabilization, dict) and
                    saved_stabilization.get('enabled')):
                self._set_stabilization_preview(True, persist=False)
            self._reset_undo()
        finally:
            self._restoring_review = False

    def _choose_session(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, 'Open review session', self._notes_directory(),
            'FrameReviewer Sessions (*.frsession);;All Files (*)')
        if path:
            self._open_session(path, remember_recent=True)

    def _choose_recovery(self):
        folder = os.path.dirname(self._recovery_path())
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, 'Recover autosaved review', folder,
            'FrameReviewer Recovery (*.frsession);;All Files (*)')
        if path:
            self._open_session(path, remember_recent=True)

    def _open_session(self, path, remember_recent=False):
        try:
            controller = self.session_controller
            session = controller.open(path)
        except (OSError, IOError, ValueError, TypeError) as exc:
            QtWidgets.QMessageBox.warning(self, 'Open session failed', str(exc))
            return
        # The previous window media belongs to the previous session. Leave its
        # decoder teardown to _load without capturing it into the new session.
        self.info = None
        self.playlist_panel.set_session(controller)
        if remember_recent:
            self._remember_recent(path)
        self._set_media_window_title(path)
        mode = session.view.get('comparison_mode', 'sequence')
        selected = set(session.view.get('selected_source_ids') or [])
        self.playlist_panel.set_suspended(True)
        try:
            idx = self.playlist_panel.mode_combo.findData(mode)
            if idx >= 0:
                self.playlist_panel.mode_combo.setCurrentIndex(idx)
            self.playlist_panel.set_comparison_parameters(
                session.view.get('comparison_parameters') or {})
            for item in self.playlist_panel._items():
                item.setSelected(item.data(QtCore.Qt.UserRole) in selected)
        finally:
            self.playlist_panel.set_suspended(False)
        current = controller.current
        if current is not None:
            resolved = controller.resolved_path(current)
            if resolved and os.path.isfile(resolved):
                self._load_path(resolved)
            else:
                self.player.stop_all(wait=True)
                self.surface.clear()
                self.surface.set_placeholder_visible(True)
                self._set_media_window_title(path)
                self.status_lbl.setText('Session loaded; current media is missing. Relink in Playlist.')
        if session.view.get('composition_active', False):
            # The visible Playlist is Source-owned (one row per logical
            # Source), but an editorial record is OCCURRENCE-owned. A saved
            # CMX/OTIO can repeat one Source/path in multiple distinct cuts;
            # asking the playlist to emit its unique rows after Session open
            # silently collapses two record occurrences into a single source
            # player, defeating preview/export parity and signed trim IDs.
            saved = session.view.get('interchange_composition')
            restored_record = False
            if isinstance(saved, dict):
                try:
                    edit = composition_mod.Composition.from_dict(saved)
                    if (edit.mode == composition_mod.SEQUENCE and
                            edit.record_timeline and len(edit.members) >= 2):
                        occurrence_paths = []
                        for occurrence in edit.members:
                            logical = session.source(occurrence.source_id)
                            path_for_edit = (controller.resolved_path(logical)
                                             if logical is not None else None)
                            if not path_for_edit or not os.path.isfile(path_for_edit):
                                raise ValueError('Record occurrence {} cannot '
                                                 'resolve original Source {}.'
                                                 .format(len(occurrence_paths) + 1,
                                                         occurrence.source_id))
                            occurrence_paths.append(path_for_edit)
                        self._compose_sequence(occurrence_paths)
                        restored_record = True
                except (ValueError, TypeError, KeyError, OSError) as exc:
                    # Never substitute an accidental 1-Source preview for an
                    # unreconstructable imported edit. The Session remains
                    # open for a deliberate artist relink/recovery action.
                    self._composition = None
                    self.status_lbl.setText('Saved record preview unavailable: '
                                            + str(exc))
                    restored_record = True
            if not restored_record and len(self.playlist_panel.effective_paths()) > 1:
                self.playlist_panel._emit_composition()

    def _save_session(self):
        if not self.session_controller.path:
            return self._save_session_as()
        self._capture_current_review()
        self._remember_session_view()
        try:
            path = self.session_controller.save()
            self.status_lbl.setText('Session saved: {}'.format(path))
            return path
        except (OSError, IOError, TypeError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, 'Save session failed', str(exc))
            return None

    def _save_session_as(self):
        default = (self.session_controller.path or
                   os.path.join(self._notes_directory(), 'Review.frsession'))
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, 'Save review session', default,
            'FrameReviewer Sessions (*.frsession)')
        if not path:
            return None
        self._capture_current_review()
        self._remember_session_view()
        try:
            saved = self.session_controller.save(path)
            self.status_lbl.setText('Session saved: {}'.format(saved))
            return saved
        except (OSError, IOError, TypeError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, 'Save session failed', str(exc))
            return None

    def _remember_session_view(self):
        if self.playlist_panel is not None:
            selected = [self.session_controller.source_for_path(path)
                        for path in self.playlist_panel.selected_paths()]
            self.session_controller.set_view(
                comparison_mode=self.playlist_panel.composition_mode(),
                selected_source_ids=[source.id for source in selected if source],
                composition_active=self._composition is not None,
                comparison_parameters=self.playlist_panel.comparison_parameters())

    def _activate_source(self, source_id):
        source = self.session_controller.session.source(source_id)
        if source is None:
            return
        path = self.session_controller.resolved_path(source)
        if not path or not os.path.isfile(path):
            self._relink_source(source_id)
            return
        self._capture_current_review()
        # Do not let _load capture the old decoder into the newly selected ID.
        self.info = None
        self.session_controller.set_current(source_id)
        self._load_path(path)

    def _switch_source_role(self, source_id, role):
        """Switch versions through Session; keep notes, IDs, range, and crop."""
        current_id = (self.session_controller.current.id
                      if self.session_controller.current else None)
        if self.info is not None and current_id == source_id:
            self._capture_current_review()
        try:
            self.session_controller.choose_representation(source_id, role)
            source = self.session_controller.session.source(source_id)
            path = self.session_controller.resolved_path(source)
            if not path or not os.path.isfile(path):
                raise IOError('The selected representation is unavailable. Use Relink.')
        except (ValueError, KeyError, IOError, OSError) as exc:
            self.status_lbl.setText(str(exc))
            self.playlist_panel._sync_role_combo()
            return
        self.playlist_panel.set_session(self.session_controller)
        if current_id == source_id:
            # A version switch keeps this source ID; _load will restore the
            # source-frame mapped review state after probing the new decoder.
            self._load_path(path)
        elif self._composition is not None:
            self.playlist_panel._emit_composition()
        self._schedule_scene_state_save()

    def _relink_source(self, source_id):
        """Change a representation path without replacing note/source IDs."""
        source = self.session_controller.session.source(source_id)
        if source is None:
            return
        old_path = self.session_controller.resolved_path(source) or source.active_path()
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, 'Relink {}'.format(source.name), os.path.dirname(old_path or ''),
            'Media (*.mp4 *.mov *.mkv *.webm *.avi *.m4v '
            '*.jpg *.jpeg *.png *.tga *.exr);;All Files (*)')
        if not path:
            return
        try:
            resolution = self.source_resolver.resolve(path)
            if not resolution.exists or resolution.kind not in ('media', 'sequence'):
                raise ValueError('Select an existing media file or image sequence.')
            info = self._probe_source_media(
                resolution.local_path,
                sequence_pattern=resolution.sequence_pattern,
                ask_exr_selection=True)
        except (OSError, IOError, ValueError, RuntimeError) as exc:
            QtWidgets.QMessageBox.warning(self, 'Relink failed', str(exc))
            return
        old_current = self.session_controller.current
        if old_current is not None and self.info is not None:
            self._capture_current_review()
        self.session_controller.reconcile_info(
            info, source_id=source_id, role=source.active_role,
            select=(source_id == self.session_controller.session.current_source_id))
        self.playlist_panel.set_session(self.session_controller)
        if source_id == self.session_controller.session.current_source_id:
            self._load(info)
        # EDLs often import as offline reels. Once the last missing media is
        # relinked, resume the preserved *record* timeline, not a free-running
        # first clip. Do not attempt partial compositions (they fail probing).
        if (self.session_controller.session.view.get('composition_active') and
                self.session_controller.session.view.get('interchange_composition') and
                all(os.path.isfile(path) for path in
                    self.playlist_panel.effective_paths())):
            self.playlist_panel._emit_composition()
        self._schedule_scene_state_save()

    def _install_session_snapshot(self, payload):
        try:
            self.session_controller.restore_snapshot(payload)
        except (ValueError, TypeError):
            return False
        self.playlist_panel.set_session(self.session_controller)
        return True

    def _on_comparison_parameters_changed(self, parameters):
        self.session_controller.set_view(comparison_parameters=dict(parameters))
        if self._composition is not None:
            self._composition.parameters.update(parameters)
        if isinstance(self.player.cache, CompositeCache):
            self.player.cache.set_parameters(parameters)
            self.player.seek(self.player.current_frame)
        self._schedule_scene_state_save()

    def _load(self, info):
        self._artist_seed_layouts.clear()
        self._artist_track_result_mode = None
        self._media_open_generation += 1
        self._navigation_generation += 1
        if not self._scene_restore_loading:
            scene_state.invalidate_pending_restore(self)
        old_source = self.session_controller.current
        if old_source is not None and self.info is not None:
            self._capture_current_review()
        # Session restore / role switch must interpret the sequence using the
        # previously selected *logical Source* policy before frame mapping,
        # decoder allocation and review-note projection are constructed.
        if not self._applying_composition and getattr(info, 'is_sequence', False):
            associated = (self.session_controller.source_for_path(info.path)
                          or self.session_controller.current)
            if (associated is not None and info.declared_frames is None and
                    os.path.normpath(associated.active_path() or '') ==
                    os.path.normpath(info.path) and
                    associated.timing.get('declared_frames') is not None):
                # Restoring a named range such as 999-1009x2#.exr must recover
                # absent leading/trailing frames, not infer a shorter range
                # from only the images still on disk.
                info = info.with_authored_timeline(
                    associated.timing['declared_frames'])
            policy = ((associated.review or {}).get('missing_frame_policy', 'skip')
                      if associated is not None else 'skip')
            if policy not in self.missing_actions:
                policy = 'skip'
            info = info.with_missing_policy(policy)
        # A synthetic composite MediaInfo describes a view, not a media
        # representation. Only normal source loads update source metadata.
        source = (self.session_controller.current if self._applying_composition
                  else self.session_controller.reconcile_info(
                      info, source_id=getattr(info, 'source_id', None)))
        if source is not None and not self._applying_composition:
            # Precision FramePayload and legacy review annotations now refer to
            # the same logical source, independent of the filename/role/path.
            info.source_id = source.id
        # Pending timeline callbacks refer to the previous source's frames.
        # Loading another clip must discard them before any decoder callbacks.
        self._maya_read_timer.stop()
        self._maya_write_timer.stop()
        self._queued_player_frame = None
        self._queued_maya_frame = None
        if self.sync_btn.isChecked():
            self.sync_btn.setChecked(False)
        self._cancel_tracking_job()
        self._suspend_undo = True   # loading clears drawings; not an undo step
        self.info = info
        self._sync_missing_frame_menu()
        self.surface.set_placeholder_visible(False)
        self._clear_tracking(update=False)
        self.surface.set_stabilization_offset(None)
        self._stabilization_plan = None
        self.stabilize_view_cb.blockSignals(True)
        self.stabilize_view_cb.setChecked(False)
        self.stabilize_view_cb.blockSignals(False)
        self._lane_timer.stop()
        self._needs_open_lanes = True
        self.waveform_job.cancel()
        self.thumb_job.cancel()
        self._task_end('thumbs')
        self._task_end('waveform')
        self._waveform_ready = self._thumbs_ready = False
        self.timeline.clear_waveform()
        self.timeline.clear_thumbnails()
        self.timeline.clear_cache_ranges()
        self.timeline.clear_cached_frames()
        self._markers.clear()
        self.timeline.set_markers(())

        for act in (self.act_flip_h, self.act_flip_v):
            act.blockSignals(True)
            act.setChecked(False)
            act.blockSignals(False)
        self.review_flip_h.setChecked(False)
        self.review_flip_v.setChecked(False)
        self.surface.set_flip(False, False)
        self._current_flip_h = False
        self._current_flip_v = False

        self.player.load(info)
        # The primary viewport, annotations, crop guides and pixel inspector
        # share one PAR+orientation matrix. Decoder pixels stay native; do not
        # bake a display-only quarter-turn into source IDs or review geometry.
        self._apply_view_geometry(info, source)
        self.player.set_loop_mode(self._current_loop_mode())
        # J/K/L shuttle speed and direction persist across media switches.
        self.player.set_speed(float(self.player.speed or 1.0))

        self._set_media_window_title(info.path)
        self.media_name.setText(os.path.basename(info.path))
        self.media_name.setToolTip(info.path)
        self.media_lbl.setToolTip(info.path)
        self.status_lbl.setToolTip('')
        source_rate = self.fps_combo.findData('source')
        self.fps_combo.setItemText(source_rate, 'Source ({:.3f} fps)'.format(info.fps)
                                   if abs(info.fps - round(info.fps)) > 1e-4
                                   else 'Source ({:g} fps)'.format(info.fps))
        audio_description = getattr(info, 'audio_description', None)
        if audio_description is None:
            # Defensive compatibility for a MediaInfo instance created by a
            # stale pre-reload callback. New loads use the current class.
            audio_description = 'Audio metadata unavailable'
        self.media_lbl.setText(
            '{} × {}\n{:g} fps  ·  {} frames\nAudio: {}'.format(
                info.width, info.height, info.fps, info.frame_count,
                audio_description))
        if getattr(info, 'is_sequence', False):
            missing = info.missing_frame_count
            if missing:
                label = '{} missing source frames; policy: {}'.format(
                    missing, info.missing_policy)
                self.media_lbl.setToolTip(info.path + '\n' + label)
                self.status_lbl.setToolTip(label)
        self.out_w_le.setText(str(info.width))
        self.out_h_le.setText(str(info.height))

        self.timeline.set_frame_count(info.frame_count, info.fps)
        self.timeline.set_range(0, info.frame_count - 1)
        self.timeline.set_frame(0)
        for spin, value in ((self.in_spin, 0), (self.out_spin, info.frame_count - 1)):
            spin.blockSignals(True)
            spin.setRange(0, info.frame_count - 1)
            spin.setValue(value)
            spin.blockSignals(False)
        self.export_range_lbl.setText(
            'Frames 0 to {}  ·  {} frames'.format(
                info.frame_count - 1, info.frame_count))

        self._set_enabled(True)
        self.status_lbl.setText('Ready. Choose a workflow from the left toolbar.')
        # Thumbnails and waveform use separate decoders; let the first
        # picture reach the viewer before starting those optional jobs.

        # Start each clip with a clean history reflecting its loaded state.
        self._suspend_undo = False
        self._reset_undo()

        # Put keyboard focus on the viewer so transport/tool shortcuts fire
        # immediately after a clip loads, without a stray click first.
        self.surface.setFocus()

        # Record the new source into the scene's fileInfo right away.
        self._schedule_scene_state_save()

        # Keep the current file in the playlist as its default item (normal
        # loads only; during composition the window is driving the list).
        if self.playlist_panel is not None and getattr(info, 'path', None):
            if not self._applying_composition:
                self.playlist_panel.add_paths(
                    [info.path], active=info.path, emit=False)
            else:
                self.playlist_panel.set_active_path(info.path)
        if not self._applying_composition and source is not None:
            self._restore_current_review(source)
        # A direct single-Source load is NEVER still the old comparison/record
        # timeline, even if that Source happened to be a member of it. Retaining
        # the old Composition here would let an Export UI action unknowingly
        # deliver OLD multi-source pixels after an artist switched back to a
        # single native plate. Explicit composition construction owns its own
        # short-lived _applying_composition flag, and only that path may retain
        # comparison members or their signed record-timeline segments.
        comp = self._composition
        if (not self._applying_composition or
                comp is None or not any(
                m.source_id == info.path or
                (self.session_controller.source_for_path(info.path) is not None and
                 m.source_id == self.session_controller.source_for_path(info.path).id)
                for m in comp.members)):
            self._clear_composition()
        elif comp is not None:
            if comp.mode == composition_mod.SEQUENCE:
                self.timeline.set_segments(
                    [seg.to_tuple() for seg in comp.segments()])
        self._sync_missing_frame_menu()
        self._update_reference_actions()

    def _apply_view_geometry(self, info, source=None):
        """Present decoded native pixels at correct pixel aspect/orientation.

        Orientation is a source/session view choice, never silently applied to
        managed output, color data or the native annotation coordinate system.
        Unsupported/stale media metadata defaults visibly to square pixels.
        """
        par = getattr(info, 'pixel_aspect_ratio', 1.0)
        if self._composition is not None:
            rotation = self.session_controller.session.view.get(
                'comparison_view_rotation', 0)
        else:
            rotation = ((source.review or {}).get('view_rotation', 0)
                        if source is not None else 0)
        try:
            self.surface.set_image_geometry(par, rotation)
        except (ValueError, TypeError, OverflowError) as exc:
            self.surface.set_image_geometry(1.0, 0)
            self.status_lbl.setToolTip('Unsupported source image geometry: {}'.format(exc))
        metadata = getattr(info, 'metadata', {}) or {}
        window = metadata.get('data_window')
        display = metadata.get('display_window')
        expected = (0, 0, info.width, info.height)
        if metadata.get('exr_display_canvas_rectified'):
            self.surface.frame_item.setToolTip(
                'Native EXR dataWindow {} rectified onto displayWindow {}. '
                'Image annotations and crop use display-local coordinates; '
                'signed EXR pixel origins remain available in pixel inspection. '
                'Current managed exports reject noncanonical windows.'.format(
                    tuple(window), tuple(display)))
        elif (window is not None and tuple(window) != expected or
                display is not None and tuple(display) != expected):
            self.surface.frame_item.setToolTip(
                'EXR native data/display windows are preserved as metadata; '
                'this Qt raster view currently uses data-window-local '
                'coordinates. Offset/display-canvas placement and managed '
                'export require explicit geometric rectification.')

    def _set_view_rotation(self, rotation):
        """Rotate image/overlays as one affine viewport without rewriting notes.

        This is a genuine source/session view edit; unchanged rotation never
        changes session state or schedules autosave. Source/Working/Display
        export rejects unsupported rotated presentation instead of dropping it.
        """
        if self.info is None:
            return
        rotation = int(rotation) % 360
        if rotation not in (0, 90, 180, 270):
            return
        current = self.surface.image_geometry()
        if rotation == current.rotation:
            return
        if self._stabilization_plan is not None:
            self._set_stabilization_preview(False)
        self.surface.set_image_geometry(current.pixel_aspect, rotation)
        if self._composition is not None:
            before = dict(self.session_controller.session.view)
            self.session_controller.set_view(comparison_view_rotation=rotation)
            changed = self.session_controller.session.view != before
        else:
            source = self.session_controller.current
            changed = bool(source is not None and
                           self.session_controller.update_review(
                               {'view_rotation': rotation}, source_id=source.id))
        if changed:
            self._schedule_scene_state_save()
        self.status_lbl.setText(
            'View rotated {}° clockwise (display-only; rotated export '
            'must be explicitly supported).'.format(rotation))

    def _rotate_view(self, delta):
        if self.info is not None:
            self._set_view_rotation(self.surface.image_geometry().rotation + delta)

    def _sync_missing_frame_menu(self):
        """Reflect the actual source timeline without editing settings/state."""
        info = self.info
        available = (info is not None and info.is_sequence and
                     self._composition is None)
        mode = (getattr(info, 'missing_policy', 'skip') if available else 'skip')
        for name, act in self.missing_actions.items():
            act.blockSignals(True)
            act.setChecked(name == mode)
            act.setEnabled(available)
            act.blockSignals(False)

    def _set_missing_frame_policy(self, policy):
        """Rebuild one source's frame map, retaining notes and source identity.

        No independent clock/timeline: Player and FrameMapping both receive
        the same dense display indices whose source numbers may include holes.
        """
        source = self.session_controller.current
        info = self.info
        if (source is None or info is None or not info.is_sequence or
                self._composition is not None or policy not in self.missing_actions):
            self._sync_missing_frame_menu()
            return
        if policy == getattr(info, 'missing_policy', 'skip'):
            return
        try:
            changed_info = info.with_missing_policy(policy)
        except ValueError as exc:
            self.status_lbl.setText('Missing-frame setting unavailable: {}'.format(exc))
            self._sync_missing_frame_menu()
            return
        self._capture_current_review()
        self.session_controller.update_review({'missing_frame_policy': policy},
                                              source_id=source.id)
        self._load(changed_info)
        self.status_lbl.setText('Sequence missing frames: {} ({} holes).'.format(
            policy, changed_info.missing_frame_count))

    def _schedule_scene_state_save(self):
        """Debounced Maya snapshot and portable session recovery checkpoint."""
        if (self._closed or getattr(self, '_restoring_review', False) or
                getattr(self, '_restoring_scene_state', False)):
            return
        self._scene_state_timer.start()

    def _write_scene_state(self):
        if (self._closed or getattr(self, '_restoring_review', False) or
                getattr(self, '_restoring_scene_state', False)):
            return
        self._capture_current_review()
        if self.session_controller.has_unsaved_changes():
            try:
                self.session_controller.save_recovery(self._recovery_path())
            except (OSError, IOError, TypeError, ValueError) as exc:
                self.status_lbl.setText('Session recovery failed: {}'.format(exc))
        # The kBeforeSave scene callback writes Maya fileInfo when the scene is
        # actually saved. No reason to mark the Maya scene dirty every 2 min.

    def _restore_scene_state_on_launch(self):
        """Read Maya's small snapshot now, resume it after the first paint."""
        if cmds is not None:
            state = scene_state.load_scene_state()
            if state is not None:
                self._launch_state = (self._scene_restore_generation,
                                      self._media_open_generation, state)

    def paintEvent(self, event):
        super(FrameReviewerWindow, self).paintEvent(event)
        pending = getattr(self, '_launch_state', None)
        if pending is None:
            return
        self._launch_state = None
        generation, media_generation, state = pending

        def restore():
            if (not self._closed and generation == self._scene_restore_generation
                    and media_generation == self._media_open_generation):
                scene_state.apply_state(self, state, launch=True)

        QtCore.QTimer.singleShot(0, restore)

    def _set_enabled(self, on):
        widgets = [self.timeline, self.in_spin, self.out_spin, self.first_btn, self.prev_btn,
                   self.play_btn, self.next_btn, self.last_btn, self.loop_btn,
                   self.sync_btn, self.sync_offset_spin,
                   self.set_in_btn, self.set_out_btn,
                   self.reset_range_btn, self.speed_combo,
                   self.fps_combo, self.out_w_le, self.out_h_le,
                   self.mute_btn, self.volume_slider, self.draw_color_btn,
                   self.draw_width, self.draw_width_slider,
                   self.draw_opacity, self.draw_opacity_slider,
                   self.draw_smoothing, self.draw_smoothing_slider,
                   self.pressure_size_check, self.pressure_opacity_check,
                   self.brush_mode_btn, self.eraser_mode_btn,
                   self.rect_mode_btn, self.ellipse_mode_btn,
                   self.arrow_mode_btn, self.text_mode_btn,
                   self.delete_selected_btn,
                   self.clear_drawing_btn, self.undo_drawing_btn,
                   self.blank_drawing_btn, self.delete_all_notes_btn,
                   self.prev_drawing_btn, self.next_drawing_btn,
                   self.import_notes_btn, self.export_notes_btn,
                   self.composition_combo, self.fit_btn,
                   self.zoom_out_btn, self.zoom_in_btn,
                   self.apply_crop_btn, self.clear_crop_btn, self.crop_overlay_check,
                   self.review_thumbs_check, self.review_wave_check,
                   self.review_flip_h, self.review_flip_v,
                   self.tracking_mode,
                   self.media_prev_marker_btn, self.media_next_marker_btn,
                   self.export_btn]
        widgets += list(self.draw_swatches) + self._crop_fields
        if self.track_btn is not None:
            widgets += [self.track_btn, self.clear_track_btn]
        for widget in widgets:
            widget.setEnabled(on)
        self.apply_crop_btn.setEnabled(on and self.info is not None)
        self.clear_crop_btn.setEnabled(on and self.info is not None and self.surface.crop() is not None)
        if not self._tracking_available:
            self.track_btn.setEnabled(False)
            self.clear_track_btn.setEnabled(False)
            self.tracking_mode.setEnabled(False)
        for act in (self.act_export, self.act_thumbs, self.act_wave, self.act_crop,
                    self.act_loop, self.act_flip_h, self.act_flip_v,
                    self.act_toggle_marker, self.act_previous_marker,
                    self.act_next_marker, self.act_clear_markers,
                    self.act_set_reference):
            act.setEnabled(on)

    # ----------------------------------------------------------- playback
    def player_set_loop(self, enabled):
        if enabled and self.act_ping_pong.isChecked():
            self.act_ping_pong.setChecked(False)
        self.player.set_loop_mode('loop' if enabled else 'once')
        self.settings.set('playback/loop_mode', 'loop' if enabled else 'once')

    def _current_loop_mode(self):
        if self.act_ping_pong.isChecked():
            return 'ping_pong'
        return 'loop' if self.act_loop.isChecked() else 'once'

    def _set_ping_pong(self, enabled):
        if enabled:
            self.act_loop.setChecked(False)
        mode = 'ping_pong' if enabled else self._current_loop_mode()
        self.player.set_loop_mode(mode)
        self.settings.set('playback/loop_mode', mode)

    def _play_reverse(self):
        previous = float(self.player.speed)
        self._set_speed(max(-8.0, previous * 2.0) if previous < 0 and
                        self.player.playing else -1.0)
        if not self.player.playing:
            self.player.play()

    def _play_forward(self):
        previous = float(self.player.speed)
        self._set_speed(min(8.0, previous * 2.0) if previous > 0 and
                        self.player.playing else 1.0)
        if not self.player.playing:
            self.player.play()

    def _support_report(self):
        from ..core.support_report import report_json
        host = {'qt': QtCore.qVersion()}
        if cmds is not None:
            try:
                host['maya'] = str(cmds.about(version=True))
            except (RuntimeError, ValueError):
                host['maya'] = 'unavailable'
        report = report_json(session=self.session_controller.session,
                             player=self.player, host=host)
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle('FrameReviewer Capabilities / Support')
        dialog.resize(680, 560)
        layout = QtWidgets.QVBoxLayout(dialog)
        details = QtWidgets.QPlainTextEdit()
        details.setReadOnly(True)
        details.setPlainText(report)
        layout.addWidget(details)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close)
        copy_button = buttons.addButton('Copy Redacted Report',
                                        QtWidgets.QDialogButtonBox.ActionRole)
        copy_button.clicked.connect(
            lambda: QtWidgets.QApplication.clipboard().setText(report))
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec_()

    def _show_playback_diagnostics(self):
        player = self.player
        cache = player.cache
        snapshot = {
            'fps': player.fps, 'frame_count': player.frame_count,
            'current_frame': player.current_frame, 'playing': player.playing,
            'speed': player.speed, 'loop_mode': player.loop_mode,
            'timing': player.playback_policy,
            'load_to_first_picture_ms': player.first_picture_ms,
            'scrub_index_samples': player._scrub_index.status()[0] if player._scrub_index else 0,
            'indexed_preview_ready': bool(player._scrub_index and
                                          player._scrub_index.is_frame_complete()),
            'picture': ('fast preview' if player._fast_proxy else
                        'indexed reverse preview' if player._reverse_proxy else 'original'),
            'cache': None if cache is None else {
                'mode': cache.mode,
                'frames': sum(b - a + 1 for a, b in cache.cached_ranges()),
                'capacity_frames': cache.capacity,
                'decode_size': list(cache.size),
                'ranges': [list(r) for r in cache.cached_ranges()]},
        }
        if self.info is not None:
            snapshot['source_timeline'] = {
                'path': self.info.path,
                'source_frame': self.info.frame_mapping().display_to_source(
                    self.player.current_frame),
                'missing_frame_policy': getattr(self.info, 'missing_policy', 'skip'),
                'missing_frame_count': getattr(self.info, 'missing_frame_count', 0),
            }
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle('Playback Diagnostics')
        dialog.resize(560, 420)
        layout = QtWidgets.QVBoxLayout(dialog)
        text = QtWidgets.QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(json.dumps(snapshot, indent=2, sort_keys=True))
        layout.addWidget(text, 1)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close)
        copy_btn = buttons.addButton('Copy', QtWidgets.QDialogButtonBox.ActionRole)
        copy_btn.clicked.connect(
            lambda: QtWidgets.QApplication.clipboard().setText(text.toPlainText()))
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec_() if hasattr(dialog, 'exec_') else dialog.exec()

    def _maya_frame(self):
        if cmds is None:
            return None
        try:
            return float(cmds.currentTime(query=True))
        except Exception:
            return None

    def _toggle_maya_sync(self, enabled):
        if not enabled:
            self._maya_sync_timer.stop()
            self._maya_write_timer.stop()
            self._maya_read_timer.stop()
            self._queued_maya_frame = None
            self._queued_player_frame = None
            self._sync_offset = None
            self._last_maya_frame = None
            return
        maya_frame = self._maya_frame()
        if maya_frame is None or self.info is None:
            self.sync_btn.blockSignals(True)
            self.sync_btn.setChecked(False)
            self.sync_btn.blockSignals(False)
            self.status_lbl.setText('Maya timeline sync is unavailable.')
            return
        # This value never changes until Sync is toggled off and on again.
        self._sync_offset = float(self.player.current_frame) - maya_frame
        self._last_maya_frame = maya_frame
        self._maya_sync_timer.start()

    def _on_sync_offset_changed(self, *args):
        self.settings.set('sync/offset', int(self.sync_offset_spin.value()))
        if not self.sync_btn.isChecked() or self.info is None:
            return
        # Re-align immediately: force the next poll to accept Maya's frame, then
        # nudge both directions so the new offset takes effect without waiting.
        self._last_maya_frame = None
        if self.sync_player_to_maya.isChecked():
            self._sync_from_maya()
        elif self.sync_maya_to_player.isChecked():
            self._sync_maya_from_player(self.player.current_frame)

    def _sync_from_maya(self):
        if (self._closed or self._shutting_down or
                not self.sync_btn.isChecked() or self._sync_updating or
                not self.sync_player_to_maya.isChecked() or self.info is None):
            return
        # When FrameReviewer is playing, it is the timeline master. Accepting
        # our own delayed currentTime writes as new Maya seeks creates a
        # feedback loop and restarts FFmpeg workers repeatedly.
        if self.player.playing and self.sync_maya_to_player.isChecked():
            return
        if self._maya_write_timer.isActive() or self._queued_maya_frame is not None:
            return
        maya_frame = self._maya_frame()
        if maya_frame is None or maya_frame == self._last_maya_frame:
            return
        self._last_maya_frame = maya_frame
        target = int(round(maya_frame + self._sync_offset - self.sync_offset_spin.value()))
        target = int(utils.clamp(target, 0, self.player.frame_count - 1))
        self._queued_player_frame = target
        # Multiple slider events collapse into one seek every 55ms. Starting
        # the single-shot again on each 20ms Maya poll would postpone playback
        # indefinitely until scrubbing stopped.
        if not self._maya_read_timer.isActive():
            self._maya_read_timer.start(55)

    def _flush_maya_scrub(self):
        target = self._queued_player_frame
        self._queued_player_frame = None
        if (target is None or self._closed or self._shutting_down or
                self.info is None or
                not self.sync_btn.isChecked() or
                not self.sync_player_to_maya.isChecked() or
                (self.player.playing and self.sync_maya_to_player.isChecked()) or
                target == self.player.current_frame):
            return
        self._sync_updating = True
        try:
            if self.player.playing:
                self.player.pause()
            self.player.seek(target)
        finally:
            self._sync_updating = False

    def _sync_maya_from_player(self, frame):
        if (self._closed or self._shutting_down or
                not self.sync_btn.isChecked() or self._sync_updating or
                not self.sync_maya_to_player.isChecked() or
                self._sync_offset is None or cmds is None):
            return
        maya_frame = float(frame) - self._sync_offset + self.sync_offset_spin.value()
        self._queued_maya_frame = maya_frame
        if not self._maya_write_timer.isActive():
            # At most 10 Maya evaluation updates/s while video is playing.
            # Manual frame stepping still propagates on the next Qt turn.
            self._maya_write_timer.start(100 if self.player.playing else 0)

    def _flush_maya_write(self):
        maya_frame = self._queued_maya_frame
        self._queued_maya_frame = None
        if (maya_frame is None or self._closed or self._shutting_down or
                cmds is None or
                not self.sync_btn.isChecked() or
                not self.sync_maya_to_player.isChecked()):
            return
        if abs(float(maya_frame) - float(self._last_maya_frame or 0)) < .5:
            return
        self._sync_updating = True
        try:
            cmds.currentTime(maya_frame, edit=True)
            self._last_maya_frame = maya_frame
        except Exception:
            pass
        finally:
            self._sync_updating = False

    def _set_marked_range(self, in_frame, out_frame):
        """Commit paired mark edits in one transaction (no signal races)."""
        if self.info is None:
            return
        last = self.player.frame_count - 1
        start = int(utils.clamp(in_frame, 0, last))
        end = int(utils.clamp(out_frame, start, last))
        self.in_spin.blockSignals(True)
        self.out_spin.blockSignals(True)
        try:
            self.in_spin.setValue(start)
            self.out_spin.setValue(end)
        finally:
            self.in_spin.blockSignals(False)
            self.out_spin.blockSignals(False)
        self._range_changed()
        self._commit_range_undo()
        self._schedule_scene_state_save()

    def _mark_in(self):
        if self.info is None:
            return
        frame = self.player.current_frame
        self._set_marked_range(frame, max(frame, self.out_spin.value()))

    def _mark_out(self):
        if self.info is None:
            return
        frame = self.player.current_frame
        self._set_marked_range(min(self.in_spin.value(), frame), frame)

    def _reset_marked_range(self):
        if self.info is not None:
            self._set_marked_range(0, self.player.frame_count - 1)

    def _toggle_frame_marker(self):
        if self.info is None:
            return
        frame = self.player.current_frame
        if frame in self._markers:
            self._markers.remove(frame)
        else:
            self._markers.add(frame)
        self.timeline.set_markers(self._markers)

    def _previous_frame_marker(self):
        previous = [frame for frame in self._markers
                    if frame < self.player.current_frame]
        if previous:
            self._scrub(max(previous))

    def _next_frame_marker(self):
        following = [frame for frame in self._markers
                     if frame > self.player.current_frame]
        if following:
            self._scrub(min(following))

    def _clear_frame_markers(self):
        self._markers.clear()
        self.timeline.set_markers(())

    def _set_speed(self, value):
        self.player.set_speed(value)
        if self.speed_combo.currentData() != value:
            index = self.speed_combo.findData(value)
            if index >= 0:
                self.speed_combo.blockSignals(True)
                self.speed_combo.setCurrentIndex(index)
                self.speed_combo.blockSignals(False)
        act = self.speed_actions.get(value)
        if act is not None and not act.isChecked():
            act.setChecked(True)

    def _set_decode_width(self, width):
        self.cache_policy.decode_width = width
        self.settings.set('cache/decode_width', width)

    def _set_scrub_previews(self, enabled):
        self.player.set_scrub_previews(enabled)
        self.settings.set('cache/scrub_previews', bool(enabled))

    def _scrub_timeline(self, frame):
        if self.player.cache is None:
            return
        self._navigation_generation += 1
        if self._restoring_scene_state:
            scene_state.invalidate_pending_restore(self)
        if self.player.playing:
            self.player.pause()
        self.player.scrub(frame)

    def _finish_timeline_scrub(self, frame):
        if self.player.cache is not None:
            self.player.scrub(frame, final=True)

    def _scrub(self, frame):
        self._navigation_generation += 1
        if self._restoring_scene_state:
            scene_state.invalidate_pending_restore(self)
        if self.player.playing:
            self.player.pause()
        self.player.seek(frame)

    def _on_frame_changed(self, frame):
        previous = self._history_frame
        self._history_frame = int(frame)
        if (previous != frame and not self._suspend_undo and
                self.info is not None):
            if self._navigation_step is not None:
                # Consecutive seeks, timeline drags and playback are one
                # navigation step; redo must land on the latest frame.
                self._navigation_step['end'] = int(frame)
            elif self._recent_drawing_edit:
                navigation = {'start': previous, 'end': int(frame)}
                self._undo.push(
                    lambda n=navigation: self._apply_frame_state(n['start']),
                    lambda n=navigation: self._apply_frame_state(n['end']))
                self._navigation_step = navigation
                self._recent_drawing_edit = False
        self.frame_lbl.setText('{} / {}'.format(frame, self.player.frame_count - 1))
        if self.info is not None:
            frame_source = self.info.frame_mapping().display_to_source(frame)
            if self._composition is not None:
                self.frame_lbl.setToolTip('Playlist frame {}'.format(frame))
            else:
                self.frame_lbl.setToolTip('Source frame {}'.format(frame_source))
        self.timeline.set_frame(frame)
        self.surface.set_current_frame(frame)
        self._sync_maya_from_player(frame)
        if self.tracking_enabled:
            self._apply_tracked_crop()
            if self.tool_stack.currentWidget() is self._tool_pages.get('track'):
                self._refresh_tracking_quality()
        self._apply_stabilization_frame(frame)
        self._refresh_artist_tracking_points()
        # A moving playhead is navigation, not an edit. Scene save/shutdown
        # still captures its final position without generating autosaves.

    def _on_playing_changed(self, playing):
        if playing:
            self._navigation_generation += 1
            if self._restoring_scene_state:
                scene_state.invalidate_pending_restore(self)
            # Ignore a pending Maya scrub queued just before the Play click.
            # Otherwise its delayed handler pauses/reseeks the newly started
            # decoder and was reproducibly unstable in scrub→Play sequences.
            self._maya_read_timer.stop()
            self._queued_player_frame = None
        self._refresh_artist_tracking_points()
        if not playing:
            page = self.tool_stack.currentWidget()
            if page is self._tool_pages.get('crop'):
                self._refresh_crop_readout(self.surface.crop())
            elif page is self._tool_pages.get('track'):
                self._refresh_tracking_quality()
        self.play_btn.setIcon(self._transport_icon('SP_MediaPause' if playing else 'SP_MediaPlay'))

    def _range_changed(self, *args):
        self.player.set_range(self.in_spin.value(), self.out_spin.value())
        self.timeline.set_range(self.player.in_frame, self.player.out_frame)
        if self.info is not None:
            count = self.player.out_frame - self.player.in_frame + 1
            self.export_range_lbl.setText(
                'Frames {} to {}  ·  {} frames'.format(
                    self.player.in_frame, self.player.out_frame, count))

    # ------------------------------------------------------------- undo/redo
    def _on_surface_edited(self, frame):
        """A drawing/erase change was committed; record it as one undo step."""
        if self._suspend_undo:
            return
        before = self._drawing_snapshot
        after = self.surface.snapshot_drawings()
        if before == after:
            return
        self._navigation_step = None
        self._undo.push(
            lambda b=before, f=frame: self._apply_drawing_state(b, f),
            lambda a=after, f=frame: self._apply_drawing_state(a, f),
            frame)
        self._drawing_snapshot = after
        self._recent_drawing_edit = True

    def _apply_frame_state(self, frame):
        self._scrub(frame)

    def _apply_drawing_state(self, snapshot, frame):
        # Jump to the frame the edit happened on, then restore its strokes.
        self._suspend_undo = True
        try:
            if frame is not None and frame >= 0:
                self._scrub(frame)
            self.surface.restore_drawings(snapshot)
        finally:
            self._suspend_undo = False
        self._drawing_snapshot = self.surface.snapshot_drawings()

    def _commit_range_undo(self, *args):
        if self._suspend_undo or self.info is None:
            return
        new = (self.in_spin.value(), self.out_spin.value())
        if new == self._range_snapshot:
            return
        old = self._range_snapshot
        self._navigation_step = None
        self._recent_drawing_edit = False
        self._undo.push(lambda o=old: self._apply_range(o),
                        lambda n=new: self._apply_range(n), None)
        self._range_snapshot = new

    def _apply_range(self, pair):
        self._suspend_undo = True
        try:
            self._set_marked_range(pair[0], pair[1])
        finally:
            self._suspend_undo = False
        self._range_snapshot = pair

    def _reset_undo(self):
        self._undo.clear()
        self._drawing_snapshot = self.surface.snapshot_drawings()
        self._range_snapshot = (self.in_spin.value(), self.out_spin.value())
        self._history_frame = self.player.current_frame
        self._recent_drawing_edit = False
        self._navigation_step = None

    def _undo_action(self):
        self._perform_history_action(self._undo.undo)

    def _redo_action(self):
        self._perform_history_action(self._undo.redo)

    def _perform_history_action(self, action):
        self._navigation_step = None
        self._recent_drawing_edit = False
        self._suspend_undo = True
        try:
            action()
        finally:
            self._suspend_undo = False

    def _show_timeline_menu(self, position):
        """Expose the shared View actions beside the timeline."""
        menu = QtWidgets.QMenu(self.timeline)
        menu.addAction(self.act_thumbs)
        menu.addAction(self.act_wave)
        menu.addSeparator()
        menu.addAction('Fit Session', self.timeline.fit_session)
        menu.addAction('Fit Marked Range', self.timeline.fit_marked_range)
        menu.addAction('Zoom In', lambda: self.timeline.zoom_by(1.6))
        menu.addAction('Zoom Out', lambda: self.timeline.zoom_by(1.0 / 1.6))
        global_position = self.timeline.mapToGlobal(position)
        if hasattr(menu, 'exec'):
            menu.exec(global_position)
        else:
            menu.exec_(global_position)

    # ------------------------------------------------------- view toggles
    def _show_tool(self, name):
        page = self._tool_pages.get(name)
        if page is None:
            return
        if name == 'shotgrid' and self.shotgrid_panel is None:
            from ..integrations.shotgrid.widgets import ShotGridPanel
            self.shotgrid_panel = ShotGridPanel(
                load_path=self._load_path, settings=self.settings, parent=page,
                queue_playlist=self._queue_playlist_paths,
                link_version=self._link_shotgrid_version)
            page.setWidget(self.shotgrid_panel)
        elif name == 'track':
            self._verify_tracking()
        self.tool_stack.setCurrentWidget(page)
        titles = {
            'media': ('Media', '', 'V'),
            'playlist': ('Playlist', '', 'P'),
            'crop': ('Crop', '', 'C'),
            'draw': ('Notes', '', 'D'),
            'track': ('Track', '', 'T'),
            'review': ('Review', '', 'R'),
            'export': ('Export', '', 'X'),
            'shotgrid': ('Flow / ShotGrid', '', 'G'),
        }
        title, subtitle, shortcut = titles.get(name, (name.title(), '', ''))
        self.tool_title.setText(title)
        self.tool_subtitle.setText(subtitle)
        self.tool_subtitle.setVisible(bool(subtitle))
        self.tool_header_icon.setPixmap(self._icon(name).pixmap(21, 21))
        self.tool_shortcut_hint.setText(shortcut)
        self.tool_shortcut_hint.setVisible(bool(shortcut))
        button = self._tool_buttons.get(name)
        if button is not None:
            button.setChecked(True)
        self.surface.set_tool('draw' if name == 'draw' else
                              'crop' if name in ('crop', 'track') else 'select')
        self.act_side.setChecked(True)
        self._refresh_artist_tracking_points()
        if name == 'crop':
            self._refresh_crop_readout(self.surface.crop())
        elif name == 'track':
            self._refresh_tracking_quality()

    def _toggle_side(self, visible):
        self.side.setVisible(visible)
        self._refresh_artist_tracking_points()

    def _toggle_toolbar(self, visible):
        self.toolbar.setVisible(visible)

    def _toggle_timeline(self, visible):
        self.timeline.setVisible(visible)

    def _toggle_transport(self, visible):
        self.transport_bar.setVisible(visible)

    def _toggle_statusbar(self, visible):
        self.status_bar.setVisible(visible)

    def _ensure_draw_color_picker(self):
        if self.draw_color_picker is not None:
            return
        self.draw_color_picker = QtWidgets.QColorDialog(
            self._draw_color, self.draw_color_menu)
        no_buttons = getattr(QtWidgets.QColorDialog, 'NoButtons', None)
        non_native = getattr(QtWidgets.QColorDialog, 'DontUseNativeDialog', None)
        if hasattr(QtWidgets.QColorDialog, 'ColorDialogOption'):
            options = QtWidgets.QColorDialog.ColorDialogOption
            no_buttons = no_buttons or options.NoButtons
            non_native = non_native or options.DontUseNativeDialog
        self.draw_color_picker.setOptions(no_buttons | non_native)
        # Switching the native dialog off creates a new editor. Seed its
        # value afterward from the already-restored brush preference.
        self.draw_color_picker.setCurrentColor(self._draw_color)
        color_widget_action = QtWidgets.QWidgetAction(self.draw_color_menu)
        color_widget_action.setDefaultWidget(self.draw_color_picker)
        self.draw_color_menu.addAction(color_widget_action)
        self.draw_color_picker.currentColorChanged.connect(self._set_drawing_color)

    def _set_drawing_color(self, color):
        color = QtGui.QColor(color)
        if not color.isValid():
            return
        self._draw_color = color
        self.surface.set_drawing_style(color=color)
        self.draw_color_btn.setStyleSheet(
            'QToolButton { background:%s; border:1px solid %s; '
            'border-radius:3px; }' % (color.name(), style.SWATCH_BORDER))
        if self.draw_color_picker is not None and self.draw_color_picker.currentColor() != color:
            self.draw_color_picker.blockSignals(True)
            self.draw_color_picker.setCurrentColor(color)
            self.draw_color_picker.blockSignals(False)
        self.settings.set('draw/color', color.name())

    def _update_brush_style(self, *args):
        self.surface.set_drawing_style(
            width=self.draw_width.value(),
            eraser_size=self._draw_tool_sizes['eraser'],
            opacity=self.draw_opacity.value() / 100.0,
            smoothing=self.draw_smoothing.value(),
            pressure_size=self.pressure_size_check.isChecked(),
            pressure_opacity=self.pressure_opacity_check.isChecked())

    def _on_draw_size_changed(self, value):
        mode = self._current_draw_mode
        self._draw_tool_sizes[mode] = int(value)
        key = 'draw/width' if mode == 'brush' else 'draw/width/' + mode
        self.settings.set(key, int(value))
        self._update_brush_style()

    def _set_draw_mode(self, mode):
        spec = TOOL_BY_ID.get(mode, TOOL_BY_ID['brush'])
        mode = spec.id
        self._current_draw_mode = mode
        self.surface.set_draw_mode(mode)
        self.draw_color_btn.setEnabled(mode not in ('eraser', 'select'))
        self.draw_tip_title.setText(spec.settings_title)
        self.draw_width_caption.setText(spec.size_label)
        maximum = spec.max_size
        self.draw_width.blockSignals(True)
        self.draw_width_slider.blockSignals(True)
        self.draw_width.setRange(1, maximum)
        self.draw_width_slider.setRange(1, maximum)
        self.draw_width.setValue(self._draw_tool_sizes.get(mode, 3))
        self.draw_width_slider.setValue(self._draw_tool_sizes.get(mode, 3))
        self.draw_width_slider.blockSignals(False)
        self.draw_width.blockSignals(False)
        is_select = mode == 'select'
        self.draw_settings_stack.setCurrentIndex(0 if is_select else 1)
        self.draw_color_panel.setEnabled(mode != 'eraser')
        self.draw_opacity_panel.setEnabled(mode != 'eraser')
        self.draw_smoothing_panel.setEnabled(mode == 'brush')
        self.pressure_opacity_check.setEnabled(mode != 'eraser')
        self.pressure_card.setEnabled(not is_select)
        self._update_brush_style()

    def _activate_draw_mode(self, mode):
        """Open annotation tools and select a drawing mode from a shortcut."""
        buttons = {
            'brush': self.brush_mode_btn,
            'eraser': self.eraser_mode_btn,
        }
        self._show_tool('draw')
        button = buttons[mode]
        if button.isChecked():
            self._set_draw_mode(mode)
        else:
            button.setChecked(True)

    def _on_tablet_pressure(self, pressure):
        value = int(round(utils.clamp(float(pressure), 0.0, 1.0) * 100))
        self.pressure_meter.setValue(value)
        self.tablet_status_lbl.setText(
            'Tablet pressure active' if value > 0 else
            'Tablet pressure ready')

    def _on_drawing_changed(self, count):
        if not count:
            self.drawing_lbl.setText('No active annotation')

    def _on_active_annotation_changed(self, key_frame, count):
        if key_frame < 0:
            self.drawing_lbl.setText('No active annotation')
            return
        if not count:
            self.drawing_lbl.setText('Blank key on frame {}'.format(key_frame))
            return
        held = key_frame != self.player.current_frame
        self.drawing_lbl.setText(
            '{} stroke{}\n{} frame {}'.format(
                count, '' if count == 1 else 's',
                'Held from' if held else 'On', key_frame))

    def _delete_all_notes(self):
        """Confirm and remove every annotation key as one undoable edit."""
        if not self.surface.drawing_frames():
            return
        result = QtWidgets.QMessageBox.question(
            self, 'Delete All Notes',
            'Delete every annotation and blank annotation frame?\n\n'
            'You can undo this action.',
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No)
        if result == QtWidgets.QMessageBox.Yes:
            self.surface.clear_drawings()

    def _step_drawing(self, direction):
        frames = self.surface.drawing_frames()
        current = self.player.current_frame
        candidates = ([frame for frame in frames if frame < current]
                      if direction < 0 else
                      [frame for frame in frames if frame > current])
        if candidates:
            self._scrub(max(candidates) if direction < 0 else min(candidates))

    def _toggle_onion(self, enabled):
        self.onion_enable.setChecked(bool(enabled))

    def _update_onion_skin(self, *_):
        value = self.onion_opacity.value()
        self.onion_opacity_label.setText('{}%'.format(value))
        self.act_onion.blockSignals(True)
        self.act_onion.setChecked(self.onion_enable.isChecked())
        self.act_onion.blockSignals(False)
        self.surface.set_onion_skin(
            enabled=self.onion_enable.isChecked(),
            before=self.onion_before.value(),
            after=self.onion_after.value(),
            opacity=value / 100.0,
            falloff=self.onion_falloff.isChecked(),
            tint=self.onion_tint.isChecked())
        for key, setting in (
                ('enabled', self.onion_enable.isChecked()),
                ('before', self.onion_before.value()),
                ('after', self.onion_after.value()),
                ('opacity', value),
                ('falloff', self.onion_falloff.isChecked()),
                ('tint', self.onion_tint.isChecked())):
            self.settings.set('onion/' + key, setting)

    def _notes_directory(self):
        if self.info is not None and self.info.path:
            return os.path.dirname(self.info.path)
        return os.path.expanduser('~')

    def _install_notes_payload(self, payload, replace=True):
        """Load a notes JSON onto the current source, keyed by source frame."""
        if self.info is None or self._composition is not None:
            raise ValueError('Open a single review source before importing notes.')
        mapping = self.info.frame_mapping()
        source, notes = note_serialization.parse_notes(payload)
        by_source = source.get('start_frame') is not None
        drawings = {}
        for note in notes:
            frame = int(note['frame'])
            if by_source and note.get('source_frame') is not None:
                try:
                    frame = mapping.source_to_display(int(note['source_frame']))
                except (KeyError, ValueError, IndexError):
                    continue
            if 0 <= frame < self.info.frame_count:
                drawings.setdefault(frame, []).extend(note.get('strokes') or [])
        self.surface.set_drawing_data(drawings, replace=replace)
        self._capture_current_review()
        self._reset_undo()
        return len(drawings)

    def _export_notes(self):
        drawings = self.surface.drawing_data()
        if not drawings:
            QtWidgets.QMessageBox.information(
                self, 'Export notes', 'There are no annotations to export.')
            return
        source_name = (os.path.splitext(os.path.basename(self.info.path))[0]
                       if self.info is not None else 'frame-review')
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, 'Export notes',
            os.path.join(self._notes_directory(), source_name + '-notes.json'),
            'FrameReviewer Notes (*.json)')
        if not path:
            return
        if not path.lower().endswith('.json'):
            path += '.json'
        source = {}
        if self.info is not None:
            source = {'path': self.info.path, 'width': self.info.width,
                      'height': self.info.height, 'frame_count': self.info.frame_count,
                      'fps': self.info.fps,
                      'start_frame': int(self.info.frame_mapping().first_source)}
        try:
            note_serialization.write_payload(
                path, note_serialization.build_payload(drawings, source))
        except (IOError, OSError, TypeError, ValueError) as exc:
            QtWidgets.QMessageBox.critical(self, 'Export notes failed', str(exc))
            return
        self.status_lbl.setText(
            'Exported {} annotation key{}.'.format(
                len(drawings), '' if len(drawings) == 1 else 's'))

    def _open_notes_path(self, path, remember_recent=False):
        """Restore the media and annotations recorded in a notes JSON."""
        if self._closed or (self._export_job is not None and self._export_job.isRunning()):
            return
        try:
            payload = note_serialization.read_payload(path)
            source, drawings = note_serialization.parse_payload(payload)
            if (not isinstance(source, dict) or
                    not isinstance(source.get('path'), str) or
                    not source['path'].strip()):
                raise ValueError('The notes file has no source media path.')
            original = os.path.expanduser(os.path.expandvars(source['path']))
            folder = os.path.dirname(os.path.abspath(path))
            paths = ([os.path.join(folder, original)] if not os.path.isabs(original) else [])
            paths += [self.source_resolver.mapper.map_existing(original), original,
                      os.path.join(folder, os.path.basename(original))]
            media = next((candidate for candidate in paths if os.path.isfile(candidate)), None)
            if media is None:
                raise IOError('Source media missing: ' + source['path'])
            info = ffmpegtools.probe(self.ffprobe, QtGui.QImageReader, media)
        except (IOError, OSError, TypeError, ValueError, KeyError, OverflowError) as exc:
            QtWidgets.QMessageBox.critical(self, 'Open notes failed', str(exc))
            return
        self._load(info)
        try:
            self._install_notes_payload(payload, replace=True)
        except (TypeError, ValueError, KeyError, PermissionError) as exc:
            QtWidgets.QMessageBox.critical(self, 'Open notes failed', str(exc))
            return
        if remember_recent:
            self._remember_recent(path)
        if self.session_controller.current is not None:
            self.session_controller.current.notes_ref = path
            self._capture_current_review()
        self.status_lbl.setText('Opened {} with {} note keys.'.format(
            os.path.basename(media), len(drawings)))

    def _import_notes(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, 'Import notes', self._notes_directory(),
            'FrameReviewer Notes (*.json);;JSON files (*.json)')
        if not path:
            return
        try:
            payload = note_serialization.read_payload(path)
            _source, drawings = note_serialization.parse_payload(payload)
        except (IOError, OSError, TypeError, ValueError, KeyError) as exc:
            QtWidgets.QMessageBox.critical(self, 'Import notes failed', str(exc))
            return
        replace = True
        if self.surface.drawing_frames():
            answer = QtWidgets.QMessageBox.question(
                self, 'Import notes',
                'Replace existing notes?\n\nChoose No to merge imported strokes '
                'with the current notes.',
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No |
                QtWidgets.QMessageBox.Cancel,
                QtWidgets.QMessageBox.No)
            if answer == QtWidgets.QMessageBox.Cancel:
                return
            replace = answer == QtWidgets.QMessageBox.Yes
        try:
            self._install_notes_payload(payload, replace=replace)
        except (TypeError, ValueError, KeyError, PermissionError) as exc:
            QtWidgets.QMessageBox.critical(self, 'Import notes failed', str(exc))
            return
        self.status_lbl.setText(
            'Imported {} annotation key{}.'.format(
                len(drawings), '' if len(drawings) == 1 else 's'))

    def _set_muted(self, muted):
        self.player.set_muted(muted)
        self.mute_btn.setIcon(self._icon('muted' if muted else 'volume'))
        self.mute_btn.setToolTip(
            '{} · Click for volume · Double-click to {}'.format(
                'Muted' if muted else 'Audio on',
                'unmute' if muted else 'mute'))
        self.settings.set('playback/muted', bool(muted))

    def _toggle_audio_mute(self):
        self._set_muted(not self.player.muted)

    def _show_volume_popup(self, *args):
        size = self.volume_menu.sizeHint()
        anchor = self.mute_btn.mapToGlobal(QtCore.QPoint(
            (self.mute_btn.width() - size.width()) // 2,
            -size.height()))
        self.volume_menu.popup(anchor)

    def _current_screen(self):
        """The QScreen the player currently sits on (not always the primary)."""
        gui = QtGui.QGuiApplication
        try:
            center = self.mapToGlobal(self.rect().center())
            screen = gui.screenAt(center)
            if screen is not None:
                return screen
        except Exception:
            pass
        try:
            screen = self.window().screen()
            if screen is not None:
                return screen
        except Exception:
            pass
        return gui.primaryScreen()

    def _toggle_fullscreen(self, enabled):
        # Fullscreen the player's own top-level window on whichever monitor it is
        # on, rather than letting Qt default to the primary display.
        window = self.window() or self
        if enabled:
            self._pre_fullscreen_geometry = window.geometry()
            screen = self._current_screen()
            if screen is not None:
                # Moving the window onto the target screen first makes Qt choose
                # that screen for fullscreen.
                window.setGeometry(screen.geometry())
            window.showFullScreen()
        else:
            window.showNormal()
            geometry = getattr(self, '_pre_fullscreen_geometry', None)
            if geometry is not None:
                window.setGeometry(geometry)
                self._pre_fullscreen_geometry = None

    def _show_playlist(self):
        """Reveal the Playlist tool in the Properties sidebar."""
        if self.playlist_panel is not None and self.info is not None:
            self.playlist_panel.set_active_path(self.info.path)
        self.act_side.setChecked(True)
        self._show_tool('playlist')

    def _queue_playlist_paths(self, paths):
        """Add paths (e.g. a ShotGrid shot's versions) to the Playlist and show it."""
        if not paths or self.playlist_panel is None:
            return
        self.playlist_panel.add_paths(paths)
        self._show_playlist()

    def _composition_source_ids(self, paths, mode):
        from .comparison_identity import resolve_comparison_ids
        return resolve_comparison_ids(
            paths, mode, self.playlist_panel, self.session_controller)

    def _on_composition_changed(self, paths, mode):
        """Apply the playlist's composition live (no Compose button).

        ``paths`` are the effective clips (the selection, or all when nothing is
        selected). One clip plays normally; two or more compose per ``mode``.
        A sequence always spans the full ordered playlist.
        """
        if self._applying_composition:
            return
        mode = composition_mod.validate_mode(mode)
        if (mode == composition_mod.SEQUENCE and self.playlist_panel is not None
                and self.playlist_panel.paths()):
            paths = self.playlist_panel.paths()
        paths = [p for p in (paths or []) if p]
        if not paths:
            return
        member_ids = self._composition_source_ids(paths, mode)
        cache = self.player.cache
        if (self._composition is not None and isinstance(cache, CompositeCache) and
                [member.source_id for member in self._composition.members] == member_ids
                and cache.can_switch(mode)):
            # Switching comparison modes keeps member decoders and caches warm.
            cache.set_kind(mode, self.playlist_panel.comparison_parameters())
            self.player.seek(self.player.current_frame)
            self.session_controller.set_view(comparison_mode=mode)
            self._schedule_scene_state_save()
            return
        self._capture_current_review()
        self._applying_composition = True
        try:
            if len(paths) == 1:
                self._compose_single(paths[0])
            else:
                self._compose(paths, mode)
        finally:
            self._applying_composition = False

    def _probe_all(self, paths, mode=None):
        infos = []
        identities = self._composition_source_ids(
            paths, mode or (self.playlist_panel.composition_mode()
                            if self.playlist_panel is not None else
                            composition_mod.SEQUENCE))
        for path, source_id in zip(paths, identities):
            try:
                info = self._probe_source_media(path)
                source = self.session_controller.session.source(source_id)
                if info.is_sequence and source is not None:
                    if (info.declared_frames is None and
                            source.timing.get('declared_frames') is not None):
                        info = info.with_authored_timeline(
                            source.timing['declared_frames'])
                    policy = (source.review or {}).get('missing_frame_policy', 'skip')
                    info = info.with_missing_policy(policy)
                if source is not None:
                    info.source_id = source.id
                infos.append(info)
            except Exception as exc:
                self.status_lbl.setText('Could not probe {}: {}'.format(
                    os.path.basename(path), exc))
                return None
        return infos

    def _compose_single(self, path):
        """Play one clip normally (no composition)."""
        was_composite = self._composition is not None
        current = getattr(self.info, 'path', None)
        identities = self._composition_source_ids(
            [path], self.playlist_panel.composition_mode()
            if self.playlist_panel is not None else composition_mod.SEQUENCE)
        target_id = identities[0] if identities else None
        self._clear_composition()
        if (not was_composite and current and
                os.path.normpath(current) == os.path.normpath(path) and
                (self.session_controller.current is None or
                 self.session_controller.current.id == target_id)):
            return   # already showing exactly this single clip
        info = self._probe_all([path], self.playlist_panel.composition_mode()
                               if self.playlist_panel is not None else None)
        if info:
            self._load(info[0])

    def _compose_sequence(self, paths):
        self._compose(paths, composition_mod.SEQUENCE)

    def _compose_multi(self, paths, mode):
        self._compose(paths, mode)

    def _compose(self, paths, mode):
        """Play several clips as one timeline (Sequence) or compared (others)."""
        infos = self._probe_all(paths, mode)
        if not infos:
            return
        member_ids = self._composition_source_ids(paths, mode)
        members = [composition_mod.CompositionMember(
            source_id, info.frame_count, os.path.basename(path))
            for source_id, path, info in zip(member_ids, paths, infos)]
        self._composition = composition_mod.Composition(mode, members)
        parameters = (self.playlist_panel.comparison_parameters()
                      if self.playlist_panel is not None else {})
        self._composition.parameters.update(parameters)
        first = infos[0]
        fps = float(first.fps)
        settings = self.player.cache_policy
        source = CompositeCache(
            self.ffmpeg, infos, self._composition, fps, first.width, first.height,
            parameters=parameters, budget_mb=settings.cache_mb,
            decode_width=settings.decode_width, mode=settings.cache_mode,
            files_for=display_files)
        total = source.frame_count
        # The window builds its per-clip UI state from a placeholder; the
        # player is then driven by the composite source.
        placeholder = ffmpegtools.MediaInfo(
            first.path, first.width, first.height, fps, total,
            sequence_files=first.sequence_files,
            frame_numbers=list(range(total)))
        previous_build = self._applying_composition
        self._applying_composition = True
        try:
            self._load(placeholder)
        finally:
            self._applying_composition = previous_build
        self.player.load_frames_source(source, fps, total, first.width,
                                       first.height, info=placeholder)
        self.player.set_loop_mode(self._current_loop_mode())
        self._apply_view_geometry(first)
        if mode == composition_mod.SEQUENCE:
            self.timeline.set_segments(
                [seg.to_tuple() for seg in self._composition.segments()])
            self.status_lbl.setText(
                'Sequence: {} clips concatenated ({} frames). Up/Down jump to '
                'the next/previous clip.'.format(len(members), total))
        else:
            self.timeline.clear_segments()
            label = {composition_mod.GRID: 'Grid',
                     composition_mod.DIFFERENCE: 'Difference',
                     composition_mod.INVERTED_DIFFERENCE:
                         'Inverted difference'}.get(mode, mode)
            self.status_lbl.setText('{}: compositing {} clips ({} frames).'.format(
                label, len(infos), total))

    def _clear_composition(self):
        self._composition = None
        self.timeline.clear_segments()

    def _focus_clip(self, direction):
        """Up/Down: focus the next/previous clip of a sequence composition.

        With no active sequence composition this preserves the original
        behavior: Up jumps to the In point, Down to the Out point.
        """
        comp = self._composition
        if comp is None or comp.mode != composition_mod.SEQUENCE or not comp.is_active():
            self._scrub(self.player.in_frame if direction > 0
                        else self.player.out_frame)
            return
        frame = self.player.current_frame
        start, end = (comp.next_clip_range(frame) if direction > 0
                      else comp.prev_clip_range(frame))
        self._set_marked_range(start, end)
        self._scrub(start)

    def _on_picture_for_lanes(self, _frame):
        if self._needs_open_lanes and not self._lane_timer.isActive():
            self._lane_timer.start()

    def _start_open_lanes(self):
        if self._closed or self.info is None or not self._needs_open_lanes:
            return
        self._needs_open_lanes = False
        if self.act_thumbs.isChecked() and not self._thumbs_ready:
            self._request_thumbnails()
        if self.act_wave.isChecked() and not self._waveform_ready:
            self._request_waveform()

    def _toggle_thumbnails(self, visible):
        self.timeline.set_thumbnails_visible(visible)
        if not visible and self.thumb_job.is_running():
            self.thumb_job.cancel()
            self.timeline.clear_thumbnails()
            self._thumbs_ready = False
            self._task_end('thumbs')
        elif visible and self.info is not None and not self._thumbs_ready:
            self._request_thumbnails()

    def _toggle_waveform(self, visible):
        self.timeline.set_waveform_visible(visible)
        if not visible and self.waveform_job.is_running():
            self.waveform_job.cancel()
            self.timeline.clear_waveform()
            self._waveform_ready = False
            self._task_end('waveform')
        elif visible and self.info is not None and not self._waveform_ready:
            self._request_waveform()

    def _request_thumbnails(self):
        self._thumbs_ready = True
        aspect = self.info.width / float(max(1, self.info.height))
        cell = max(16, THUMB_LANE_H * aspect)
        inner = max(1, self.timeline.width() - 16)
        count = int(utils.clamp(inner / cell, 6, 16))
        count = min(count, self.info.frame_count)
        # begin_thumbnails is driven by the job's `started` signal.
        self.thumb_job.request(self.info, count, THUMB_LANE_H)

    def _request_waveform(self):
        self._waveform_ready = True
        if self.info.is_sequence or self._composition is not None:
            self.timeline.set_waveform([])
            self.timeline.setToolTip('No verified sequence/composite soundtrack; '
                                    'waveform deliberately omitted.')
            return
        path = self.info.path
        if not path or not os.path.isfile(path) or not self.info.has_audio:
            self.timeline.set_waveform([])
            self.timeline.setToolTip('This media has no audio.')
            return
        self.timeline.setToolTip('')
        # A waveform cache hit may emit `ready` synchronously. Register the
        # busy task first, otherwise its completion races and leaves a spinner.
        self._task_begin('waveform', 'Audio waveform', determinate=False)
        try:
            self.waveform_job.request(path, self.info.duration)
        except (ValueError, TypeError, OSError) as exc:
            self._task_end('waveform')
            self._waveform_ready = False
            self.timeline.set_waveform([])
            self.status_lbl.setText('Audio waveform unavailable: {}'.format(exc))
            return

    # --------------------------------------------------------------- crop
    def _refresh_crop_readout(self, crop):
        info = self.info
        editable = info is not None and self._export_job is None
        for field in self._crop_fields:
            field.setEnabled(editable)
        if info is None:
            self.crop_lbl.setText('Open a shot to set a crop.')
            self.apply_crop_btn.setEnabled(False)
            self.clear_crop_btn.setEnabled(False)
            self.crop_help.hide()
            return
        self.apply_crop_btn.setEnabled(editable)
        self.clear_crop_btn.setEnabled(editable and crop is not None)
        self.crop_help.setVisible(crop is None)
        x, y, w, h = crop or (0, 0, info.width, info.height)
        self.crop_lbl.setText(('Crop' if crop else 'Full frame') + ' · {} × {} px'.format(w, h))
        maxima = (max(0, info.width - 2), max(0, info.height - 2), info.width, info.height)
        for spin, value, maximum in zip(self._crop_fields, (x, y, w, h), maxima):
            spin.setMaximum(maximum)
            spin.setValue(value)

    def _apply_crop_fields(self):
        if self.info is None or self._export_job is not None:
            return
        x, y, w, h = [field.value() for field in self._crop_fields]
        self.player.pause()
        self.surface.set_crop((x, y, min(w, self.info.width - x),
                              min(h, self.info.height - y)))
        self._refresh_crop_readout(self.surface.crop())

    def _finish_crop_drag(self):
        source = self.session_controller.current
        pending, self._pending_crop_track = self._pending_crop_track, None
        if pending is not None and source is not None and source.id == pending:
            self._persist_tracking_record()

    def _on_crop_changed(self, rect):
        # A real artist crop edit wins over any still-pending deferred scene /
        # review restore, even if it is the SAME logical Source and image.
        # Silent set_crop(..., notify=False) during restore does not increment.
        if not self._applying_tracked:
            self._crop_edit_generation += 1
        if self._stabilization_plan is not None and not self._applying_tracked:
            self._set_stabilization_preview(False)
        crop = self.surface.crop()
        if not (self._applying_tracked and self.player.playing):
            self._refresh_crop_readout(crop)
        if crop is None:
            self._pending_crop_track = None
            self._refresh_artist_tracking_points()
            if self.tracking_enabled and not self._applying_tracked:
                self._clear_tracking()
            return
        x, y, w, h = crop
        if not self._applying_tracked:
            self.out_w_le.setText(str(w))
            self.out_h_le.setText(str(h))
            if self.tracking_enabled:
                center = self._nearest_center(self.player.current_frame)
                if center:
                    self.tracking_size = (w, h)
                    self.tracking_offset = QtCore.QPointF(
                        x + w / 2.0 - center[0], y + h / 2.0 - center[1])
                    self._update_tracking_overlay()
                    if self.surface._drag is not None:
                        source = self.session_controller.current
                        self._pending_crop_track = source.id if source is not None else None
                    else:
                        self._persist_tracking_record()

        if not self._applying_tracked:
            self._refresh_artist_tracking_points()

    def _on_flip_changed(self, *args):
        horizontal = self.act_flip_h.isChecked()
        vertical = self.act_flip_v.isChecked()
        changed_h = horizontal != getattr(self, '_current_flip_h', False)
        changed_v = vertical != getattr(self, '_current_flip_v', False)
        if (changed_h or changed_v) and self._stabilization_plan is not None:
            self._set_stabilization_preview(False)
        # An in-flight optical flow job captured the previous flip flags.
        # Letting its result arrive afterward would put the crop into the
        # previous coordinate system (and could overwrite an edited crop).
        if (changed_h or changed_v) and self._tracking_job is not None:
            self._cancel_tracking_job()
            self.track_btn.setEnabled(self.info is not None and self._tracking_available)
            self.tracking_mode.setEnabled(self._tracking_available)
            self.tracking_lbl.setText('Tracking cancelled after flip')
        self._applying_tracked = True
        try:
            self.surface.set_flip(horizontal, vertical)
        finally:
            self._applying_tracked = False
        self._current_flip_h, self._current_flip_v = horizontal, vertical
        if changed_h or changed_v:
            self._reset_undo()
        if self.tracking_enabled:
            # Tracking is expressed in *display* space. Flipping the viewer
            # mirrors the stored points rather than invalidating the track.
            width = self.info.width if self.info is not None else 0
            height = self.info.height if self.info is not None else 0
            if changed_h or changed_v:
                self.tracked_centers = {
                    key: (width - cx if changed_h else cx,
                          height - cy if changed_v else cy)
                    for key, (cx, cy) in self.tracked_centers.items()}
                self.tracked_quads = {
                    # Preserve the corner orientation after mirroring. Merely
                    # mirroring each point (without permuting it) silently
                    # unflips a perspective-warped export.
                    key: [(width - quad[i][0] if changed_h else quad[i][0],
                           height - quad[i][1] if changed_v else quad[i][1])
                          for i in ((2, 3, 0, 1) if changed_h and changed_v else
                                    (1, 0, 3, 2) if changed_h else
                                    (3, 2, 1, 0) if changed_v else
                                    (0, 1, 2, 3))]
                    for key, quad in self.tracked_quads.items()}
                if changed_h:
                    self.tracking_offset.setX(-self.tracking_offset.x())
                if changed_v:
                    self.tracking_offset.setY(-self.tracking_offset.y())
                self._apply_tracked_crop()
                self._persist_tracking_record()

        self._refresh_artist_tracking_points()

    # ----------------------------------------------------------- tracking
    def _apply_stabilization_frame(self, dense_frame):
        """View-only camera movement; the native image/annotations stay bound."""
        plan = self._stabilization_plan
        if plan is None or self.info is None:
            return
        # A late seek/reload signal from an old decoder cannot move the NEW
        # Source's scene with a stale camera transform. FrameMapping clamps
        # out-of-range dense indices, so check the range BEFORE mapping.
        current = self.session_controller.current
        if (current is None or current.id != plan.source_id or
                type(dense_frame) is not int or
                not 0 <= dense_frame < self.info.frame_count):
            self.surface.set_stabilization_offset(None)
            self._stabilization_plan = None
            self.stabilize_view_cb.blockSignals(True)
            self.stabilize_view_cb.setChecked(False)
            self.stabilize_view_cb.blockSignals(False)
            return
        label = self.info.frame_mapping().display_to_source(dense_frame)
        if label not in plan.source_frames:
            # A tracked range never licenses an approximation outside it.
            self.surface.set_stabilization_offset(None)
            return
        self.surface.set_stabilization_offset(plan.offset(label))

    def _set_stabilization_preview(self, enabled, persist=True):
        """Enable only source-verified translation preview, fail without edits."""
        enabled = bool(enabled)
        if enabled:
            source = self.session_controller.current
            if (source is None or self.info is None or
                    self._composition is not None or
                    not self.tracking_enabled or not self.tracked_centers):
                reason = 'A single Source and a completed tracking pass are required.'
                plan = None
            else:
                from ..viewer.stabilization import StabilizationPreview
                mapping = self.info.frame_mapping()
                labels = [mapping.display_to_source(index)
                          for index in sorted(self.tracked_centers)]
                saved = source.review.get('stabilization_preview')
                anchor = ((saved or {}).get('anchor_source_frame')
                          if isinstance(saved, dict) else None)
                try:
                    plan = StabilizationPreview.from_tracking(
                        source.review.get('tracking_v1'), self.info, source.id,
                        labels, enabled=True,
                        flip_h=self.act_flip_h.isChecked(),
                        flip_v=self.act_flip_v.isChecked(),
                        pixel_aspect=self.surface.image_geometry().pixel_aspect,
                        rotation=self.surface.image_geometry().rotation,
                        anchor_source_frame=anchor)
                except (TypeError, ValueError, KeyError) as exc:
                    reason = str(exc)
                    plan = None
            if plan is None:
                # Restore checkbox to the last real accepted state without
                # changing review, stopping playback or generating autosave.
                self.stabilize_view_cb.blockSignals(True)
                self.stabilize_view_cb.setChecked(False)
                self.stabilize_view_cb.blockSignals(False)
                self.status_lbl.setText('Stabilization preview refused: {}'.format(reason))
                return False
            if self._stabilization_plan is not None and \
                    self._stabilization_plan.source_frames == plan.source_frames:
                return False
            self._stabilization_plan = plan
            self.stabilize_view_cb.blockSignals(True)
            self.stabilize_view_cb.setChecked(True)
            self.stabilize_view_cb.blockSignals(False)
            self._apply_stabilization_frame(self.player.current_frame)
            self.status_lbl.setText(
                'Stabilization preview active for {} verified source frames; '
                'native plate/annotations move together. Not baked into export.'
                .format(len(plan.source_frames)))
            state = {'enabled': True,
                     'anchor_source_frame': plan.anchor_source_frame}
        else:
            was_active = self._stabilization_plan is not None
            self._stabilization_plan = None
            self.surface.set_stabilization_offset(None)
            self.stabilize_view_cb.blockSignals(True)
            self.stabilize_view_cb.setChecked(False)
            self.stabilize_view_cb.blockSignals(False)
            if not was_active:
                return False
            state = None
        if persist and self.session_controller.current is not None and \
                self._composition is None:
            if self.session_controller.update_review(
                    {'stabilization_preview': state}):
                self._schedule_scene_state_save()
        return True

    def _persist_tracking_record(self):
        """Only an actual authored track/edit changes portable Source state."""
        source = self.session_controller.current
        if (source is None or self.info is None or not self.tracking_enabled or
                self._restoring_review or self._applying_composition or
                self._applying_tracked):
            return False
        from .tracking_state import freeze_tracking
        try:
            record = freeze_tracking(
                self.info, source.id, self.tracked_centers, self.tracked_quads,
                self.tracking_size, self.tracking_base_size,
                (self.tracking_offset.x(), self.tracking_offset.y()),
                self.tracking_mode.currentData(),
                self.act_flip_h.isChecked(), self.act_flip_v.isChecked(),
                quality=self.tracked_quality)
        except (ValueError, TypeError, KeyError) as exc:
            self.status_lbl.setText('Tracking not saved: {}'.format(exc))
            return False
        changed = self.session_controller.update_review(
            {'tracking_v1': record}, source_id=source.id)
        if changed:
            self._schedule_scene_state_save()
        return changed

    def _restore_tracking_record(self, source_id, record):
        """Rebind persisted keys only to exact present signed source frames."""
        if self.info is None or self.session_controller.current is None or \
                self.session_controller.current.id != source_id:
            return False
        from .tracking_state import restore_tracking
        try:
            data = restore_tracking(
                self.info, source_id, record,
                self.act_flip_h.isChecked(), self.act_flip_v.isChecked())
        except (ValueError, TypeError, KeyError) as exc:
            self.tracking_lbl.setText('Saved track unavailable')
            self.tracking_lbl.setToolTip(str(exc))
            return False
        old = self.tracking_mode.blockSignals(True)
        try:
            index = self.tracking_mode.findData(data['mode'])
            if index < 0:
                return False
            self.tracking_mode.setCurrentIndex(index)
        finally:
            self.tracking_mode.blockSignals(old)
        self.tracked_centers = data['centers']
        self.tracked_quads = data['quads']
        self.tracked_quality = data.get('quality', {})
        # Old and restored tracks contain motion, not per-run diagnostic pixels.
        self.tracked_feature_points = {}
        self._update_tracking_feature_points()
        self.tracking_size = data['crop_size']
        self.tracking_base_size = data['base_size']
        self.tracking_offset = QtCore.QPointF(*data['offset'])
        self.tracking_enabled = True
        self.tracking_lbl.setToolTip('Source-frame mapped; no nearest-frame guessing.')
        self.tracking_lbl.setText('{} saved source-frame tracks'.format(
            len(data['centers'])))
        self._apply_tracked_crop()
        self._refresh_tracking_quality()
        return True

    def _cancel_tracking_job(self):
        job = self._tracking_job
        self._tracking_job = None
        self._pending_tracking_quality = None
        if job is None:
            return
        try:
            if job.isRunning():
                job.requestInterruption()
                if hasattr(job, 'stop_now'):
                    job.stop_now()
        except RuntimeError:
            pass  # Already deleted by Qt's finished/deleteLater lifecycle.
        for signal in (job.progress, job.result, job.error,
                       getattr(job, 'quality_ready', None)):
            if signal is None:
                continue
            try:
                signal.disconnect()
            except (RuntimeError, TypeError):
                pass
        self._task_end('track')
        if not self._closed:
            self._set_tracking_running(False)
            self._refresh_artist_tracking_points()

    def _set_tracking_running(self, running):
        self.track_btn.setText('Cancel Tracking' if running else 'Track Forward')
        self.track_btn.setEnabled(self.info is not None and self._tracking_available)
        self.tracking_mode.setEnabled(self._tracking_available and not running)

    def _track_or_cancel(self):
        if self._tracking_job is None:
            self._track_forward()
        else:
            self._cancel_tracking_job()
            self.tracking_lbl.setText('Tracking cancelled')
            self.status_lbl.setText('Tracking cancelled. Previous track kept.'
                                    if self.tracking_enabled else 'Tracking cancelled.')

    def _clear_tracking(self, update=True):
        if self._stabilization_plan is not None:
            self._set_stabilization_preview(False, persist=update)
        was_tracked = bool(self.tracking_enabled)
        source = self.session_controller.current
        had_saved_track = bool(source is not None and
                               source.review.get('tracking_v1'))
        if update:
            self._cancel_tracking_job()
            if not self._closed:
                self.track_btn.setEnabled(self.info is not None and self._tracking_available)
                self.tracking_mode.setEnabled(self._tracking_available)
        self.tracking_enabled = False
        self.tracked_centers = {}
        self.tracked_quads = {}
        self.tracked_quality = {}
        self.tracked_feature_points = {}
        self._update_tracking_feature_points()
        self.tracking_size = None
        self.tracking_base_size = None
        self.tracking_offset = QtCore.QPointF()
        if self.tracking_lbl is not None:
            self.tracking_lbl.setText('No tracking')
        if hasattr(self.surface, 'set_tracked_quad'):
            self.surface.set_tracked_quad(None)
        self.surface.set_anchor_tracked(False)
        if update and (was_tracked or had_saved_track) and \
                not self._restoring_review and not self._applying_composition and \
                source is not None:
            if self.session_controller.update_review({'tracking_v1': None}):
                self._schedule_scene_state_save()

    def _nearest_center(self, index):
        if index in self.tracked_centers:
            return self.tracked_centers[index]
        if not self.tracked_centers:
            return None
        keys = sorted(self.tracked_centers)
        pos = bisect.bisect_left(keys, int(index))
        if pos == 0:
            key = keys[0]
        elif pos == len(keys):
            key = keys[-1]
        else:
            before, after = keys[pos - 1], keys[pos]
            key = before if index - before <= after - index else after
        return self.tracked_centers[key]

    def _nearest_quad(self, index):
        if index in self.tracked_quads:
            return self.tracked_quads[index]
        if not self.tracked_quads:
            return None
        key = min(self.tracked_quads, key=lambda number: abs(number - index))
        return self.tracked_quads[key]

    def _transformed_quad(self, index):
        """The tracked quad with the user's later crop move/resize applied."""
        quad = self._nearest_quad(index)
        if not quad:
            return None
        center = self._nearest_center(index)
        if center is None:
            return None
        base_w, base_h = self.tracking_base_size or self.tracking_size or (1, 1)
        w, h = self.tracking_size or (base_w, base_h)
        sx = w / float(max(1, base_w))
        sy = h / float(max(1, base_h))
        return [(center[0] + (x - center[0]) * sx + self.tracking_offset.x(),
                 center[1] + (y - center[1]) * sy + self.tracking_offset.y())
                for x, y in quad]

    def _update_tracking_overlay(self):
        self._update_tracking_feature_points()
        if not hasattr(self.surface, 'set_tracked_quad'):
            return
        if self.tracking_enabled and self.tracking_mode.currentData() != 1:
            self.surface.set_tracked_quad(
                self._transformed_quad(self.player.current_frame))
        else:
            self.surface.set_tracked_quad(None)

    def _update_tracking_feature_points(self, _checked=None):
        toggle = getattr(self, 'show_track_points_cb', None)
        sink = getattr(self.surface, 'set_tracking_feature_points', None)
        if toggle is None or sink is None:
            return
        frame = self.player.current_frame
        measurement = self.tracked_quality.get(frame, {})
        observation = (self.tracked_feature_points.get(frame)
                       if self.tracking_enabled and toggle.isChecked()
                       and measurement.get('status') in ('tracked', 'reference')
                       and not measurement.get('lost') else None)
        if observation is None:
            if self._track_point_overlay_key is not None:
                self._track_point_overlay_key = None
                sink()
            return
        reference, points = observation
        h, v = self._track_point_flips
        mirror_h = h != getattr(self, '_current_flip_h', False)
        mirror_v = v != getattr(self, '_current_flip_v', False)
        key = frame, id(points), mirror_h, mirror_v
        if key == self._track_point_overlay_key:
            return
        self._track_point_overlay_key = key
        sink(points, reference, mirror_h, mirror_v)

    def _refresh_tracking_quality(self):
        """Show real per-frame tracking health, distinguishing held lost keys."""
        if (self._tracking_job is not None or not self.tracking_enabled
                or not self.tracked_quality):
            return
        frame = self.player.current_frame
        reading = self.tracked_quality.get(frame)
        if reading is None:
            return
        original = (self.info.frame_mapping().display_to_source(frame)
                    if self.info is not None else frame)
        if reading.get('lost'):
            label = 'Tracking lost · holding last position\nSource {}'.format(original)
        elif reading.get('status') == 'manual':
            label = 'Manual track correction · source {}'.format(original)
        elif reading.get('status') == 'reference':
            label = 'Track reference · source {} · no motion measured'.format(original)
        else:
            confidence = reading.get('confidence')
            label = 'Tracked · {}\nSource {}'.format(
                '{:.0%} confidence'.format(confidence) if confidence is not None
                else 'confidence unavailable', original)
        self.tracking_lbl.setText(label)
        if not self.player.playing:
            self.tracking_lbl.setToolTip(
                'Optical-flow measurements, not estimated accuracy/probability:\n' +
                json.dumps(reading, sort_keys=True, indent=2, default=str))

    def _apply_tracking_revision(self, source_id, saved):
        """Undo one explicit correction without crossing logical Source IDs."""
        source = self.session_controller.current
        if source is None or source.id != source_id or self.info is None:
            return
        self._clear_tracking(update=False)
        changed = self.session_controller.update_review(
            {'tracking_v1': copy.deepcopy(saved)}, source_id=source_id)
        if saved:
            self._restore_tracking_record(source_id, saved)
        if changed:
            self._schedule_scene_state_save()

    def _correct_current_track_frame(self):
        """Bake a manual translation key; do not interpolate unknown motion."""
        if not self.tracking_enabled or self.info is None:
            return
        source = self.session_controller.current
        frame = self.player.current_frame
        if (source is None or self.tracking_mode.currentData() != 1 or
                frame not in self.tracked_centers or
                frame not in self.tracked_quads or
                frame not in self.tracked_quality):
            self.status_lbl.setText(
                'Manual correction requires a measured translation track '
                'at the current source frame.')
            return
        delta = (float(self.tracking_offset.x()),
                 float(self.tracking_offset.y()))
        if max(abs(delta[0]), abs(delta[1])) < 1e-8:
            self.status_lbl.setText(
                'Move the tracked crop first to define a manual correction.')
            return
        if self._stabilization_plan is not None:
            self._set_stabilization_preview(False)
        before = copy.deepcopy(source.review.get('tracking_v1'))
        if not before:
            self.status_lbl.setText('Save the track before correcting a key.')
            return
        previous_centers = copy.deepcopy(self.tracked_centers)
        previous_quads = copy.deepcopy(self.tracked_quads)
        previous_quality = copy.deepcopy(self.tracked_quality)
        old_offset = QtCore.QPointF(self.tracking_offset)
        self.tracked_centers[frame] = (
            previous_centers[frame][0] + delta[0],
            previous_centers[frame][1] + delta[1])
        self.tracked_quads[frame] = [
            (x + delta[0], y + delta[1])
            for x, y in previous_quads[frame]]
        self.tracking_offset = QtCore.QPointF()
        reading = dict(self.tracked_quality[frame])
        reading.update(status='manual', lost=False, confidence=None)
        self.tracked_quality[frame] = reading
        if not self._persist_tracking_record():
            self.tracked_centers = previous_centers
            self.tracked_quads = previous_quads
            self.tracked_quality = previous_quality
            self.tracking_offset = old_offset
            self._apply_tracked_crop()
            self.status_lbl.setText('Manual correction not accepted; track unchanged.')
            return
        after = copy.deepcopy(source.review['tracking_v1'])
        self._undo.push(
            lambda sid=source.id, state=before:
                self._apply_tracking_revision(sid, state),
            lambda sid=source.id, state=after:
                self._apply_tracking_revision(sid, state))
        self._apply_tracked_crop()
        self._refresh_tracking_quality()
        self.status_lbl.setText(
            'Manual correction set for source frame {} only; other '
            'frames remain unmodified.'.format(
                self.info.frame_mapping().display_to_source(frame)))

    def _apply_tracked_crop(self):
        fallback = self.surface.crop()
        if fallback is None:
            self._update_tracking_feature_points()
            return
        center = self._nearest_center(self.player.current_frame)
        if center is None:
            self._update_tracking_feature_points()
            return
        w, h = self.tracking_size or (fallback[2], fallback[3])
        quad = (self._transformed_quad(self.player.current_frame)
                if self.tracking_mode.currentData() != 1 else None)
        if quad:
            cx = (min(p[0] for p in quad) + max(p[0] for p in quad)) / 2.0
            cy = (min(p[1] for p in quad) + max(p[1] for p in quad)) / 2.0
            w = int(utils.clamp(round(max(p[0] for p in quad) -
                                        min(p[0] for p in quad)), 2, self.info.width))
            h = int(utils.clamp(round(max(p[1] for p in quad) -
                                        min(p[1] for p in quad)), 2, self.info.height))
        else:
            cx = center[0] + self.tracking_offset.x()
            cy = center[1] + self.tracking_offset.y()
        x = int(utils.clamp(round(cx - w / 2.0), 0, self.info.width - w))
        y = int(utils.clamp(round(cy - h / 2.0), 0, self.info.height - h))
        self._applying_tracked = True
        try:
            self.surface.set_crop((x, y, w, h), follow_anchor=True)
        finally:
            self._applying_tracked = False
        self._update_tracking_overlay()

    def _artist_tracking_mode(self):
        return int(self.tracking_mode.currentData() or 1)

    def _artist_flip(self, points, flips=None):
        if flips is None:
            flips = self.act_flip_h.isChecked(), self.act_flip_v.isChecked()
        h, v = flips
        return tuple((self.info.width - 1 - float(x) if h else float(x),
                      self.info.height - 1 - float(y) if v else float(y)) for x, y in points)

    def _default_artist_points(self, mode):
        fractions = {1: ((.5, .5),), 2: ((.25, .5), (.75, .5)),
                     3: ((.24, .24), (.76, .24), (.5, .76)),
                     4: ((.24, .24), (.76, .24), (.76, .76), (.24, .76))}
        x, y, w, h = self.surface.crop() or (0, 0, self.info.width, self.info.height)
        return tuple((min(self.info.width - 1, x + fx * max(0, w - 1)),
                      min(self.info.height - 1, y + fy * max(0, h - 1)))
                     for fx, fy in fractions[mode])

    def _current_artist_points(self):
        mode = self._artist_tracking_mode()
        frame = self.player.current_frame
        layout = self._artist_seed_layouts.get(mode)
        if layout is not None and layout[0] == frame:
            return self._artist_flip(layout[1])
        if self.tracking_enabled and self._artist_track_result_mode == mode:
            observation = self.tracked_feature_points.get(frame)
            reading = self.tracked_quality.get(frame, {})
            if observation is not None and reading.get('status') in ('tracked', 'reference'):
                points = observation[1]
                if len(points) == mode:
                    return self._artist_flip(self._artist_flip(points, self._track_point_flips))
        if layout is not None:
            return self._artist_flip(layout[1])
        return self._default_artist_points(mode)

    def _refresh_artist_tracking_points(self, _frame=None):
        if not hasattr(self, 'artist_points_cb') or not hasattr(self, 'player'):
            return
        show = (self.info is not None and self._tracking_available
                and self.artist_points_cb.isChecked()
                and self.side.isVisible() and self.tool_stack.currentWidget()
                is self._tool_pages.get('track')
                and self._tracking_job is None and not self.player.playing
                and self.player._presented == self.player.current_frame)
        self.reset_artist_points_btn.setEnabled(show)
        self.surface.set_artist_track_points(self._current_artist_points() if show else ())

    def _update_tracking_input(self, _checked=None):
        automatic = not self.artist_points_cb.isChecked()
        self.reference_point_cb.setEnabled(automatic and self._tracking_available)
        self.surface.set_anchor_enabled(automatic and self._tracking_available
                                        and self.reference_point_cb.isChecked())
        self._refresh_artist_tracking_points()

    def _store_artist_tracking_points(self, points):
        if self.info is None or len(points) != self._artist_tracking_mode():
            return
        self._artist_seed_layouts[self._artist_tracking_mode()] = (
            self.player.current_frame, self._artist_flip(points))
        self.status_lbl.setText('Point placed. Run Track Forward to use this layout.')

    def _reset_artist_tracking_points(self):
        if self.info is None:
            return
        self._store_artist_tracking_points(self._default_artist_points(self._artist_tracking_mode()))
        self._refresh_artist_tracking_points()

    def _tracking_mode_changed(self, _index):
        if self.tracking_enabled:
            self._clear_tracking()
        self._refresh_artist_tracking_points()

    def _verify_tracking(self):
        if not self._tracking_available:
            return False
        from ..viewer import tracking
        if tracking.HAVE_CV2:
            return True
        self._tracking_available = False
        self.tracking_unavailable_hint.show()
        self.track_btn.setEnabled(False)
        self.clear_track_btn.setEnabled(False)
        self.tracking_mode.setEnabled(False)
        self.reference_point_cb.setEnabled(False)
        self.artist_points_cb.setEnabled(False)
        self.reset_artist_points_btn.setEnabled(False)
        self._refresh_artist_tracking_points()
        self.show_track_points_cb.setEnabled(False)
        self.tracking_lbl.setText('Tracking unavailable')
        return False

    def _track_forward(self):
        crop = self.surface.crop()
        if self.info is None or crop is None:
            self.tracking_lbl.setText('Open a shot and draw a crop before tracking.')
            return
        if not self._verify_tracking():
            return
        from ..viewer.tracking import TrackingJob
        start, end = self.player.current_frame, self.player.out_frame
        if end <= start:
            self.tracking_lbl.setText('Move the playhead before the out point to track forward.')
            return
        if self.artist_points_cb.isChecked() and self.player._presented != start:
            self.tracking_lbl.setText('Waiting for the exact frame. Try again when it appears.')
            return
        # Validate the new crop/plate range BEFORE pausing playback or
        # cancelling an existing track. Refused requests are no-ops, not
        # navigation mutations, and cannot needlessly disturb an artist.
        job = TrackingJob(
            self.ffmpeg, self.info.path, self.info.sequence_files, self.info.fps,
            start, end, crop, self.act_flip_h.isChecked(), self.act_flip_v.isChecked(),
            QtCore.QCoreApplication.instance(), mode=self.tracking_mode.currentData(),
            frame_size=(self.info.width, self.info.height),
            frame_numbers=(self.info.frame_numbers if self.info.is_sequence else None),
            existing_source_frames=(self.info.sequence_source_frames
                                    if self.info.is_sequence else None),
            reference=(None if self.artist_points_cb.isChecked() else self._reference_region(crop)),
            manual_points=(self._current_artist_points() if self.artist_points_cb.isChecked() else None),
            luma_stream=True)
        try:
            job.validate_range()
        except (OSError, ValueError, IndexError) as exc:
            self.tracking_lbl.setText('Tracking not started: check range or point layout')
            self.status_lbl.setText('Tracking unavailable: {}'.format(exc))
            job.deleteLater()
            return
        if self._stabilization_plan is not None:
            self._set_stabilization_preview(False)
        self.player.pause()
        self._cancel_tracking_job()
        # Keep the last accepted track until its replacement completes. A
        # cancelled reader can finish after this window is gone.
        self._tracking_job = job
        self._refresh_artist_tracking_points()
        job.progress.connect(
            lambda p: (self.tracking_lbl.setText('Tracking… {}%'.format(p)),
                       self._task_update('track', p))
            if self._tracking_job is job and not self._closed else None)
        job.result.connect(
            lambda centers, size, quads: self._on_tracking_result(centers, size, quads)
            if self._tracking_job is job and not self._closed else None)
        if hasattr(job, 'quality_ready'):
            job.quality_ready.connect(
                lambda values: self._on_tracking_quality(job, values))
        job.error.connect(
            lambda m: (self.tracking_lbl.setText('Tracking failed'),
                       self.status_lbl.setText('Tracking failed: ' + html.escape(m)))
            if self._tracking_job is job and not self._closed else None)
        job.finished.connect(
            lambda: self._on_tracking_job_finished(job))
        job.finished.connect(job.deleteLater)
        self._set_tracking_running(True)
        job.start()
        self._task_begin('track', 'Tracking')
        self.status_lbl.setText('Tracking crop…')

    # Reference point (tracking anchor), as in the original VideoCropper:
    # the tracker follows a window around the point and the crop keeps its
    # offset from it, so a big crop can follow a small detail.
    TRACK_WINDOW_MIN = 28
    TRACK_WINDOW_MAX = 220

    def _reference_region(self, crop):
        point = self.surface.anchor_point()
        if point is None or self.info is None:
            return None
        width = int(utils.clamp(crop[2], self.TRACK_WINDOW_MIN, self.TRACK_WINDOW_MAX))
        height = int(utils.clamp(crop[3], self.TRACK_WINDOW_MIN, self.TRACK_WINDOW_MAX))
        width, height = min(width, self.info.width), min(height, self.info.height)
        x = int(utils.clamp(round(point[0] - width / 2.0), 0, self.info.width - width))
        y = int(utils.clamp(round(point[1] - height / 2.0), 0, self.info.height - height))
        return x, y, width, height

    def _set_reference_point_enabled(self, enabled):
        self.surface.set_anchor_enabled(enabled and not self.artist_points_cb.isChecked())
        self.settings.set('tracking/reference_point', bool(enabled))
        if enabled and self.surface.crop() is None:
            self.status_lbl.setText('Draw a crop to place the reference point.')
        elif enabled:
            self.status_lbl.setText('Drag the reference point onto the detail to '
                                    'follow, then Track Forward.')

    def _on_anchor_moved(self, _fraction):
        if self.tracking_enabled:
            self.tracking_lbl.setText('Reference point moved · track again to use it')

    def _on_tracking_job_finished(self, job):
        if self._tracking_job is not job:
            return
        self._tracking_job = None
        self._task_end('track')
        if not self._closed:
            self._set_tracking_running(False)
            self._refresh_artist_tracking_points()
            self._refresh_tracking_quality()

    def _on_tracking_quality(self, job, values):
        if self._tracking_job is not job or self._closed:
            return
        # Signals are queued separately. Keep observations pending until the
        # corresponding geometry is accepted, so Cancel cannot mix tracks.
        self._pending_tracking_quality = values

    def _on_tracking_result(self, centers, crop_size, quads=None):
        if self._closed or self._tracking_job is None:
            return
        self.tracked_centers = centers
        self.tracked_quads = quads or {}
        job = self._tracking_job
        quality = self._pending_tracking_quality
        self._pending_tracking_quality = None
        self.tracked_quality = copy.deepcopy(quality) if isinstance(quality, dict) else {}
        self.tracked_feature_points = getattr(job, 'feature_points_by_frame', {})
        self._artist_track_result_mode = job.mode if getattr(job, 'manual_points', None) is not None else None
        self._track_point_flips = (bool(getattr(job, 'flip_h', False)),
                                   bool(getattr(job, 'flip_v', False)))
        self.tracking_size = crop_size
        self.tracking_base_size = crop_size
        self.tracking_offset = QtCore.QPointF()
        self.tracking_enabled = bool(centers)
        self.surface.set_anchor_tracked(self.tracking_enabled and
                                        self.surface.anchor_enabled())
        self.tracking_lbl.setText('{} tracked frames · {}'.format(
            len(centers), self.tracking_mode.currentText()))
        self._apply_tracked_crop()
        self._persist_tracking_record()
        self._refresh_tracking_quality()
        lost = sum(bool(value.get('lost'))
                   for value in self.tracked_quality.values())
        self.status_lbl.setText(
            'Tracking complete: {} frames, {} motion losses (held). '
            'Move/resize crop to offset it.'.format(len(centers), lost))

    # ----------------------------------------------------------- exporting
    def _parse_out_res(self):
        try:
            w, h = int(self.out_w_le.text()), int(self.out_h_le.text())
            if w < 2 or h < 2:
                raise ValueError
            return w, h
        except ValueError:
            raise ValueError('Enter a valid output resolution.')

    # ------------------------------------------------- status-bar progress
    def _task_begin(self, name, label, determinate=True):
        """Register a running task so the status bar shows its progress.

        ``determinate`` tasks report 0-100 via :meth:`_task_update`; otherwise
        the bar runs in busy mode until :meth:`_task_end`. Tasks reference-count,
        so concurrent work (thumbnails + waveform) shares the one bar cleanly.
        """
        self._tasks[name] = {'label': label, 'value': 0, 'determinate': determinate}
        if name not in self._task_order:
            self._task_order.append(name)
        self._task_refresh()

    def _task_update(self, name, value):
        task = self._tasks.get(name)
        if task is None:
            return
        task['value'] = int(utils.clamp(value, 0, 100))
        task['determinate'] = True
        self._task_refresh()

    def _task_end(self, name):
        self._tasks.pop(name, None)
        if name in self._task_order:
            self._task_order.remove(name)
        self._task_refresh()

    def _task_refresh(self):
        if self._closed:
            return
        active = [n for n in self._task_order if n in self._tasks]
        if not active:
            self.progress.reset()
            self.progress.setFormat('')
            self.progress.hide()
            return
        # Prefer a determinate task to show a real percentage; fall back to the
        # first busy one. A suffix notes any other task running at the same time.
        determinate = [n for n in active if self._tasks[n]['determinate']]
        name = determinate[0] if determinate else active[0]
        task = self._tasks[name]
        suffix = '  (+{})'.format(len(active) - 1) if len(active) > 1 else ''
        if task['determinate']:
            self.progress.setRange(0, 100)
            self.progress.setValue(task['value'])
            self.progress.setFormat('{}{}  %p%'.format(task['label'], suffix))
        else:
            self.progress.setRange(0, 0)  # busy / indeterminate
            self.progress.setFormat('{}{}'.format(task['label'], suffix))
        self.progress.show()

    def _on_thumbs_started(self, total):
        self._thumb_total = max(1, int(total))
        self._thumb_done = 0
        self._task_begin('thumbs', 'Timeline thumbnails')

    def _on_thumb_produced(self):
        self._thumb_done += 1
        self._task_update('thumbs', 100.0 * self._thumb_done / self._thumb_total)

    def _export_snapshot(self, out_w, out_h):
        """Freeze the current crop/range/tracking state for one export."""
        info = self.info
        export_fps = info.fps if self.fps_combo.currentData() == 'source' else 24.0
        snapshot = dict(
            crop=self.surface.crop(), out_w=out_w, out_h=out_h,
            start=self.player.in_frame, end=self.player.out_frame,
            count=self.player.out_frame - self.player.in_frame + 1,
            fps=export_fps, source_fps=self.player.fps, speed=self.player.speed,
            flip_h=self.act_flip_h.isChecked(), flip_v=self.act_flip_v.isChecked(),
            tracking_enabled=False, centers={})
        if self._composition is None:
            snapshot.update(
                tracking_enabled=self.tracking_enabled,
                centers=dict(self.tracked_centers),
                tracking_mode=self.tracking_mode.currentData(),
                tracking_quads={key: list(points)
                                for key, points in self.tracked_quads.items()},
                tracking_base_size=self.tracking_base_size,
                tracking_size=self.tracking_size,
                tracking_offset=(self.tracking_offset.x(), self.tracking_offset.y()),
                frame_numbers=list(info.frame_numbers),
                existing_frame_numbers=list(
                    getattr(info, 'sequence_source_frames', None) or []))
        return snapshot

    def _export(self):
        if self.info is None:
            return
        if self._export_job is not None:
            return
        if self.tracking_enabled and self.tracked_quality and self._composition is None:
            lost = sorted(
                self.info.frame_mapping().display_to_source(index)
                for index, metric in self.tracked_quality.items()
                if (self.player.in_frame <= index <= self.player.out_frame and
                    metric.get('lost')))
            if lost and QtWidgets.QMessageBox.question(
                    self, 'Tracking lost',
                    'Tracking lost the reference at source frame(s) {}{}. Those '
                    'frames hold the last good position. Export anyway?'.format(
                        ', '.join(str(frame) for frame in lost[:10]),
                        '…' if len(lost) > 10 else ''),
                    QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                    QtWidgets.QMessageBox.No) != QtWidgets.QMessageBox.Yes:
                return
        try:
            out_w, out_h = self._parse_out_res()
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, 'Export settings', str(exc))
            return
        # H.264 (yuv420p) needs even dimensions.
        out_w = max(2, out_w - out_w % 2)
        out_h = max(2, out_h - out_h % 2)
        from ..exporting import ExportOptionsDialog
        from ..exporting.destination import media_export_directory
        from ..exporting.spec import build_specs
        directory = media_export_directory(cmds, self.info.path)
        dialog = ExportOptionsDialog(self, self.info.path, directory)
        result = dialog.exec() if hasattr(dialog, 'exec') else dialog.exec_()
        if result != QtWidgets.QDialog.Accepted:
            return
        try:
            specs = build_specs(self._export_snapshot(out_w, out_h), dialog.paths(),
                                self.info.path, overwrite_paths=dialog.approved_overwrites())
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, 'Export failed', str(exc))
            return
        self._start_direct_exports(specs)

    def _start_direct_exports(self, specs):
        self._direct_export_pending = list(specs)
        self._direct_export_done = []
        self._direct_export_failed = False
        self._direct_export_error = None
        self._direct_export_cancelled = False
        self.player.pause()
        self.export_cancel_btn.show()
        self.export_cancel_btn.setEnabled(True)
        self._start_next_direct_export()

    def _start_next_direct_export(self):
        if not self._direct_export_pending:
            self._export_job = None
            self._task_end('export')
            self._set_enabled(True)
            self.export_cancel_btn.setEnabled(False)
            self.export_cancel_btn.hide()
            if not self._direct_export_failed:
                folders = list(dict.fromkeys(
                    os.path.dirname(path) for path in self._direct_export_done))
                links = ['<a href="{}" style="color:{}">{}</a>'.format(
                    QtCore.QUrl.fromLocalFile(os.path.abspath(p)).toString(),
                    style.ACCENT_HI, html.escape(os.path.basename(p) or p)) for p in folders]
                self.status_lbl.setText('Export complete. Open: ' + ' | '.join(links))
            return
        spec = self._direct_export_pending.pop(0)
        self._set_enabled(False)
        index = len(self._direct_export_done) + 1
        total = index + len(self._direct_export_pending)
        label = 'Exporting' if total == 1 else 'Exporting {}/{}'.format(index, total)
        self._task_begin('export', label)
        self.status_lbl.setText('Exporting {}…'.format(html.escape(os.path.basename(spec.path))))
        renderer = None
        files = self.info.sequence_files
        if isinstance(self.player.cache, CompositeCache):
            renderer, files = self.player.cache.render, []
        self._direct_export_error = None
        try:
            from ..exporting import ExportJob
            job = ExportJob(self.ffmpeg, self.info.path, files,
                            self.info.width, self.info.height, spec.to_context(),
                            frame_renderer=renderer,
                            parent=QtCore.QCoreApplication.instance())
            job.progress.connect(lambda v: self._task_update('export', v))
            job.error.connect(self._on_direct_export_job_error)
            job.finished.connect(
                lambda path=spec.path: self._on_direct_export_finished(path))
            job.finished.connect(job.deleteLater)
            self._export_job = job
            job.start()
        except Exception as exc:
            self._on_direct_export_error(str(exc))

    def _on_direct_export_job_error(self, message):
        self._direct_export_error = str(message)

    def _on_direct_export_finished(self, path):
        self._export_job = None
        if self._closed:
            return
        if self._direct_export_error:
            self._on_direct_export_error(self._direct_export_error)
            return
        self._direct_export_done.append(path)
        self._start_next_direct_export()

    def _on_direct_export_error(self, message):
        self._direct_export_failed = True
        self._direct_export_pending = []
        self._export_job = None
        self._task_end('export')
        self._set_enabled(True)
        self.export_cancel_btn.setEnabled(False)
        self.export_cancel_btn.hide()
        if self._direct_export_cancelled or str(message).lower() == 'export cancelled':
            self.status_lbl.setText('Export cancelled.')
            return
        completed = len(self._direct_export_done)
        suffix = (' {} output(s) completed before the failure.'.format(completed)
                  if completed else '')
        self.status_lbl.setText(
            'Export failed: ' + html.escape(str(message)) + suffix)
        QtWidgets.QMessageBox.critical(
            self, 'Export failed', str(message) + suffix)

    def _cancel_direct_export(self):
        job = self._export_job
        if job is None:
            return
        self._direct_export_cancelled = True
        self._direct_export_pending = []
        self.export_cancel_btn.setEnabled(False)
        job.requestInterruption()
        job.stop_now()

    # ---------------------------------------------------------- lifecycle
    def _about(self):
        from .. import __version__
        from .about import AboutDialog
        AboutDialog.show_about(self, __version__)

    def keyPressEvent(self, event):
        if event.key() == QtCore.Qt.Key_Escape and self.isFullScreen():
            self.act_fullscreen.setChecked(False)
            event.accept()
            return
        QtWidgets.QDialog.keyPressEvent(self, event)

    def _apply_macos_tool_window(self):
        """Use native utility-window chrome only outside a workspace control."""
        if sys.platform != 'darwin':
            return
        tool_flag = getattr(QtCore.Qt, 'Tool', None)
        if tool_flag is None:
            tool_flag = QtCore.Qt.WindowType.Tool
        self.setWindowFlags(self.windowFlags() | tool_flag)
        attribute = getattr(QtCore.Qt, 'WA_MacAlwaysShowToolWindow', None)
        if attribute is None and hasattr(QtCore.Qt, 'WidgetAttribute'):
            attribute = getattr(
                QtCore.Qt.WidgetAttribute, 'WA_MacAlwaysShowToolWindow', None)
        if attribute is not None:
            self.setAttribute(attribute, True)

    @staticmethod
    def _stop_thread(job, timeout=2500):
        if job is None:
            return True
        try:
            if not job.isRunning():
                return True
            job.requestInterruption()
            if hasattr(job, 'stop_now'):
                job.stop_now()
            return bool(job.wait(timeout))
        except RuntimeError:
            return True

    def shutdown(self):
        """Idempotently stop every callback, process and worker owned by the UI."""
        if self._shutting_down:
            return False
        if self._closed:
            if self._shutdown_clean:
                return True
            # First teardown may time out while a decoder is exiting. Keep
            # references and recheck on subsequent shutdown/reload calls.
            self._shutting_down = True
            try:
                pending = self._shutdown_pending_jobs
                self._shutdown_pending_jobs = []
                clean = True
                for job in pending:
                    stopped = self._stop_thread(job)
                    if not stopped:
                        self._shutdown_pending_jobs.append(job)
                    clean = clean and stopped
                clean = bool(self.player.shutdown()) and clean
                self._shutdown_clean = clean
                if clean and type(self)._instance is self:
                    type(self)._instance = None
                return clean
            finally:
                self._shutting_down = False
        self._shutting_down = True
        clean = True
        try:
            scene_state.invalidate_pending_restore(self)
            try:
                self._save_preferences()
            except (RuntimeError, TypeError):
                pass
            # Persist the current review state (including the player's current
            # time) into the scene fileInfo and the last-session store before
            # the player tears down, so closing the window keeps the playhead.
            self._capture_current_review()
            self._remember_session_view()
            if self.session_controller.has_unsaved_changes():
                try:
                    self.session_controller.save_recovery(self._recovery_path())
                except (OSError, IOError, TypeError, ValueError):
                    pass
            scene_state.save_to_scene(self)
            self._closed = True
            self._open_probe.close()
            self._open_probe_timer.stop()
            self._lane_timer.stop()
            self._scene_persistence.remove()
            self._scene_state_timer.stop()
            self._maya_sync_timer.stop()
            self._maya_write_timer.stop()
            self._maya_read_timer.stop()
            self._queued_maya_frame = None
            self._queued_player_frame = None
            self.mute_btn._click_timer.stop()
            self.volume_menu.close()
            self.draw_color_menu.close()
            # The playlist panel is embedded in the side panel; it tears down
            # with the window and needs no explicit close.
            self.waveform_job.cancel(wait=True)
            self.thumb_job.cancel(wait=True)

            tracking_job = self._tracking_job
            self._cancel_tracking_job()
            if not self._stop_thread(tracking_job):
                self._shutdown_pending_jobs.append(tracking_job)
                clean = False

            export_job = self._export_job
            self._export_job = None
            if export_job is not None:
                self._direct_export_pending = []
                self._direct_export_cancelled = True
                for signal in (export_job.progress, export_job.result,
                               export_job.error, export_job.finished):
                    try:
                        signal.disconnect()
                    except (RuntimeError, TypeError):
                        pass
                export_job.stop_now()
            if not self._stop_thread(export_job, 3500):
                self._shutdown_pending_jobs.append(export_job)
                clean = False
            if getattr(self, 'shotgrid_panel', None) is not None:
                clean = bool(self.shotgrid_panel.shutdown()) and clean
            clean = bool(self.player.shutdown()) and clean
        finally:
            self._shutdown_clean = clean
            if clean and type(self)._instance is self:
                type(self)._instance = None
            self._shutting_down = False
        return clean

    def closeEvent(self, event):
        if not self.shutdown():
            event.ignore()
            return
        QtWidgets.QDialog.closeEvent(self, event)

    def dockCloseEventTriggered(self):
        """Maya workspace controls do not reliably deliver QWidget.closeEvent."""
        self.shutdown()

    @classmethod
    def restore_ui(cls):
        """Rebuild the widget into Maya's current restored workspace control."""
        instance = getattr(cls, '_instance', None)
        if instance is not None and getattr(instance, '_shutdown_clean', None) is False:
            raise RuntimeError(
                'FrameReviewer cannot be restored while background workers '
                'are still stopping. Retry shutdown after they exit.')
        if instance is not None and not getattr(instance, '_closed', True):
            return instance
        window = cls(parent=maya_main_window())
        cls._instance = window
        if not add_to_current_maya_layout(window):
            window.deleteLater()
            cls._instance = None
            return cls.show_ui(dockable=True)
        QtWidgets.QWidget.setVisible(window, True)
        window._set_media_window_title()
        return window

    @classmethod
    def show_ui(cls, dockable=True, area='right', floating=True):
        instance = getattr(cls, '_instance', None)
        if instance is not None and getattr(instance, '_shutdown_clean', None) is False:
            raise RuntimeError(
                'FrameReviewer is shutting down background workers. '
                'A new window cannot be opened until shutdown is complete.')
        if instance is not None and not getattr(instance, '_closed', True):
            try:
                instance.show()
                instance.raise_()
                instance.activateWindow()
                return instance
            except RuntimeError:
                instance = None
        cls._instance = None

        use_docking = bool(dockable and HAVE_MAYA_DOCKING and cmds is not None)
        # Retired workspace callbacks import the old package. Remove that
        # control before Maya tries to restore the new package in the same UI.
        old_control = 'FramestoreVideoCropperWorkspaceControl'
        if use_docking and cmds.workspaceControl(
                old_control, query=True, exists=True):
            try:
                cmds.deleteUI(old_control, control=True)
            except RuntimeError:
                pass
        if use_docking and cmds.workspaceControl(
                cls._workspace_control, query=True, exists=True):
            try:
                cmds.deleteUI(cls._workspace_control, control=True)
            except RuntimeError:
                pass

        # Clean up orphaned Python widgets left by interrupted development
        # reloads, even when their original class object no longer exists.
        app = QtWidgets.QApplication.instance()
        if app is not None:
            for widget in app.allWidgets():
                try:
                    if widget.objectName() == cls._object_name:
                        widget.close()
                        widget.deleteLater()
                except RuntimeError:
                    pass

        window = cls(parent=maya_main_window())
        cls._instance = window
        if use_docking:
            window.show(
                dockable=True, area=area, floating=bool(floating), retain=True,
                uiScript='import framereviewer; framereviewer.restore()',
                closeCallback='import framereviewer; framereviewer.shutdown()')
        else:
            window._apply_macos_tool_window()
            QtWidgets.QDialog.show(window)
        window._set_media_window_title()
        window.raise_()
        window.activateWindow()
        return window


def shutdown_ui(delete_workspace=False):
    """Stop the live UI and optionally remove its Maya workspace control."""
    clean = True
    instance = getattr(FrameReviewerWindow, '_instance', None)
    if instance is not None:
        try:
            clean = instance.shutdown()
            if not clean:
                # Keep the QObject hierarchy alive while QThreads still own
                # callbacks into it. The caller (reload()) will refuse to
                # purge modules. Deleting the widget here would invalidate
                # QObject receivers and can terminate Maya natively.
                return False
            instance.close()
            instance.deleteLater()
        except RuntimeError:
            pass
        FrameReviewerWindow._instance = None
    if (delete_workspace and cmds is not None and
            cmds.workspaceControl(FrameReviewerWindow._workspace_control,
                                  query=True, exists=True)):
        try:
            cmds.deleteUI(FrameReviewerWindow._workspace_control, control=True)
        except RuntimeError:
            clean = False
    app = QtWidgets.QApplication.instance()
    if app is not None:
        app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        app.processEvents(QtCore.QEventLoop.ExcludeUserInputEvents)
        app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
    return clean


