"""Build the Export tool without importing the main window."""
from types import SimpleNamespace

from ...core.qtcompat import QtGui, QtWidgets
from ...widgets.sidebar import sidebar_field


def build(sidebar, icon):
    ui = SimpleNamespace()
    export_page = sidebar.page('export')
    range_box = sidebar.action_bar('export')
    ui.export_range_lbl = QtWidgets.QLabel('No media loaded')
    ui.export_range_lbl.setWordWrap(True)
    range_box.addWidget(ui.export_range_lbl)
    ui.export_btn = QtWidgets.QPushButton('Export Media…')
    ui.export_btn.setIcon(icon('export'))
    ui.export_btn.setProperty('role', 'primary')
    ui.export_btn.setMinimumHeight(30)
    range_box.addWidget(ui.export_btn)
    ui.export_cancel_btn = QtWidgets.QPushButton('Cancel Export')
    ui.export_cancel_btn.setEnabled(False)
    ui.export_cancel_btn.hide()
    range_box.addWidget(ui.export_cancel_btn)
    output = sidebar.section(export_page, 'Video format')
    resolution = QtWidgets.QHBoxLayout()
    ui.out_w_le = QtWidgets.QLineEdit()
    ui.out_h_le = QtWidgets.QLineEdit()
    size_validator = QtGui.QIntValidator(2, 32768, export_page.parentWidget())
    ui.out_w_le.setValidator(size_validator)
    ui.out_h_le.setValidator(size_validator)
    ui.out_w_le.setPlaceholderText('Width')
    ui.out_h_le.setPlaceholderText('Height')
    resolution.addWidget(ui.out_w_le)
    resolution.addWidget(QtWidgets.QLabel('×'))
    resolution.addWidget(ui.out_h_le)
    sidebar_field(output, 'Size', resolution, label_width=46,
                  buddy=ui.out_w_le)
    ui.fps_combo = QtWidgets.QComboBox()
    ui.fps_combo.addItem('24 fps', '24')
    ui.fps_combo.addItem('Source frame rate', 'source')
    sidebar_field(output, 'Rate', ui.fps_combo, label_width=46)
    export_page.addStretch(1)
    return ui
