"""Tracking menu metadata without loading OpenCV or NumPy."""

from importlib.util import find_spec


TRACKING_MODES = (
    (1, '1 Point · Position'),
    (2, '2 Points · Rotation / Scale'),
    (3, '3 Points · Affine'),
    (4, 'Perspective · 4+ Features'),
)


def tracking_installed():
    """Cheap availability hint; opening Track validates the actual backend."""
    try:
        return find_spec('cv2') is not None and find_spec('numpy') is not None
    except (ImportError, ValueError):
        return False
