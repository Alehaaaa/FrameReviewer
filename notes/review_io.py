"""Map portable notes and their media into the review viewer, without Qt."""

import os

from .serialization import parse_notes


def drawings_for_media(payload, info):
    """Match source frame numbers when known, skipping frames this clip lacks."""
    source, notes = parse_notes(payload)
    mapping = info.frame_mapping()
    has_source_frames = source.get('start_frame') is not None
    drawings = {}
    for note in notes:
        frame = note['frame']
        if has_source_frames and note.get('source_frame') is not None:
            try:
                frame = mapping.source_to_display(int(note['source_frame']))
            except (KeyError, ValueError, IndexError):
                continue
        if 0 <= frame < info.frame_count:
            drawings.setdefault(frame, []).extend(note.get('strokes') or [])
    return drawings


def source_metadata(info):
    """Persist only the clip fields needed to locate and interpret its notes."""
    if info is None:
        return {}
    return dict(path=info.path, width=info.width, height=info.height,
                frame_count=info.frame_count, fps=info.fps,
                start_frame=int(info.frame_mapping().first_source))


def find_source_media(notes_path, source, map_existing):
    """Try the notes-relative path, mapped path, then a neighboring filename."""
    if not isinstance(source, dict) or not isinstance(source.get('path'), str) or not source['path'].strip():
        raise ValueError('The notes file has no source media path.')
    original = os.path.expanduser(os.path.expandvars(source['path']))
    folder = os.path.dirname(os.path.abspath(notes_path))
    candidates = []
    if not os.path.isabs(original):
        candidates.append(os.path.join(folder, original))
    candidates.extend((map_existing(original), original,
                       os.path.join(folder, os.path.basename(original))))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise OSError('Source media missing: ' + source['path'])
