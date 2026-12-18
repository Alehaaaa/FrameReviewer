"""Build the Playlist tool without importing the main window."""
from types import SimpleNamespace

from ...media.playlist import PlaylistPanel


def build(sidebar):
    ui = SimpleNamespace()
    playlist_page = sidebar.page('playlist', scrollable=False)
    playlist_page.setContentsMargins(0, 0, 0, 0)
    ui.playlist_panel = PlaylistPanel()
    playlist_page.addWidget(ui.playlist_panel, 1)
    return ui
