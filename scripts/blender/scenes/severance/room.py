"""The lobby as boxes, measured from the same solve as the camera (metres; +Y up; origin on the floor under the
camera at source frame 150; axes = the room's walls).

measure() reads each dimension from the solved frames, searching only inside a window around the value read off the
footage by eye (DEFAULTS); if a measurement has too little support it falls back to the default and says so.
  side walls               horizontal edges below the horizon, projected onto the floor: the wall bases pile up
  back wall                just behind the farthest triangulated points (its base is hidden behind the chairs)
  ceiling                  top edges of the side and back walls, intersected with the measured wall planes
  light panel              horizontal edges above the horizon, projected onto the measured ceiling
  chairs, plant            clusters of triangulated points (0.3-0.9 m: chairs; 1.0-1.8 m: plant leaves)
  clock                    the dark disc on the back wall above his head, where his mask does not cover it
  elevator wall            where the camera crosses the door threshold (the door jambs leave the frame)
ASSUMED (not measurable in this shot): elevator door 1.1 x 2.2 m; the table (white, almost no texture) beside the
chairs; the corridor through the left wall, which only appears after the f186 swing (approximate, +-0.5 m).
"""
from __future__ import annotations

import cv2
import numpy as np

from lines import C, axes_in_camera, normals

DEFAULTS = {
    "H": 2.85, "X0": 0.8, "X1": 7.45, "Z0": -3.35, "Z1": 3.35,
    "panel": [4.2, 6.6, -1.68, 1.5],
    "chairs": [[5.75, -1.45], [7.05, -1.5], [5.85, 1.8], [7.05, 1.75]],
    "plant": [7.12, -2.3], "clock": [2.12, 0.1],                      # clock: height, z on the back wall
    "corridor": [3.25, 4.85, -9.15], "door": [1.1, 2.2], "threshold_frame": 167,
}
T = 0.15
WALL = (0.93, 0.94, 0.95, 1)
STEEL = (0.55, 0.58, 0.62, 1)
GREEN = (0.10, 0.33, 0.22, 1)


def _peak(values, weights, window, bin_m=0.05, min_weight=200.0):
    v, w = np.asarray(values), np.asarray(weights)
    sel = (v >= window[0]) & (v <= window[1])
    if w[sel].sum() < min_weight:
        return None, float(w[sel].sum())
    h, e = np.histogram(v[sel], bins=np.arange(window[0], window[1] + bin_m, bin_m), weights=w[sel])
    centre = e[np.argmax(h)] + bin_m / 2
    near = sel & (np.abs(v - centre) < bin_m * 2)
    return float(np.average(v[near], weights=w[near])), float(w[sel].sum())


def _horizontal_segments(frames, cams, rots, segs, fx, cx, cy, plane_y=None, wall=None):
    """Classified horizontal segments (along X or Z) intersected with a plane. plane_y: horizontal plane at that
    height (floor/ceiling). wall: (axis, value) vertical plane. Returns {'X': [(coord, w)], 'Z': [...]}."""
    out = {"X": [], "Z": []}
    for f in frames:
        c, R, L = cams[f], rots[f], segs[f]
        if len(L) == 0:
            continue
        n, w = normals(L, fx, cx, cy)
        d = np.abs(n @ axes_in_camera(R))
        k, ok = d.argmin(1), (d.min(1) < 0.01) & (w > 30)
        for i in np.flatnonzero(ok & (k != 1)):
            u, v = (L[i, 0] + L[i, 2]) / 2, (L[i, 1] + L[i, 3]) / 2
            r = R @ C @ np.array([(u - cx) / fx, (v - cy) / fx, 1.0])
            if plane_y is not None:
                if abs(r[1]) < 1e-3 or (plane_y - c[1]) / r[1] <= 0:
                    continue
                P = c + (plane_y - c[1]) / r[1] * r
            else:
                axis, value = wall
                if abs(r[axis]) < 1e-3 or (value - c[axis]) / r[axis] <= 0:
                    continue
                P = c + (value - c[axis]) / r[axis] * r
            if np.linalg.norm(P - c) > 12:
                continue
            if k[i] == 0:
                out["X"].append((P[2], P[1], P[0], w[i]))
            else:
                out["Z"].append((P[0], P[1], P[2], w[i]))
    return {key: np.array(val).reshape(-1, 4) for key, val in out.items()}


