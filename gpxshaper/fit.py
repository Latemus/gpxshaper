"""Fit a shape template onto the street/path graph.

Pipeline
1. Coarse search: try many placements (centre, rotation, scale) and score how
   well the template outline lies on top of existing paths (cheap KD-tree test).
2. Full routing for the best, mutually distinct placements: route between
   anchor points along the template with a cost that penalises straying from
   the outline and reusing edges.
3. Scale refinement: rescale the template until the routed length matches the
   target distance.
"""
from dataclasses import dataclass, field
import math

import networkx as nx
import numpy as np
from scipy.spatial import cKDTree


@dataclass
class Candidate:
    cx: float
    cy: float
    theta: float      # rotation, radians
    scale: float      # template perimeter in metres
    coarse: float = 0.0
    # filled after routing
    nodes: list = field(default_factory=list)
    length: float = 0.0
    shape_err: float = 0.0      # metres, symmetric mean distance
    shape_err_rel: float = 0.0  # shape_err / template width
    repeat: float = 0.0         # fraction of length on reused edges
    signals: int = 0            # traffic lights passed
    turns_per_km: float = 0.0   # sharp (>45 deg) turns per km after simplification
    score: float = math.inf
    template_xy: np.ndarray = None
    width: float = 0.0


def _densify(xy: np.ndarray, step: float, closed: bool) -> np.ndarray:
    pts = np.vstack([xy, xy[:1]]) if closed else xy
    out = [pts[:1]]
    for a, b in zip(pts[:-1], pts[1:]):
        n = max(1, int(np.ceil(np.linalg.norm(b - a) / step)))
        t = np.linspace(0, 1, n + 1)[1:, None]
        out.append(a + (b - a) * t)
    return np.vstack(out)


