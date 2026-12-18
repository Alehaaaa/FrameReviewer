"""Build the Crop tool without importing the main window."""
from types import SimpleNamespace

from ...core.qtcompat import QtWidgets


def build(sidebar):
    ui = SimpleNamespace()
    crop_page = sidebar.page('crop')
    crop_options = sidebar.section(crop_page, 'Frame bounds')
    ui.crop_help = sidebar.hint('Drag on the image or enter exact pixel values.')
    crop_options.addWidget(ui.crop_help)
    ui.crop_lbl = QtWidgets.QLabel('Full frame')
    ui.crop_lbl.setWordWrap(True)
    ui.crop_lbl.setProperty('dim', True)
    grid = QtWidgets.QGridLayout()
    ui._crop_fields = []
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
        ui._crop_fields.append(field)
    crop_options.addLayout(grid)
    ui.crop_overlay_check = QtWidgets.QCheckBox('Show crop overlay')
    ui.crop_overlay_check.setChecked(True)
    ui.clear_crop_btn = QtWidgets.QPushButton('Full Frame')
    ui.clear_crop_btn.setToolTip('Remove the crop and return to the full frame')
    ui.apply_crop_btn = QtWidgets.QPushButton('Apply Crop')
    ui.apply_crop_btn.setProperty('role', 'primary')
    ui.apply_crop_btn.setEnabled(False)
    ui.clear_crop_btn.setEnabled(False)
    crop_actions = QtWidgets.QHBoxLayout()
    crop_actions.addWidget(ui.apply_crop_btn, 1)
    crop_actions.addWidget(ui.clear_crop_btn)
    crop_options.addWidget(ui.crop_overlay_check)
    crop_footer = sidebar.action_bar('crop')
    crop_footer.addWidget(ui.crop_lbl)
    crop_footer.addLayout(crop_actions)
    crop_page.addStretch(1)
    ui.clear_crop_btn.setProperty('role', 'utility')
    return ui
