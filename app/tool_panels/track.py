"""Build the Track tool without importing the main window."""
from types import SimpleNamespace

from ...core.qtcompat import QtWidgets
from ...viewer.tracking_options import TRACKING_MODES


def build(sidebar, icon, settings, tracking_available):
    ui = SimpleNamespace()
    track_page = sidebar.page('track')
    tracker = sidebar.section(track_page, 'Set up the track')
    track_footer = sidebar.action_bar('track')
    ui.tracking_mode = QtWidgets.QComboBox()
    for value, description in TRACKING_MODES:
        ui.tracking_mode.addItem(description, value)
    ui.tracking_mode.setToolTip(
        'The number of transform constraints. Perspective fits 4 or more '
        'optical-flow image features, with outlier rejection.')
    tracker.addWidget(ui.tracking_mode)
    ui.track_btn = QtWidgets.QPushButton('Track Forward')
    ui.track_btn.setIcon(icon('track'))
    ui.track_btn.setProperty('role', 'primary')
    ui.clear_track_btn = QtWidgets.QPushButton('Clear Track')
    track_footer.addWidget(ui.track_btn)
    ui.correct_track_btn = QtWidgets.QPushButton('Correct Frame')
    ui.correct_track_btn.setToolTip(
        'Position the tracked crop, then bake its offset into THIS '
        'source-frame key only (translation mode). No motion is invented '
        'for other frames; the correction can be undone.')
    ui.correct_track_btn.setProperty('role', 'utility')
    ui.clear_track_btn.setProperty('role', 'utility')
    track_actions = QtWidgets.QHBoxLayout()
    track_actions.addWidget(ui.correct_track_btn)
    track_actions.addWidget(ui.clear_track_btn)
    track_options = tracker
    track_footer.addLayout(track_actions)
    sidebar.rule(track_page)
    preview_track = sidebar.section(track_page, 'Viewer preview')
    ui.stabilize_view_cb = QtWidgets.QCheckBox('Stabilize view (preview only)')
    ui.stabilize_view_cb.setToolTip(
        'Opt-in preview from verified translation tracks, including the '
        'image, crop, notes and pixel probes in the same native scene. '
        'No pixels are baked or exported; unsupported tracks refuse. '
        'Disable before media delivery.')
    preview_track.addWidget(ui.stabilize_view_cb)
    ui.artist_points_cb = QtWidgets.QCheckBox('Place points by hand')
    ui.artist_points_cb.setChecked(settings.get_bool('tracking/place_points', True))
    ui.artist_points_cb.setToolTip(
        'Drag the numbered handles onto distinct, high-contrast details. '
        'Turn this off to let the tracker pick its own image features.')
    point_row = QtWidgets.QHBoxLayout()
    point_row.addWidget(ui.artist_points_cb, 1)
    ui.reset_artist_points_btn = QtWidgets.QPushButton('Reset Points')
    ui.reset_artist_points_btn.setToolTip('Reposition the numbered points inside the crop.')
    ui.reset_artist_points_btn.setProperty('role', 'utility')
    point_row.addWidget(ui.reset_artist_points_btn)
    track_options.addLayout(point_row)
    ui.reference_point_cb = QtWidgets.QCheckBox('Use reference point')
    ui.reference_point_cb.setToolTip(
        'Show a reference point inside the crop. Drag it onto the detail '
        'to follow; tracking locks onto the area around it and the crop '
        'moves with it.')
    track_options.addWidget(ui.reference_point_cb)
    ui.show_track_points_cb = QtWidgets.QCheckBox('Show Tracking Points')
    ui.show_track_points_cb.setChecked(
        settings.get_bool('tracking/show_points', True))
    ui.show_track_points_cb.setToolTip(
        'Preview only. Green: accepted optical-flow points. Amber: detected reference points. '
        'Lost or manually corrected frames have no measured points.')
    preview_track.addWidget(ui.show_track_points_cb)
    ui.tracking_lbl = QtWidgets.QLabel('No track yet')
    ui.tracking_lbl.setWordWrap(True)
    ui.tracking_lbl.setProperty('dim', True)
    track_footer.insertWidget(0, ui.tracking_lbl)
    ui.tracking_unavailable_hint = sidebar.hint(
        'Crop tracking requires OpenCV (cv2) and NumPy in Maya Python. '
        'Install those modules to enable optical-flow tracking.')
    tracker.addWidget(ui.tracking_unavailable_hint)
    ui.tracking_unavailable_hint.setVisible(not tracking_available)
    if not tracking_available:
        ui.track_btn.setEnabled(False)
        ui.clear_track_btn.setEnabled(False)
        ui.tracking_mode.setEnabled(False)
        ui.reference_point_cb.setEnabled(False)
        ui.artist_points_cb.setEnabled(False)
        ui.reset_artist_points_btn.setEnabled(False)
        ui.show_track_points_cb.setEnabled(False)
        ui.tracking_lbl.setText('Tracking unavailable')
    ui.tracking_mode.setToolTip(
        ui.tracking_mode.toolTip() +
        ' Create a crop, move to its first frame, then track forward.')
    track_page.addStretch(1)
    return ui