def _simplify(xy: np.ndarray, tol: float) -> np.ndarray:
    """Ramer-Douglas-Peucker polyline simplification (iterative)."""
    keep = np.zeros(len(xy), dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, len(xy) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        a, b = xy[i], xy[j]
        ab = b - a
        L = np.hypot(*ab)
        seg = xy[i + 1:j] - a
        if L < 1e-9:
            d = np.hypot(seg[:, 0], seg[:, 1])
        else:
            d = np.abs(ab[0] * seg[:, 1] - ab[1] * seg[:, 0]) / L
        k = int(np.argmax(d))
        if d[k] > tol:
            m = i + 1 + k
            keep[m] = True
            stack += [(i, m), (m, j)]
    return xy[keep]


def _sharp_turns(xy: np.ndarray, tol: float = 12.0, min_angle_deg: float = 45.0) -> int:
    s = _simplify(xy, tol)
    if len(s) < 3:
        return 0
    v = np.diff(s, axis=0)
    h = np.arctan2(v[:, 1], v[:, 0])
    dh = np.abs((np.diff(h) + np.pi) % (2 * np.pi) - np.pi)
    return int(np.sum(dh > math.radians(min_angle_deg)))


def _tangents(closed_xy: np.ndarray) -> np.ndarray:
    t = np.roll(closed_xy, -1, axis=0) - np.roll(closed_xy, 1, axis=0)
    return t / np.maximum(np.linalg.norm(t, axis=1, keepdims=True), 1e-9)


def _remove_spurs(route: list) -> list:
    """Collapse immediate backtracks (... a, b, a ...) which show up as
    out-and-back spikes; repeat until none are left."""
    out = []
    for n in route:
        if len(out) >= 2 and out[-2] == n:
            out.pop()
        else:
            out.append(n)
    return out


class ShapeFitter:
    def __init__(self, G: nx.Graph, template: np.ndarray, target_m: float,
                 n_anchors: int = 32, deviation_m: float = 40.0,
                 reuse_penalty: float = 2.0, smooth: float = 1.0,
                 signal_penalty_m: float = 400.0):
        self.G = G
        self.template = template
        self.target = target_m
        self.n_anchors = n_anchors
        self.dev = deviation_m
        self.reuse_penalty = reuse_penalty
        self.smooth = smooth
        self.signal_penalty = signal_penalty_m
        self.is_signal = {n: d.get("signal", False) for n, d in G.nodes(data=True)}

        self.node_ids = np.array(list(G.nodes))
        self.node_xy = np.array([(G.nodes[n]["x"], G.nodes[n]["y"]) for n in self.node_ids])
        self.node_tree = cKDTree(self.node_xy)

        edges = list(G.edges(data=True))
        self.n_edges = len(edges)
        self.edge_mid = np.zeros((self.n_edges, 2))
        self.edge_dir = np.zeros((self.n_edges, 2))
        dense, dense_dir = [], []
        for u, v, d in edges:
            a = np.array((G.nodes[u]["x"], G.nodes[u]["y"]))
            b = np.array((G.nodes[v]["x"], G.nodes[v]["y"]))
            unit = (b - a) / max(d["length"], 1e-9)
            self.edge_mid[d["eid"]] = (a + b) / 2
            self.edge_dir[d["eid"]] = unit
            n = max(1, int(d["length"] // 20))
            dense.append(a + (b - a) * np.linspace(0, 1, n + 1)[:, None])
            dense_dir.append(np.repeat(unit[None], n + 1, axis=0))
        self.path_tree = cKDTree(np.vstack(dense))
        self.path_dir = np.vstack(dense_dir)
        sig_xy = self.node_xy[[self.is_signal[n] for n in self.node_ids]]
        self.signal_tree = cKDTree(sig_xy) if len(sig_xy) else None

    # ---------- geometry ----------
    def place(self, c: Candidate, pts: np.ndarray = None) -> np.ndarray:
        pts = self.template if pts is None else pts
        ct, st = math.cos(c.theta), math.sin(c.theta)
        R = np.array([[ct, -st], [st, ct]])
        return pts @ R.T * c.scale + (c.cx, c.cy)

    def width_of(self, c: Candidate) -> float:
        p = self.place(c)
        return float(np.ptp(p, axis=0).max())

    # ---------- stage 1: coarse ----------
    def coarse_score(self, c: Candidate) -> float:
        pts = self.place(c)
        d, idx = self.path_tree.query(pts, distance_upper_bound=400)
        ok = np.isfinite(d)
        d = np.minimum(d, 400)
        score = np.mean(np.minimum(d, 150)) + 400 * np.mean(d > 75)
        if self.smooth:
            # do nearby paths run along the outline, or across it?
            cos = np.abs(np.sum(_tangents(pts)[ok] * self.path_dir[idx[ok]], axis=1))
            score += 60 * self.smooth * np.mean(1 - cos) if ok.any() else 0
        if self.signal_tree is not None and self.signal_penalty:
            ds, _ = self.signal_tree.query(pts, distance_upper_bound=30)
            score += 0.2 * self.signal_penalty * np.mean(np.isfinite(ds))
        return float(score)

    def coarse_search(self, search_radius: float, grid_step: float,
                      rotations_deg, scale_factors):
        cands = []
        half = np.arange(0, search_radius + 1e-6, grid_step)
        r = np.concatenate([-half[:0:-1], half])  # symmetric, always includes 0
        for cx in r:
            for cy in r:
                if cx * cx + cy * cy > search_radius ** 2:
                    continue
                for rot in rotations_deg:
                    for f in scale_factors:
                        c = Candidate(cx, cy, math.radians(rot), self.target / f)
                        c.coarse = self.coarse_score(c)
                        cands.append(c)
        cands.sort(key=lambda c: c.coarse)
        return cands

    @staticmethod
    def pick_distinct(cands, k: int, min_sep: float):
        picked = []
        def distinct(a, b):
            return (math.hypot(a.cx - b.cx, a.cy - b.cy) >= min_sep
                    or abs(a.theta - b.theta) >= math.radians(15))

        for c in cands:
            if all(distinct(c, p) for p in picked):
                picked.append(c)
            if len(picked) >= k:
                break
        return picked

    # ---------- stage 2: routing ----------
    def _snap(self, p) -> int:
        """Nearest node to p, preferring junctions so anchors don't land on dead ends."""
        d, ii = self.node_tree.query(p, k=12)
        best, best_cost = None, math.inf
        for dist, i in zip(d, ii):
            if not np.isfinite(dist):
                continue
            deg = self.G.degree[self.node_ids[i]]
            cost = dist + (0 if deg >= 3 else 40 if deg == 2 else 400)
            if cost < best_cost:
                best, best_cost = self.node_ids[i], cost
        return best

    def route(self, c: Candidate) -> Candidate:
        placed = self.place(c)
        dense_tpl = _densify(placed, 10, closed=True)
        tpl_tree = cKDTree(dense_tpl)

        dist, ti = tpl_tree.query(self.edge_mid)
        pen = 1.0 + (dist / self.dev) ** 2
        if self.smooth:
            # penalise edges that run across the outline (staircase zigzags)
            cos = np.abs(np.sum(self.edge_dir * _tangents(dense_tpl)[ti], axis=1))
            pen *= 1.0 + self.smooth * (1.0 - cos)
        used = np.zeros(self.n_edges)
        rp = self.reuse_penalty
        sig, sp = self.is_signal, self.signal_penalty

        def weight(u, v, d):
            e = d["eid"]
            w = d["length"] * d["mult"] * pen[e] * (1.0 + rp * used[e])
            if sp and sig[v] and not sig[u]:
                w += sp
            return w

        idx = np.linspace(0, len(placed), self.n_anchors, endpoint=False).astype(int)
        anchors = [self._snap(p) for p in placed[idx]]
        # drop consecutive duplicates
        anchors = [a for i, a in enumerate(anchors) if a != anchors[i - 1]] or anchors[:1]

        route = [anchors[0]]
        for a, b in zip(anchors, anchors[1:] + anchors[:1]):
            if a == b:
                continue
            try:
                _, path = nx.bidirectional_dijkstra(self.G, a, b, weight=weight)
            except nx.NetworkXNoPath:
                continue
            for u, v in zip(path, path[1:]):
                used[self.G[u][v]["eid"]] += 1
            route.extend(path[1:])

        c.nodes = _remove_spurs(route)
        c.template_xy = placed
        self._evaluate(c, tpl_tree, dense_tpl)
        return c

    def _evaluate(self, c: Candidate, tpl_tree, dense_tpl):
        G = self.G
        length = 0.0
        counts = {}
        for u, v in zip(c.nodes, c.nodes[1:]):
            d = G[u][v]
            length += d["length"]
            counts[d["eid"]] = counts.get(d["eid"], 0) + 1
        reused = sum(G[u][v]["length"] for u, v in zip(c.nodes, c.nodes[1:])
                     if counts[G[u][v]["eid"]] > 1)
        xy = np.array([(G.nodes[n]["x"], G.nodes[n]["y"]) for n in c.nodes])
        dense_route = _densify(xy, 10, closed=False)
        flags = [self.is_signal[n] for n in c.nodes]
        c.signals = sum(1 for a, b in zip(flags, flags[1:]) if b and not a)
        c.turns_per_km = _sharp_turns(xy) / max(length / 1000, 1e-9)
        d1, _ = tpl_tree.query(dense_route)
        d2, _ = cKDTree(dense_route).query(dense_tpl)
        width = self.width_of(c)

        c.length = length
        c.repeat = reused / length if length else 1.0
        c.shape_err = float(0.5 * (d1.mean() + d2.mean()))
        c.shape_err_rel = c.shape_err / width
        len_err = abs(length - self.target) / self.target
        km = max(length / 1000, 1e-9)
        c.score = (10 * c.shape_err_rel + 5 * len_err + 1.0 * c.repeat
                   + 0.02 * self.smooth * c.turns_per_km
                   + (1.0 * c.signals / km if self.signal_penalty else 0.0))

    def refine(self, c: Candidate, iterations: int = 6, tol: float = 0.015) -> Candidate:
        """Rescale until routed length hits the target (secant steps on
        scale -> length, falling back to proportional scaling)."""
        best = None
        hist = []  # (scale, length)
        cur = c
        for _ in range(iterations):
            cur = self.route(cur)
            if cur.length > 0:
                hist.append((cur.scale, cur.length))
            if best is None or cur.score < best.score:
                best = cur
            if cur.length == 0 or abs(cur.length - self.target) / self.target < tol:
                break
            s = cur.scale * self.target / cur.length
            if len(hist) >= 2:
                (s0, l0), (s1, l1) = hist[-2], hist[-1]
                if abs(l1 - l0) > 1 and abs(s1 - s0) > 1:
                    sec = s1 + (self.target - l1) * (s1 - s0) / (l1 - l0)
                    if 0.7 * s < sec < 1.3 * s:
                        s = sec
            cur = Candidate(cur.cx, cur.cy, cur.theta, s, cur.coarse)
        return best


def _line_tangents(xy: np.ndarray) -> np.ndarray:
    t = np.gradient(xy, axis=0)
    return t / np.maximum(np.linalg.norm(t, axis=1, keepdims=True), 1e-9)


def _route_cum(G: nx.Graph, route: list) -> list:
    cum = [0.0]
    for u, v in zip(route, route[1:]):
        cum.append(cum[-1] + G[u][v]["length"])
    return cum


def remove_short_spurs(G: nx.Graph, route: list, max_m: float) -> list:
    """Collapse out-and-back spikes (... a, b, c, b, a ...) shorter than max_m
    one way. Longer ones are real out-and-back legs and stay."""
    i = 1
    while i < len(route) - 1:
        if route[i - 1] == route[i + 1]:
            k = 1
            while i - k - 1 >= 0 and i + k + 1 < len(route) and route[i - k - 1] == route[i + k + 1]:
                k += 1
            one_way = sum(G[u][v]["length"] for u, v in zip(route[i - k:i], route[i - k + 1:i + 1]))
            if one_way <= max_m:
                route = route[:i - k + 1] + route[i + k + 1:]
                i = max(1, i - k)
                continue
            i += k
        i += 1
    return route


class LineRouter:
    """Route along a hand-drawn line (open or closed) on the path network.

    Reuses a ShapeFitter's indexes (build it with any template). The edge cost grows quadratically with the
    distance from the line, and edges running across it cost extra, so the
    route hugs the sketch; anchors every `anchor_step` metres keep it moving
    forward in the drawn direction."""

    def __init__(self, fitter: "ShapeFitter"):
        self.f = fitter

    def route(self, pts: np.ndarray, closed: bool, corridor: float = 30.0, smooth: float = 1.0,
              signal_penalty: float = 400.0, reuse_penalty: float = 0.5, anchor_step: float = 250.0,
              max_loop_m: float = 400.0) -> list:
        f, G = self.f, self.f.G
        dense = _densify(pts, 10, closed=closed)
        tree = cKDTree(dense)
        dist, ti = tree.query(f.edge_mid)
        pen = 1.0 + (dist / corridor) ** 2
        if smooth:
            cos = np.abs(np.sum(f.edge_dir * _line_tangents(dense)[ti], axis=1))
            pen *= 1.0 + smooth * (1.0 - cos)
        used = np.zeros(f.n_edges)
        sig = f.is_signal

        def weight(u, v, d):
            e = d["eid"]
            w = d["length"] * d["mult"] * pen[e] * (1.0 + reuse_penalty * used[e])
            if signal_penalty and sig[v] and not sig[u]:
                w += signal_penalty
            return w

        seg = np.linalg.norm(np.diff(dense, axis=0), axis=1)
        cum = np.concatenate([[0.0], np.cumsum(seg)])
        n = max(2, int(round(cum[-1] / anchor_step)) + 1)
        at = np.searchsorted(cum, np.linspace(0, cum[-1], n)).clip(0, len(dense) - 1)
        # start and finish go to the nearest path; anchors prefer junctions
        anchors = [self._nearest(dense[0])] + [f._snap(p) for p in dense[at[1:-1]]] + \
                  [self._nearest(dense[-1]) if not closed else None]
        if closed:
            anchors[-1] = anchors[0]
        anchors = [a for i, a in enumerate(anchors) if i == 0 or a != anchors[i - 1]]

        route = [anchors[0]]
        for a, b in zip(anchors, anchors[1:]):
            try:
                _, path = nx.bidirectional_dijkstra(G, a, b, weight=weight)
            except nx.NetworkXNoPath:
                continue
            for u, v in zip(path, path[1:]):
                used[G[u][v]["eid"]] += 1
            route.extend(path[1:])
        route = remove_short_spurs(G, route, 150.0)
        return self._remove_small_loops(route, dense, cum, corridor, max_loop_m)

    def _remove_small_loops(self, route, dense, cum, corridor, max_loop_m):
        """Cut detours that leave a node and come back to it within max_loop_m
        (the little loops planners tend to add around waypoints) - unless the
        sketch itself passes that spot twice (a drawn loop or turnaround)."""
        G = self.f.G
        tree = cKDTree(dense)

        def sketch_passes_twice(n):
            p = (G.nodes[n]["x"], G.nodes[n]["y"])
            idx = tree.query_ball_point(p, max(2 * corridor, 40))
            if not idx:
                return False
            pos = np.sort(cum[idx])
            return pos[-1] - pos[0] > 150 and np.max(np.diff(pos)) > 100 if len(pos) > 1 else False

        changed = True
        while changed:
            changed = False
            rc = _route_cum(G, route)
            seen = {}
            for i, n in enumerate(route):
                j = seen.get(n)
                if (j is not None and not (j == 0 and i == len(route) - 1)
                        and rc[i] - rc[j] <= max_loop_m and not sketch_passes_twice(n)):
                    route = route[:j] + route[i:]
                    changed = True
                    break
                seen[n] = i
        return remove_short_spurs(G, route, 150.0)

    def _nearest(self, p) -> int:
        _, i = self.f.node_tree.query(p)
        return self.f.node_ids[i]
