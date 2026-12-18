"""Tracking menu metadata without loading OpenCV or NumPy."""

from importlib.util import find_spec


TRACKING_MODES = (
    (1, '1 point · Position'),
    (2, '2 points · Rotate & scale'),
    (3, '3 points · Affine'),
    (4, '4 points · Perspective'),
)


def tracking_installed():
    """Cheap availability hint; opening Track validates the actual backend."""
    try:
        return find_spec('cv2') is not None and find_spec('numpy') is not None
    except (ImportError, ValueError):
        return False
