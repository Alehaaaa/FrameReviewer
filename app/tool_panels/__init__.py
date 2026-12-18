"""Tool-specific sidebar views; the window provides services and signal wiring."""

from . import crop, export, media, notes, playlist, review, track


def build_panels(sidebar, icon, settings, *, tracking_available):
    """Build the existing seven tools in sidebar order, from explicit inputs."""
    return (
        media.build(sidebar, icon),
        playlist.build(sidebar),
        crop.build(sidebar),
        notes.build(sidebar, icon),
        track.build(sidebar, icon, settings, tracking_available),
        review.build(sidebar),
        export.build(sidebar, icon),
    )


def expose_controls(window, panels):
    """Keep window control names compatible with existing wiring and shelf scripts."""
    names = set()
    for panel in panels:
        for name, control in vars(panel).items():
            if name in names:
                raise RuntimeError('Duplicate sidebar control: ' + name)
            names.add(name)
            setattr(window, name, control)
