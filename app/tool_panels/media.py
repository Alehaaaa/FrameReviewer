"""Build the Media tool without importing the main window."""
from types import SimpleNamespace

from ...core.qtcompat import QtCore, QtWidgets


def build(sidebar, icon):
    ui = SimpleNamespace()
    media_page = sidebar.page('media')
    source = sidebar.section(media_page, None)
    ui.media_name = QtWidgets.QLabel('No media')
    ui.media_name.setObjectName('vcSideTitle')
    ui.media_name.setTextFormat(QtCore.Qt.PlainText)
    ui.media_name.setWordWrap(True)
    source.addWidget(ui.media_name)
    ui.media_lbl = QtWidgets.QLabel()
    ui.media_lbl.setProperty('dim', True)
    ui.media_lbl.setWordWrap(True)
    source.addWidget(ui.media_lbl)
    ui.media_import_btn = QtWidgets.QPushButton('Open Media…')
    ui.media_import_btn.setIcon(icon('media'))
    ui.media_import_btn.setProperty('role', 'primary')
    sidebar.action_bar('media').addWidget(ui.media_import_btn)
    sidebar.rule(media_page)
    navigation = sidebar.section(media_page, 'Markers')
    ui.media_prev_marker_btn = QtWidgets.QPushButton('Previous Marker')
    ui.media_next_marker_btn = QtWidgets.QPushButton('Next Marker')
    ui.media_prev_marker_btn.setIcon(icon('previous'))
    ui.media_next_marker_btn.setIcon(icon('next'))
    marker_row = QtWidgets.QHBoxLayout()
    marker_row.addWidget(ui.media_prev_marker_btn)
    marker_row.addWidget(ui.media_next_marker_btn)
    navigation.addLayout(marker_row)
    media_page.addStretch(1)
    ui.media_prev_marker_btn.setProperty('role', 'utility')
    ui.media_next_marker_btn.setProperty('role', 'utility')
    return ui
