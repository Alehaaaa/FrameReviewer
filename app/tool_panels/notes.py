"""Build the Notes tool without importing the main window."""
from types import SimpleNamespace

from ... import style
from ...core.qtcompat import QtCore, QtGui, QtWidgets
from ...notes.tool_registry import TOOL_SPECS
from ...widgets import CompactStack


def build(sidebar, icon):
    ui = SimpleNamespace()
    draw_page = sidebar.page('draw')
    tools_box = sidebar.section(draw_page, None)
    tool_row = QtWidgets.QHBoxLayout()
    tool_row.setSpacing(3)
    ui._draw_mode_buttons = {}
    for spec in TOOL_SPECS:
        button = QtWidgets.QToolButton()
        if spec.icon:
            button.setIcon(icon(spec.icon))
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
        ui._draw_mode_buttons[spec.id] = button
    # Compatibility names keep signal wiring and third-party scripts stable
    # while new tools only need one registry entry above.
    ui.select_mode_btn = ui._draw_mode_buttons['select']
    ui.brush_mode_btn = ui._draw_mode_buttons['brush']
    ui.eraser_mode_btn = ui._draw_mode_buttons['eraser']
    ui.rect_mode_btn = ui._draw_mode_buttons['rectangle']
    ui.ellipse_mode_btn = ui._draw_mode_buttons['ellipse']
    ui.arrow_mode_btn = ui._draw_mode_buttons['arrow']
    ui.text_mode_btn = ui._draw_mode_buttons['text']
    mode_buttons = tuple(ui._draw_mode_buttons[spec.id]
                         for spec in TOOL_SPECS)
    tool_row.addStretch(1)
    ui.brush_mode_btn.setChecked(True)
    ui.draw_mode_group = QtWidgets.QButtonGroup(draw_page.parentWidget())
    ui.draw_mode_group.setExclusive(True)
    for button in mode_buttons:
        ui.draw_mode_group.addButton(button)
    tools_box.addLayout(tool_row)

    sidebar.rule(draw_page)
    brush = sidebar.section(draw_page, 'Brush')
    sidebar.rule(draw_page)
    keys = sidebar.section(draw_page, 'Frame notes')
    sidebar.rule(draw_page)
    note_options = sidebar.section(draw_page, 'Annotation Settings')
    ui.draw_tip_title = brush.heading
    ui.draw_settings_stack = CompactStack()
    brush.addWidget(ui.draw_settings_stack)

    select_settings = QtWidgets.QWidget()
    select_layout = QtWidgets.QVBoxLayout(select_settings)
    select_layout.setContentsMargins(0, 0, 0, 0)
    select_layout.setSpacing(4)
    select_hint = QtWidgets.QLabel(
        'Click a note or drag around several. Shift-click changes the selection.')
    select_hint.setWordWrap(True)
    select_hint.setProperty('dim', True)
    ui.delete_selected_btn = QtWidgets.QPushButton('Delete Selected')
    ui.delete_selected_btn.setIcon(icon('clear-note'))
    select_layout.addWidget(select_hint)
    select_layout.addWidget(ui.delete_selected_btn)
    ui.draw_settings_stack.addWidget(select_settings)

    draw_settings = QtWidgets.QWidget()
    draw_settings_layout = QtWidgets.QVBoxLayout(draw_settings)
    draw_settings_layout.setContentsMargins(0, 0, 0, 0)
    draw_settings_layout.setSpacing(4)
    ui.draw_settings_stack.addWidget(draw_settings)

    ui.draw_color_panel = QtWidgets.QWidget()
    color_row = QtWidgets.QHBoxLayout(ui.draw_color_panel)
    color_row.setContentsMargins(0, 0, 0, 0)
    color_row.setSpacing(6)
    ui.draw_color_btn = QtWidgets.QToolButton()
    ui.draw_color_btn.setFixedSize(34, 24)
    ui.draw_color_btn.setToolTip('Brush color')
    popup_mode = getattr(QtWidgets.QToolButton, 'InstantPopup', None)
    if popup_mode is None:
        popup_mode = QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup
    ui.draw_color_btn.setPopupMode(popup_mode)
    ui.draw_color_menu = QtWidgets.QMenu(ui.draw_color_btn)
    ui.draw_color_picker = None
    ui._draw_color = QtGui.QColor(style.DRAW_DEFAULT)
    ui.draw_color_btn.setMenu(ui.draw_color_menu)
    color_row.addWidget(ui.draw_color_btn)
    ui.draw_swatches = []
    for color in style.DRAW_SWATCHES:
        swatch = QtWidgets.QToolButton()
        swatch.setFixedSize(22, 22)
        swatch.setToolTip(color)
        swatch.setStyleSheet('background:%s; border:1px solid %s;'
                             % (color, style.SWATCH_BORDER))
        swatch.setProperty('brushColor', color)
        ui.draw_swatches.append(swatch)
        color_row.addWidget(swatch)
    color_row.addStretch(1)
    draw_settings_layout.addWidget(ui.draw_color_panel)

    (ui.draw_width_slider, ui.draw_width,
     ui.draw_width_caption, ui.draw_width_panel) = sidebar.numeric_control(
        draw_settings_layout, 'Size', 1, 100, 6, ' px')
    (ui.draw_opacity_slider, ui.draw_opacity,
     ui.draw_opacity_caption, ui.draw_opacity_panel) = sidebar.numeric_control(
        draw_settings_layout, 'Opacity', 1, 100, 100, '%')
    (ui.draw_smoothing_slider, ui.draw_smoothing,
     ui.draw_smoothing_caption, ui.draw_smoothing_panel) = sidebar.numeric_control(
        draw_settings_layout, 'Smooth', 0, 100, 20, '%')

    dynamics = sidebar.subgroup(note_options, 'Pen Pressure')
    ui.pressure_card = dynamics.parentWidget()
    dynamics_row = QtWidgets.QHBoxLayout()
    ui.pressure_size_check = QtWidgets.QCheckBox('Pressure controls size')
    ui.pressure_size_check.setChecked(True)
    ui.pressure_opacity_check = QtWidgets.QCheckBox('Pressure controls opacity')
    ui.pressure_size_check.setAccessibleName('Pen pressure controls size')
    ui.pressure_opacity_check.setAccessibleName('Pen pressure controls opacity')
    ui.pressure_size_check.setText('Size')
    ui.pressure_opacity_check.setText('Opacity')
    dynamics_row.addWidget(ui.pressure_size_check)
    dynamics_row.addWidget(ui.pressure_opacity_check)
    dynamics.addLayout(dynamics_row)
    pressure_row = QtWidgets.QHBoxLayout()
    pressure_row.addWidget(QtWidgets.QLabel('Pressure'))
    ui.pressure_meter = QtWidgets.QProgressBar()
    ui.pressure_meter.setRange(0, 100)
    ui.pressure_meter.setValue(0)
    ui.pressure_meter.setTextVisible(False)
    pressure_row.addWidget(ui.pressure_meter, 1)
    dynamics.addLayout(pressure_row)
    ui.tablet_status_lbl = QtWidgets.QLabel('Tablet pressure ready')
    ui.tablet_status_lbl.setWordWrap(True)
    ui.tablet_status_lbl.setProperty('dim', True)
    dynamics.addWidget(ui.tablet_status_lbl)
    draw_nav = QtWidgets.QHBoxLayout()
    ui.prev_drawing_btn = QtWidgets.QToolButton()
    ui.prev_drawing_btn.setIcon(icon('previous'))
    ui.prev_drawing_btn.setToolTip('Previous annotated frame')
    ui.next_drawing_btn = QtWidgets.QToolButton()
    ui.next_drawing_btn.setIcon(icon('next'))
    ui.next_drawing_btn.setToolTip('Next annotated frame')
    ui.drawing_lbl = QtWidgets.QLabel('No notes on this frame')
    ui.drawing_lbl.setAlignment(QtCore.Qt.AlignCenter)
    ui.drawing_lbl.setWordWrap(True)
    draw_nav.addWidget(ui.prev_drawing_btn)
    draw_nav.addWidget(ui.drawing_lbl, 1)
    draw_nav.addWidget(ui.next_drawing_btn)
    keys.addLayout(draw_nav)

    edit_row = QtWidgets.QHBoxLayout()
    ui.undo_drawing_btn = QtWidgets.QToolButton()
    ui.undo_drawing_btn.setIcon(icon('undo'))
    ui.undo_drawing_btn.setToolTip('Undo stroke')
    ui.clear_drawing_btn = QtWidgets.QToolButton()
    ui.clear_drawing_btn.setIcon(icon('clear-note'))
    ui.clear_drawing_btn.setToolTip('Remove the current annotation key')
    ui.blank_drawing_btn = QtWidgets.QPushButton('Blank Key')
    ui.blank_drawing_btn.setProperty('role', 'primary')
    ui.blank_drawing_btn.setToolTip(
        'Stop the previous annotation from holding past this frame')
    edit_row.addWidget(ui.undo_drawing_btn)
    edit_row.addWidget(ui.clear_drawing_btn)
    edit_row.addWidget(ui.blank_drawing_btn, 1)
    keys.addLayout(edit_row)

    for button in (ui.prev_drawing_btn, ui.next_drawing_btn,
                   ui.undo_drawing_btn, ui.clear_drawing_btn):
        button.setFixedSize(29, 27)
        button.setIconSize(QtCore.QSize(16, 16))
    onion = sidebar.subgroup(note_options, 'Onion Skin')
    ui.onion_enable = QtWidgets.QCheckBox('Show neighboring notes')
    onion.addWidget(ui.onion_enable)
    depth_row = QtWidgets.QHBoxLayout()
    ui.onion_before = QtWidgets.QSpinBox()
    ui.onion_after = QtWidgets.QSpinBox()
    ui.onion_before.setAccessibleName('Previous annotation keys')
    ui.onion_after.setAccessibleName('Next annotation keys')
    for control in (ui.onion_before, ui.onion_after):
        control.setRange(0, 20)
        control.setValue(2)
    depth_row.addWidget(QtWidgets.QLabel('Before'))
    depth_row.addWidget(ui.onion_before)
    depth_row.addWidget(QtWidgets.QLabel('After'))
    depth_row.addWidget(ui.onion_after)
    onion.addLayout(depth_row)
    opacity_row = QtWidgets.QHBoxLayout()
    ui.onion_opacity = QtWidgets.QSlider(QtCore.Qt.Horizontal)
    ui.onion_opacity.setRange(0, 100)
    ui.onion_opacity.setValue(35)
    ui.onion_opacity_label = QtWidgets.QLabel('35%')
    opacity_row.addWidget(QtWidgets.QLabel('Opacity'))
    opacity_row.addWidget(ui.onion_opacity, 1)
    opacity_row.addWidget(ui.onion_opacity_label)
    onion.addLayout(opacity_row)
    option_row = QtWidgets.QHBoxLayout()
    ui.onion_falloff = QtWidgets.QCheckBox('Fade distance')
    ui.onion_falloff.setChecked(True)
    ui.onion_tint = QtWidgets.QCheckBox('Color sides')
    ui.onion_tint.setChecked(True)
    option_row.addWidget(ui.onion_falloff)
    option_row.addWidget(ui.onion_tint)
    onion.addLayout(option_row)
    manage = sidebar.subgroup(note_options, 'Files')
    file_row = QtWidgets.QHBoxLayout()
    ui.import_notes_btn = QtWidgets.QToolButton()
    ui.import_notes_btn.setIcon(icon('import-notes'))
    ui.import_notes_btn.setText('Import')
    ui.export_notes_btn = QtWidgets.QToolButton()
    ui.export_notes_btn.setIcon(icon('save-notes'))
    ui.export_notes_btn.setText('Export')
    for button in (ui.import_notes_btn, ui.export_notes_btn):
        button.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        button.setToolTip(button.text() + ' annotation notes')
        file_row.addWidget(button, 1)
    manage.addLayout(file_row)
    ui.delete_all_notes_btn = QtWidgets.QPushButton('Delete All Notes')
    ui.delete_all_notes_btn.setIcon(icon('clear-note'))
    ui.delete_all_notes_btn.setProperty('role', 'danger')
    ui.delete_all_notes_btn.setToolTip('Permanently remove every annotation key')
    manage.addWidget(ui.delete_all_notes_btn)
    draw_page.addStretch(1)
    ui.delete_selected_btn.setProperty('role', 'utility')
    return ui
