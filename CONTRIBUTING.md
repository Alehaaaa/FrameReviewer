# Contributing

This tool runs inside Maya's event loop. Please test changes on both PySide2 and PySide6 when possible.

1. Keep FFmpeg subprocess work and image decoding out of the GUI thread.
2. Construct QPixmap objects only in the GUI thread.
3. On file changes, seeks and shutdown, invalidate stale decode callbacks before deleting Qt objects.
4. Preserve the public `framereviewer.show()`, `restore()`, `shutdown()`, and `reload()` APIs.
5. Preserve existing annotation JSON and migrated QSettings data.
6. Run `python -m compileall -q framereviewer` from the parent directory.
7. Reproduce playback bugs with a clip containing audio and with rapid seek/play/pause cycles; include the Maya version and codec in reports.

Never commit studio media, credentials, session tokens, or private pipeline configuration.


## Where to make changes

- `app/tool_panels/`: individual tool views. These build Qt controls from
  explicit inputs and do not import the main window. Shared form rows and
  action bars live in `widgets/sidebar.py`.
- `tools/__init__.py`: tool names, rail groups, shortcuts, and viewer modes.
  Define this metadata once, rather than editing menus and the rail separately.
- `notes/review_io.py` and `viewer/tracking_geometry.py`: testable media
  mapping and geometry without a Maya window.
- `exporting/queue.py`: export batch, cancellation, and worker lifetime;
  `exporting/dialog.py`: output selection and overwrite confirmation;
  `exporting/controller.py`: FFmpeg job implementation.
- `app/window.py`: compose services, wire the panels, and handle Maya docking
  and session lifecycle. Existing control names are kept for shelf scripts.

If a change only affects one tool, start with that tool's module. Keep Maya
dialogs and UI state in the app layer, and move reusable file or geometry
operations into Qt-free functions where possible.