def measure(frames, cams, rots, pts, segs, images, masks, fx, cx, cy) -> tuple[dict, dict]:
    p = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    report = {}

    def take(name, value, support, fallback):
        report[name] = {"value": None if value is None else round(value, 3), "support": round(support),
                        "default": fallback, "used": "measured" if value is not None else "default"}
        return value if value is not None else fallback

    floor = _horizontal_segments(frames, cams, rots, segs, fx, cx, cy, plane_y=0.0)
    P = np.array(list(pts.values())) if pts else np.zeros((0, 3))
    # back wall: just behind the farthest triangulated points (clock, plant and chairs stand against it); the wall's
    # floor edge is mostly hidden behind the chairs, so its histogram peak is only reported as a check
    band = P[(P[:, 1] > 0.2) & (P[:, 1] < 2.5) & (np.abs(P[:, 2]) < 3.0)] if len(P) else P
    p["X1"] = take("back wall x", float(np.percentile(band[:, 0], 99)) + 0.1 if len(band) >= 50 else None,
                   len(band), DEFAULTS["X1"])
    report["back wall x (floor-edge check)"] = {"value": _peak(floor["Z"][:, 0], floor["Z"][:, 3], (6.5, 8.5))[0]}
    p["Z0"] = take("left wall z", *_peak(floor["X"][:, 0], floor["X"][:, 3], (-3.8, -2.9)), DEFAULTS["Z0"])
    p["Z1"] = take("right wall z", *_peak(floor["X"][:, 0], floor["X"][:, 3], (2.9, 3.8)), DEFAULTS["Z1"])
    tops = [_horizontal_segments(frames, cams, rots, segs, fx, cx, cy, wall=(2, p[z])) for z in ("Z0", "Z1")]
    back = _horizontal_segments(frames, cams, rots, segs, fx, cx, cy, wall=(0, p["X1"]))
    ys = np.r_[tops[0]["X"][:, 1], tops[1]["X"][:, 1], back["Z"][:, 1]]
    ws = np.r_[tops[0]["X"][:, 3], tops[1]["X"][:, 3], back["Z"][:, 3]]
    p["H"] = take("ceiling height", *_peak(ys, ws, (2.6, 3.1), min_weight=100.0), DEFAULTS["H"])
    ceil = _horizontal_segments(frames, cams, rots, segs, fx, cx, cy, plane_y=p["H"])
    d = DEFAULTS["panel"]
    p["panel"] = [take("panel x0", *_peak(ceil["Z"][:, 0], ceil["Z"][:, 3], (3.8, 4.6)), d[0]),
                  take("panel x1", *_peak(ceil["Z"][:, 0], ceil["Z"][:, 3], (6.2, 7.0)), d[1]),
                  take("panel z0", *_peak(ceil["X"][:, 0], ceil["X"][:, 3], (-2.0, -1.3)), d[2]),
                  take("panel z1", *_peak(ceil["X"][:, 0], ceil["X"][:, 3], (1.2, 1.9)), d[3])]
    chairs = []
    for i, (x, z) in enumerate(DEFAULTS["chairs"]):
        near = P[(P[:, 1] > 0.3) & (P[:, 1] < 0.9) & (np.hypot(P[:, 0] - x, P[:, 2] - z) < 0.6)]
        chairs.append([take(f"chair {i + 1} x", float(np.median(near[:, 0])) if len(near) >= 6 else None, len(near), x),
                       take(f"chair {i + 1} z", float(np.median(near[:, 2])) if len(near) >= 6 else None, len(near), z)])
    p["chairs"] = chairs
    x, z = DEFAULTS["plant"]
    near = P[(P[:, 1] > 1.0) & (P[:, 1] < 1.8) & (np.hypot(P[:, 0] - x, P[:, 2] - z) < 0.7)]
    p["plant"] = [take("plant x", float(np.median(near[:, 0])) if len(near) >= 4 else None, len(near), x),
                  take("plant z", float(np.median(near[:, 2])) if len(near) >= 4 else None, len(near), z)]
    p["clock"] = _clock(frames, cams, rots, images, masks, p["X1"], fx, cx, cy, report)
    f = min(cams, key=lambda g: abs(g - DEFAULTS["threshold_frame"]))
    p["X0"] = take("elevator wall x (camera at the threshold)", float(cams[f][0]), 1, DEFAULTS["X0"])
    p["door_z"] = float(cams[f][2])
    return p, report


