# -*- coding: utf-8 -*-
"""Reusable construction primitives for the properties sidebar."""
from __future__ import absolute_import

from ..core.qtcompat import QtCore, QtWidgets


def sidebar_column(widget, margins=(14, 14, 14, 12), spacing=12):
    """The shared spacing contract, also usable by standalone tool panels."""
    layout = QtWidgets.QVBoxLayout(widget)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return layout


def sidebar_scroll(body=None):
    """Wrap one scrolling body without horizontal overflow or a second border."""
    viewport = QtWidgets.QScrollArea()
    viewport.setObjectName('vcPageScroll')
    viewport.setWidgetResizable(True)
    viewport.setFrameShape(QtWidgets.QFrame.NoFrame)
    viewport.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
    viewport.viewport().setAutoFillBackground(False)
    if body is not None:
        viewport.setWidget(body)
    return viewport


def sidebar_group(parent, title=None, *, name='vcSection', margins=(0, 0, 0, 0),
                  spacing=7, stretch=0):
    """Build a flat section or toolbar band; the caller owns the controls."""
    frame = QtWidgets.QFrame()
    frame.setObjectName(name)
    layout = sidebar_column(frame, margins, spacing)
    layout.heading = QtWidgets.QLabel(title) if title else None
    if layout.heading is not None:
        layout.heading.setObjectName('vcCardTitle')
        layout.addWidget(layout.heading)
    parent.addWidget(frame, stretch)
    return layout


def sidebar_field(parent, text, control, *, label_width=0, spacing=8, buddy=None):
    """Align a field label and give keyboard users a corresponding buddy."""
    row = QtWidgets.QHBoxLayout()
    row.setSpacing(spacing)
    label = QtWidgets.QLabel(text)
    label.setObjectName('vcFieldLabel')
    label.setProperty('dim', True)
    if label_width:
        label.setFixedWidth(max(label_width, label.sizeHint().width()))
    row.addWidget(label)
    if isinstance(control, QtWidgets.QLayout):
        row.addLayout(control, 1)
    else:
        row.addWidget(control, 1)
        if buddy is None:
            buddy = control
    if buddy is not None:
        label.setBuddy(buddy)
    parent.addLayout(row)
    return row


class SidebarBuilder(object):
    """Compose the main tool stack from common, lightweight primitives."""

    def __init__(self, stack, pages):
        self.stack = stack
        self.pages = pages
        self._shells = {}

    def page(self, name, scrollable=True):
        body = QtWidgets.QWidget()
        body.setObjectName('vcPageBody')
        layout = sidebar_column(body)
        # Playlist owns its own scrolling clip list.
        panel = sidebar_scroll(body) if scrollable else body
        shell = QtWidgets.QWidget()
        shell.setObjectName('vcPageBody')
        shell_layout = sidebar_column(shell, (0, 0, 0, 0), 0)
        shell_layout.addWidget(panel, 1)
        self.stack.addWidget(shell)
        self.pages[name] = shell
        self._shells[name] = shell_layout
        return layout

    def action_bar(self, name):
        """Keep the primary action reachable while the tool options scroll."""
        return sidebar_group(self._shells[name], name='vcSideFooter',
                             margins=(14, 10, 14, 12))

    section = staticmethod(sidebar_group)

    @staticmethod
    def subgroup(layout, title):
        return sidebar_group(layout, title, margins=(0, 3, 0, 3), spacing=6)

    @staticmethod
    def rule(layout):
        line = QtWidgets.QFrame()
        line.setObjectName('vcSectionRule')
        line.setFixedHeight(1)
        layout.addWidget(line)

    @staticmethod
    def hint(text):
        """Dim, word-wrapped helper text that never clips at narrow widths."""
        label = QtWidgets.QLabel(text)
        label.setWordWrap(True)
        label.setProperty('dim', True)
        return label

    @staticmethod
    def numeric_control(layout, label, minimum, maximum, value, suffix):
        container = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        caption = QtWidgets.QLabel(label)
        caption.setFixedWidth(64)
        slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        slider.setRange(minimum, maximum)
        slider.setValue(value)
        spin = QtWidgets.QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setValue(value)
        spin.setSuffix(suffix)
        spin.setFixedWidth(72)
        slider.valueChanged.connect(spin.setValue)
        spin.valueChanged.connect(slider.setValue)
        row.addWidget(caption)
        row.addWidget(slider, 1)
        row.addWidget(spin)
        layout.addWidget(container)
        return slider, spin, caption, container


__all__ = ['SidebarBuilder', 'sidebar_column', 'sidebar_field',
           'sidebar_group', 'sidebar_scroll']
