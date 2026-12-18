"""One definition for tool labels, rail groups, shortcuts and viewer modes."""
from typing import NamedTuple


class ToolSpec(NamedTuple):
    key: str
    title: str
    description: str
    shortcut: str
    mode: str = 'select'
    divider: bool = False

    @property
    def tooltip(self):
        return '{} ({})'.format(self.description, self.shortcut)


TOOL_SPECS = (
    ToolSpec('media', 'Media', 'Media and source information', 'V'),
    ToolSpec('playlist', 'Playlist', 'Playlist and multi-clip composition', 'P'),
    ToolSpec('draw', 'Notes', 'Draw and navigate review notes', 'D', 'draw', True),
    ToolSpec('review', 'Review', 'Review overlays and display tools', 'R'),
    ToolSpec('crop', 'Crop', 'Crop tool', 'C', 'crop', True),
    ToolSpec('track', 'Track', 'Track the crop forward', 'T', 'crop'),
    ToolSpec('export', 'Export', 'Export and output settings', 'X', divider=True),
    ToolSpec('shotgrid', 'Flow / ShotGrid', 'Flow / ShotGrid review versions', 'G'),
)
TOOLS_BY_KEY = {tool.key: tool for tool in TOOL_SPECS}

# Older shelf scripts may still unpack registry rows as three-tuples.
WORKSPACE_TOOLS = tuple((tool.key, tool.title, tool.tooltip) for tool in TOOL_SPECS)

__all__ = ['TOOL_SPECS', 'TOOLS_BY_KEY', 'WORKSPACE_TOOLS']
