"""Choose output files and confirm only the destinations selected for export."""
import os

from .. import style
from ..core import utils
from ..core.qtcompat import QtCore, QtWidgets, quiet_signals
from .destination import existing_parent


class ExportOptionsDialog(QtWidgets.QDialog):
    def __init__(self, parent, input_path, default_dir):
        QtWidgets.QDialog.__init__(self, parent)
        self.image_extension = '.jpg'
        self._default_dir = default_dir
        self._overwrite_conflicts = ()
        self._approved_overwrites = ()
        self.setWindowTitle('Export Media')
        self.setMinimumWidth(540)
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(8)

        root.addWidget(QtWidgets.QLabel('Output name'))
        self.name_le = QtWidgets.QLineEdit(utils.name_from_path(input_path))
        root.addWidget(self.name_le)

        modes = QtWidgets.QHBoxLayout()
        self.video_cb = QtWidgets.QCheckBox('Video .mp4')
        self.sequence_cb = QtWidgets.QCheckBox('Image sequence .jpg')
        self.video_cb.setChecked(True)
        modes.addWidget(self.video_cb)
        modes.addWidget(self.sequence_cb)
        modes.addStretch()
        root.addLayout(modes)

        root.addWidget(QtWidgets.QLabel('Export directory'))
        directory = QtWidgets.QHBoxLayout()
        self.dir_le = QtWidgets.QLineEdit(default_dir)
        self.dir_le.setReadOnly(True)
        self.dir_le.setToolTip(default_dir)
        self.dir_le.setAccessibleName('Export directory')
        self.dir_btn = QtWidgets.QPushButton('Choose…')
        directory.addWidget(self.dir_le, 1)
        directory.addWidget(self.dir_btn)
        root.addLayout(directory)

        self.warning = QtWidgets.QLabel()
        self.warning.setWordWrap(True)
        self.warning.setTextFormat(QtCore.Qt.PlainText)
        self.warning.setStyleSheet('color:%s;' % style.WARNING)
        self.warning.hide()
        root.addWidget(self.warning)
        self.overwrite_cb = QtWidgets.QCheckBox('Overwrite existing selected outputs')
        self.overwrite_cb.hide()
        root.addWidget(self.overwrite_cb)

        actions = QtWidgets.QHBoxLayout()
        actions.addStretch()
        cancel = QtWidgets.QPushButton('Cancel')
        self.export_btn = QtWidgets.QPushButton('Export')
        actions.addWidget(cancel)
        actions.addWidget(self.export_btn)
        root.addLayout(actions)

        self.name_le.textChanged.connect(self._refresh)
        self.video_cb.toggled.connect(self._refresh)
        self.sequence_cb.toggled.connect(self._refresh)
        self.overwrite_cb.toggled.connect(self._refresh)
        self.dir_btn.clicked.connect(self._choose_dir)
        cancel.clicked.connect(self.reject)
        self.export_btn.setDefault(True)
        self.export_btn.clicked.connect(self._accept_checked)
        self._refresh()

    def name(self):
        return self.name_le.text().strip()

    def directory(self):
        return self.dir_le.text()

    def _outputs(self):
        """Return each job path with its corresponding overwrite target."""
        directory, name = self.directory(), self.name()
        if self.video_cb.isChecked():
            movie = os.path.join(directory, name + '.mp4')
            yield movie, movie
        if self.sequence_cb.isChecked():
            folder = os.path.join(directory, name)
            yield os.path.join(folder, name + '.####' + self.image_extension), folder

    def paths(self):
        return [path for path, _ in self._outputs()]

    def conflicts(self):
        if not utils.valid_name(self.name()) or not os.path.isdir(self.directory()):
            return []
        return [target for _, target in self._outputs() if os.path.lexists(target)]

    def _choose_dir(self):
        start = existing_parent(self.directory()) or os.path.expanduser('~')
        path = QtWidgets.QFileDialog.getExistingDirectory(self, 'Export directory', start)
        if path:
            self.dir_le.setText(path)
            self.dir_le.setToolTip(path)
            self._refresh()

    def _refresh(self, *args):
        directory = self.directory()
        # The project folder may not exist yet. The export worker creates
        # it only after the user accepts, just as it does for sequences.
        ancestor = existing_parent(directory)
        can_use = (os.path.isdir(directory) and os.access(directory, os.W_OK)) or (
            directory == self._default_dir and bool(ancestor) and os.access(ancestor, os.W_OK))
        valid = (utils.valid_name(self.name()) and can_use
                 and (self.video_cb.isChecked() or self.sequence_cb.isChecked()))
        conflicts = tuple(self.conflicts()) if valid else ()
        if not valid:
            message = 'Enter a valid name, a writable folder, and select at least one output.'
        elif conflicts:
            message = 'Existing output will be replaced:\n' + '\n'.join(conflicts)
        else:
            message = ''
        self.warning.setText(message)
        self.warning.setVisible(bool(message))
        if conflicts != self._overwrite_conflicts:
            with quiet_signals(self.overwrite_cb):
                self.overwrite_cb.setChecked(False)
            self._overwrite_conflicts = conflicts
        self.overwrite_cb.setVisible(bool(conflicts))
        self.export_btn.setEnabled(bool(valid and (not conflicts or self.overwrite_cb.isChecked())))

    def approved_overwrites(self):
        return self._approved_overwrites

    def _accept_checked(self):
        self._refresh()
        if self.export_btn.isEnabled():
            approved = set(self._overwrite_conflicts)
            self._approved_overwrites = tuple(
                path for path, target in self._outputs() if target in approved)
            self.accept()