def _clock(frames, cams, rots, images, masks, x_wall, fx, cx, cy, report):
    """Clock centre: in each frame, project the default position, take the dark-pixel centroid in a 50 px window
    (his mask excluded), and intersect that ray with the back wall. Median over frames."""
    y0, z0 = DEFAULTS["clock"]
    hits = []
    for f in frames:
        c, R = cams[f], rots[f]
        q = C @ R.T @ (np.array([x_wall, y0, z0]) - c)
        if q[2] <= 0:
            continue
        u, v = cx + fx * q[0] / q[2], cy + fx * q[1] / q[2]
        x1, y1 = int(u) - 50, int(v) - 50
        if x1 < 0 or y1 < 0 or x1 + 100 >= images[f].shape[1] or y1 + 100 >= images[f].shape[0]:
            continue
        g = cv2.cvtColor(images[f][y1:y1 + 100, x1:x1 + 100], cv2.COLOR_BGR2GRAY).astype(float)
        dark = (g < np.percentile(g, 8)) & ~masks[f][y1:y1 + 100, x1:x1 + 100]
        if dark.sum() < 30 or masks[f][y1:y1 + 100, x1:x1 + 100].mean() > 0.05:
            continue
        yy, xx = np.nonzero(dark)
        r = R @ C @ np.array([(x1 + xx.mean() - cx) / fx, (y1 + yy.mean() - cy) / fx, 1.0])
        if abs(r[0]) < 1e-3:
            continue
        P = c + (x_wall - c[0]) / r[0] * r
        hits.append(P[[1, 2]])
    if len(hits) >= 3:
        y, z = np.median(hits, 0)
        report["clock"] = {"value": [round(float(y), 3), round(float(z), 3)], "support": len(hits), "used": "measured"}
        return [float(y), float(z)]
    report["clock"] = {"value": None, "support": len(hits), "used": "default", "default": DEFAULTS["clock"]}
    return list(DEFAULTS["clock"])


def boxes(p: dict | None = None) -> list[dict]:
    p = p or {**DEFAULTS, "door_z": 0.05}
    H, X0, X1, Z0, Z1 = p["H"], p["X0"], p["X1"], p["Z0"], p["Z1"]
    cl, cr, cend = p["corridor"]
    dw, dh = p["door"]
    dz0, dz1 = p["door_z"] - dw / 2, p["door_z"] + dw / 2
    out = []

    def add(box_id, label, role, lo, hi, rgba, approximate=False):
        lo, hi = np.array(lo, float), np.array(hi, float)
        out.append({"id": box_id, "label": label, "role": role, "center": ((lo + hi) / 2).round(4).tolist(),
                    "size": (hi - lo).round(4).tolist(), "color": list(rgba), "approximate": approximate})

    add("wall_elevator_a", "Lobby wall with the elevator, left of the door", "wall", (X0 - T, 0, Z0), (X0, H, dz0), WALL)
    add("wall_elevator_b", "Lobby wall with the elevator, right of the door", "wall", (X0 - T, 0, dz1), (X0, H, Z1), WALL)
    add("wall_elevator_lintel", "Wall above the elevator door", "wall", (X0 - T, dh, dz0), (X0, H, dz1), WALL, True)
    add("wall_back", "Back wall with the clock", "wall", (X1, 0, Z0 - T), (X1 + T, H, Z1 + T), WALL)
    add("wall_right", "Right wall", "wall", (X0 - T, 0, Z1), (X1 + T, H, Z1 + T), WALL)
    add("wall_left_a", "Left wall, elevator side of the corridor", "wall", (X0 - T, 0, Z0 - T), (cl, H, Z0), WALL)
    add("wall_left_b", "Left wall, back side of the corridor", "wall", (cr, 0, Z0 - T), (X1 + T, H, Z0), WALL)
    add("ceiling", "Ceiling", "ceiling", (X0 - T, H, Z0 - T), (X1 + T, H + T, Z1 + T), WALL)
    x0, x1, z0, z1 = p["panel"]
    add("light_panel", "Ceiling light panel", "fixture", (x0, H - 0.03, z0), (x1, H, z1), (1.0, 1.0, 0.92, 1))
    add("corridor_wall_l", "Corridor wall", "wall", (cl - T, 0, cend), (cl, H, Z0 - T), WALL, True)
    add("corridor_wall_r", "Corridor wall", "wall", (cr, 0, cend), (cr + T, H, Z0 - T), WALL, True)
    add("corridor_end", "Corridor end wall", "wall", (cl - T, 0, cend - T), (cr + T, H, cend), WALL, True)
    add("corridor_ceiling", "Corridor ceiling", "ceiling", (cl - T, H, cend - T), (cr + T, H + T, Z0), WALL, True)
    add("elevator_car", "Elevator car", "wall", (X0 - T - 1.9, 0, p["door_z"] - 1.0), (X0 - T, 2.4, p["door_z"] + 1.0),
        STEEL, True)
    for i, (x, z) in enumerate(p["chairs"]):
        add(f"chair_{i + 1}", "Green lounge chair", "furniture", (x - 0.38, 0, z - 0.38), (x + 0.38, 0.78, z + 0.38),
            GREEN)
    (ax, az), (bx, bz) = p["chairs"][0], p["chairs"][2]
    tx = (ax + bx) / 2 + 0.85                                   # between the two chair pairs, toward the back wall
    add("table", "Low white table", "furniture", (tx - 0.4, 0, (az + bz) / 2 - 0.45),
        (tx + 0.4, 0.42, (az + bz) / 2 + 0.45), (0.97, 0.97, 0.97, 1), True)
    px, pz = p["plant"]
    add("plant", "Potted plant", "prop", (px - 0.22, 0, pz - 0.25), (min(px + 0.22, X1), 1.6, pz + 0.25),
        (0.20, 0.45, 0.20, 1))
    cy_, cz_ = p["clock"]
    add("clock", "Wall clock", "prop", (X1 - 0.04, cy_ - 0.18, cz_ - 0.18), (X1, cy_ + 0.18, cz_ + 0.18), (0.2, 0.2, 0.2, 1))
    return out


