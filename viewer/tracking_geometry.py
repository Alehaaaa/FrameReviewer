"""Pure geometry shared by Track, Crop and export in native image pixels."""

from ..core.utils import clamp


_SEED_LAYOUTS = {
    1: ((.5, .5),),
    2: ((.25, .5), (.75, .5)),
    3: ((.24, .24), (.76, .24), (.5, .76)),
    4: ((.24, .24), (.76, .24), (.76, .76), (.24, .76)),
}


def centered_crop(center, size, bounds):
    """Place an already sized crop around a center, keeping it in the raster."""
    cx, cy = center
    width, height = size
    max_w, max_h = bounds
    return (int(clamp(round(cx - width / 2.0), 0, max_w - width)),
            int(clamp(round(cy - height / 2.0), 0, max_h - height)),
            width, height)


def quad_crop(quad, bounds):
    """Fit the on-screen crop rectangle to a tracked quad's bounds."""
    xs, ys = zip(*quad)
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    width = int(clamp(round(right - left), 2, bounds[0]))
    height = int(clamp(round(bottom - top), 2, bounds[1]))
    return centered_crop(((left + right) / 2.0, (top + bottom) / 2.0),
                         (width, height), bounds)


def moved_quad(quad, center, size, base_size, offset):
    """Apply the artist's crop translation and scale to measured corners."""
    width, height = size
    base_w, base_h = base_size
    cx, cy = center
    dx, dy = offset
    sx, sy = width / float(max(1, base_w)), height / float(max(1, base_h))
    return [(cx + (x - cx) * sx + dx, cy + (y - cy) * sy + dy) for x, y in quad]


def mirror_points(points, bounds, flips):
    width, height = bounds
    h, v = flips
    return tuple((width - 1 - float(x) if h else float(x),
                  height - 1 - float(y) if v else float(y)) for x, y in points)


def artist_seed_points(mode, crop, bounds):
    width, height = bounds
    x, y, w, h = crop or (0, 0, width, height)
    return tuple((min(width - 1, x + fx * max(0, w - 1)),
                  min(height - 1, y + fy * max(0, h - 1)))
                 for fx, fy in _SEED_LAYOUTS[mode])
