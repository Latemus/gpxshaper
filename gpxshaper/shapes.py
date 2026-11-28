"""Shape templates.

Each template is a closed polyline in arbitrary units, centred on the origin,
resampled uniformly by arc length and normalised to a perimeter of 1.0.
The first point is the shape's natural start (e.g. the top cusp of the heart).
"""
import numpy as np


def _resample_closed(pts: np.ndarray, n: int) -> np.ndarray:
    closed = np.vstack([pts, pts[:1]])
    seg = np.linalg.norm(np.diff(closed, axis=0), axis=1)
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    targets = np.linspace(0.0, cum[-1], n, endpoint=False)
    x = np.interp(targets, cum, closed[:, 0])
    y = np.interp(targets, cum, closed[:, 1])
    return np.column_stack([x, y])


def _normalise(pts: np.ndarray, n: int = 400) -> np.ndarray:
    pts = pts - pts.mean(axis=0)
    pts = _resample_closed(pts, n)
    closed = np.vstack([pts, pts[:1]])
    perim = np.linalg.norm(np.diff(closed, axis=0), axis=1).sum()
    return pts / perim


def heart(n: int = 400) -> np.ndarray:
    t = np.linspace(0, 2 * np.pi, 2000, endpoint=False)
    x = 16 * np.sin(t) ** 3
    y = 13 * np.cos(t) - 5 * np.cos(2 * t) - 2 * np.cos(3 * t) - np.cos(4 * t)
    return _normalise(np.column_stack([x, y]), n)


def circle(n: int = 400) -> np.ndarray:
    t = np.linspace(0, 2 * np.pi, 2000, endpoint=False)
    return _normalise(np.column_stack([np.sin(t), np.cos(t)]), n)


def star(n: int = 400, points: int = 5, inner: float = 0.45) -> np.ndarray:
    k = np.arange(points * 2)
    r = np.where(k % 2 == 0, 1.0, inner)
    a = np.pi * k / points
    return _normalise(np.column_stack([r * np.sin(a), r * np.cos(a)]), n)


SHAPES = {"heart": heart, "circle": circle, "star": star}


def get_shape(name: str) -> np.ndarray:
    try:
        return SHAPES[name]()
    except KeyError:
        raise SystemExit(f"Unknown shape '{name}'. Available: {', '.join(SHAPES)}")