def wire_edges(box_list=None) -> list[tuple[int, np.ndarray, tuple[float, float]]]:
    """The 12 edges of every box as (axis, a point on the edge, extent along the axis), for overlays."""
    edges = []
    for b in box_list or boxes():
        lo = np.array(b["center"]) - np.array(b["size"]) / 2
        hi = np.array(b["center"]) + np.array(b["size"]) / 2
        for k in range(3):
            o = [j for j in range(3) if j != k]
            for a in (lo[o[0]], hi[o[0]]):
                for c in (lo[o[1]], hi[o[1]]):
                    P = np.zeros(3)
                    P[o[0]], P[o[1]] = a, c
                    edges.append((k, P, (float(lo[k]), float(hi[k]))))
    return edges


def explained(segs, R, c, fx, cx, cy, edge_list, gate=0.08, tol=0.01, margin=0.3) -> tuple[float, float]:
    """Segment length lying on a room edge: a segment classified to axis k counts if a model edge of that axis lies
    within `gate` metres of its interpretation plane and overlaps it along the axis."""
    if len(segs) == 0:
        return 0.0, 0.0
    n, w = normals(segs, fx, cx, cy)
    d = np.abs(n @ axes_in_camera(R))
    k, ok = d.argmin(1), d.min(1) < tol
    nw = (R @ C @ n.T).T
    hit = 0.0
    for i in np.flatnonzero(ok):
        for axis, P0, (lo, hi) in edge_list:
            if axis != k[i] or abs(nw[i] @ (P0 - c)) > gate:
                continue
            ts = []
            for u, v in ((segs[i, 0], segs[i, 1]), (segs[i, 2], segs[i, 3])):
                r = R @ C @ np.array([(u - cx) / fx, (v - cy) / fx, 1.0])
                e = np.zeros(3)
                e[axis] = 1
                w0 = c - P0
                a_, b_, dd, ee = r @ r, r @ e, r @ w0, e @ w0
                den = a_ - b_ * b_
                if abs(den) < 1e-9:
                    break
                ts.append((a_ * ee - b_ * dd) / den)
            if len(ts) == 2 and not (max(ts) < lo - margin or min(ts) > hi + margin):
                hit += w[i]
                break
    return float(hit), float(w.sum())
