"""Build the Review tool without importing the main window."""
from types import SimpleNamespace

from ...core.qtcompat import QtWidgets
from ...widgets.sidebar import sidebar_field


def build(sidebar):
    ui = SimpleNamespace()
    review_page = sidebar.page('review')
    view_box = sidebar.section(review_page, 'Image')
    zoom_row = QtWidgets.QHBoxLayout()
    ui.zoom_out_btn = QtWidgets.QPushButton('−')
    ui.zoom_out_btn.setAccessibleName('Zoom out')
    ui.fit_btn = QtWidgets.QPushButton('Fit to View')
    ui.zoom_in_btn = QtWidgets.QPushButton('+')
    ui.zoom_in_btn.setAccessibleName('Zoom in')
    ui.fit_btn.setToolTip('Fit the image to the viewer (F)')
    zoom_row.addWidget(ui.zoom_out_btn)
    zoom_row.addWidget(ui.fit_btn)
    zoom_row.addWidget(ui.zoom_in_btn)
    view_box.addLayout(zoom_row)
    ui.review_flip_h = QtWidgets.QCheckBox('Flip horizontally')
    ui.review_flip_v = QtWidgets.QCheckBox('Flip vertically')
    overlays = view_box
    ui.composition_combo = QtWidgets.QComboBox()
    for value, label in (('off', 'Off'), ('thirds', 'Rule of thirds'),
                         ('golden', 'Golden ratio'), ('diagonal', 'Diagonals'),
                         ('center', 'Center cross'), ('safe', 'Safe areas')):
        ui.composition_combo.addItem(label, value)
    ui.composition_combo.setToolTip('Framing guides drawn over the image')
    sidebar_field(overlays, 'Composition', ui.composition_combo)
    ui.review_thumbs_check = QtWidgets.QCheckBox('Thumbnail timeline')
    ui.review_wave_check = QtWidgets.QCheckBox('Audio waveform')
    overlays.addWidget(ui.review_flip_h)
    overlays.addWidget(ui.review_flip_v)
    sidebar.rule(review_page)
    timeline_options = sidebar.section(review_page, 'Timeline')
    timeline_options.addWidget(ui.review_thumbs_check)
    timeline_options.addWidget(ui.review_wave_check)
    review_page.addStretch(1)
    ui.zoom_out_btn.setProperty('role', 'utility')
    ui.fit_btn.setProperty('role', 'utility')
    ui.zoom_in_btn.setProperty('role', 'utility')
    return ui
