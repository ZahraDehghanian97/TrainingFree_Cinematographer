#!/usr/bin/env python3
"""Score camera paths of one scene from their trajectory.json, ours and competitors' alike.

    $PY scripts/competitors/path_metrics.py --scene-dir video/pianist-long-aligned \
        --reference /media/external20/arian_fathi/work/longvideo/merged/stable_v3_v6 \
        --shots "ours-*" "lamp-*" --out <folder>

Every shot is sampled at the clip's frame times and measured against the same
scene: the man's track, the street (floor at y = 0), the source camera and the
static map. Nothing depends on which planner made the path.

Per shot (metres and degrees):
  viewChangeDeg        angle at the man between the source camera and this camera,
                       same frame; past ~90 deg the generator has to invent the view
  orbitDeg             signed turn of the camera around the man, start -> end, seen
                       from above; + = toward the source view's screen LEFT
  heightMetres         camera height above the street; belowStreetFrames
  distanceMetres       camera to man: start/end/min/max and spread (std / mean)
  collisionFrames      camera closer than --collision (default 0.5 m) to the man
  manInFrame           share of frames with his centre inside the image (5% margin);
                       offAxisDeg; imageHeight (his box height / image height) and its spread
  smoothness           rms jerk (m/s^3) and peak angular speed (deg/s)
  coverage             share of the image the static map reaches (coarse grid), this
                       camera vs the source camera at the same frame (optional)
"""

import argparse
import csv
import fnmatch
import json
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation, Slerp

CV_TO_GL = np.diag([1.0, -1.0, -1.0])


# ----------------------------------------------------------------------------
# scene
# ----------------------------------------------------------------------------

def load_scene(scene_dir):
    env_path = next(p for p in sorted((scene_dir / "environment").glob("*.json")) if p.name != "manifest.json")
    env = json.loads(env_path.read_text())
    subject = next(e for e in env["entities"] if e.get("layout", {}).get("role") == "subject")
    keys = subject["transform"]["position"]["keyframes"]
    kt = np.array([float(k["t"]) for k in keys])
    kv = np.array([k["value"] for k in keys], float)
    size = np.array(subject["transform"]["scale"]["keyframes"][0]["value"], float)
    scene_json = json.loads((scene_dir / "scene.json").read_text())
    mpu = float(scene_json["scale"]["metersPerUnit"])
    tracking = json.loads((scene_dir / "source" / "scene.tracking.json").read_text())
    samples = tracking["cameraTrajectory"]["samples"]
    st = np.array([float(s["t"]) for s in samples])
    sp = np.array([s["position"] for s in samples], float) * mpu      # same use as trajectory_to_vista4d.py
    sq = np.array([s["rotation"] for s in samples], float)
    intr = samples[0]["intrinsics"]
    fps = float(env["clock"].get("fpsHint", 24))
    n = int(tracking["source"]["frames"])
    times = np.arange(n) / fps
    return {
        "times": times, "fps": fps, "manSize": size,
        "man": np.stack([np.interp(times, kt, kv[:, j]) for j in range(3)], axis=1),
        "sourcePos": np.stack([np.interp(times, st, sp[:, j]) for j in range(3)], axis=1),
        "sourceRot": Slerp(st, Rotation.from_quat(sq))(np.clip(times, st[0], st[-1])).as_matrix(),
        "width": int(intr["imageSize"][0]), "height": int(intr["imageSize"][1]),
        "fxOverFy": float(intr["fx"]) / float(intr["fy"]),
        "sourceFovY": float(np.degrees(2 * np.arctan(float(intr["imageSize"][1]) / 2 / float(intr["fy"])))),
        "tracking": tracking, "mpu": mpu,
    }


def check_source_start(scene, scene_dir):
    """The source path must start where the shots' keyframes say (same world, metres)."""
    for kf in sorted((scene_dir / "shots").glob("*/keyframes.json")):
        start = next((k for k in json.loads(kf.read_text())["keyframes"] if k["id"] == "source-camera-start"), None)
        if start:
            gap = float(np.linalg.norm(np.array(start["position"]) - scene["sourcePos"][0]))
            if gap > 0.01:
                raise ValueError(f"source camera start differs from {kf} by {gap:.3f} m")
            return gap
    return None


def load_shot(path, times):
    doc = json.loads(path.read_text())
    s = doc["samples"]
    t = np.array([float(x["t"]) for x in s])
    p = np.array([x["position"] for x in s], float)
    q = np.array([x["rotation"] for x in s], float)
    fov = np.array([float(x.get("fovYDegrees", doc.get("intrinsics", {}).get("fovYDegrees", 50))) for x in s])
    tt = np.clip(times, t[0], t[-1])
    pos = np.stack([np.interp(tt, t, p[:, j]) for j in range(3)], axis=1)
    rot = Slerp(t, Rotation.from_quat(q))(tt).as_matrix()
    return pos, rot, np.interp(tt, t, fov)


# ----------------------------------------------------------------------------
# metrics
# ----------------------------------------------------------------------------

def angle(a, b):
    c = np.einsum("ij,ij->i", a, b) / np.maximum(np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1), 1e-12)
    return np.degrees(np.arccos(np.clip(c, -1, 1)))


def to_camera(pos, rot, points):
    """Points in camera axes (ours: x right, y up, looking down -Z), per frame."""
    return np.einsum("fji,fj->fi", rot, points - pos)


def image_xy(cam, fov, width, height, fx_over_fy):
    fy = (height / 2) / np.tan(np.radians(fov) / 2)
    fx = fy * fx_over_fy
    z = -cam[:, 2]
    return np.stack([width / 2 + fx * cam[:, 0] / z, height / 2 - fy * cam[:, 1] / z], axis=1), z, fy


def orbit_deg(pos, man):
    """Signed turn around the man seen from above; + = toward screen left of the start view."""
    a, b = (pos[0] - man[0])[[0, 2]], (pos[-1] - man[-1])[[0, 2]]
    # atan2(cross, dot) on (x, z) is + for a clockwise turn seen from above (+Y up),
    # and clockwise moves the camera toward -x, the start view's screen left.
    return float(np.degrees(np.arctan2(a[0] * b[1] - a[1] * b[0], a @ b)))


def path_metrics(pos, rot, fov, scene, collision):
    man, times = scene["man"], scene["times"]
    view_change = angle(scene["sourcePos"] - man, pos - man)
    dist = np.linalg.norm(man - pos, axis=1)
    cam = to_camera(pos, rot, man)
    xy, z, fy = image_xy(cam, fov, scene["width"], scene["height"], scene["fxOverFy"])
    w, h = scene["width"], scene["height"]
    inside = (z > 0) & (xy[:, 0] > 0.05 * w) & (xy[:, 0] < 0.95 * w) & (xy[:, 1] > 0.05 * h) & (xy[:, 1] < 0.95 * h)
    forward = -rot[:, :, 2]
    off_axis = angle(forward, man - pos)
    img_h = np.where(z > 0, scene["manSize"][1] * fy / np.maximum(z, 1e-6) / h, np.nan)
    dt = 1.0 / scene["fps"]
    jerk = np.diff(pos, n=3, axis=0) / dt ** 3
    rel = np.einsum("fji,fjk->fik", rot[:-1], rot[1:])
    ang_speed = np.degrees(Rotation.from_matrix(rel).magnitude()) / dt
    vis = img_h[inside]
    return {
        "viewChangeDeg": {"max": float(view_change.max()), "end": float(view_change[-1]),
                          "framesOver90": int((view_change > 90).sum())},
        "orbitDeg": orbit_deg(pos, man),
        "heightMetres": {"start": float(pos[0, 1]), "min": float(pos[:, 1].min()),
                         "median": float(np.median(pos[:, 1])), "end": float(pos[-1, 1])},
        "belowStreetFrames": int((pos[:, 1] < 0).sum()),
        "distanceMetres": {"start": float(dist[0]), "end": float(dist[-1]), "min": float(dist.min()),
                           "max": float(dist.max()), "spread": float(dist.std() / dist.mean())},
        "collisionFrames": int((dist < collision).sum()),
        "manInFrame": {"share": float(inside.mean()), "offAxisDegMax": float(off_axis.max()),
                       "offAxisDegMedian": float(np.median(off_axis)),
                       "imageHeightStart": float(img_h[0]) if np.isfinite(img_h[0]) else None,
                       "imageHeightEnd": float(img_h[-1]) if np.isfinite(img_h[-1]) else None,
                       "imageHeightSpread": float(vis.std() / vis.mean()) if vis.size > 1 else None},
        "smoothness": {"jerkRms": float(np.sqrt((jerk ** 2).sum(axis=1).mean())),
                       "angularSpeedDegPerSecMax": float(ang_speed.max())},
        "frames": int(len(times)),
    }


# ----------------------------------------------------------------------------
# coverage (static map in the reconstruction's world)
# ----------------------------------------------------------------------------

class Coverage:
    """Projects the static map into scene-world cameras.

    The map and the reconstruction cameras live in the tracker world (OpenCV
    axes, reconstruction units). scene.tracking.json gives trackerWorldToEnvironment;
    whether the scene world is then in units or metres is decided by checking the
    reconstruction's source cameras against the tracking file's (they must agree).
    """

    def __init__(self, reference, scene, points=150000, grid=(48, 28), seed=0):
        z = np.load(reference / "static_map.npz")
        pts = z["points"]
        if len(pts) > points:
            pts = pts[np.random.default_rng(seed).choice(len(pts), points, replace=False)]
        T = np.array(scene["tracking"]["coordinates"]["trackerWorldToEnvironment"], float)
        cams = np.load(reference / "global_reconstruction" / "cameras.npz")["cam_c2w"]
        n = min(len(cams), len(scene["sourcePos"]))
        env_units = (T[:3, :3] @ cams[:n, :3, 3].T).T + T[:3, 3]
        best = None
        for factor in (1.0, scene["mpu"]):
            gap = np.median(np.linalg.norm(env_units * factor - scene["sourcePos"][:n], axis=1))
            if best is None or gap < best[1]:
                best = (factor, gap)
        self.factor, self.gap = best
        rot_env = np.einsum("ij,fjk->fik", T[:3, :3], cams[:n, :3, :3]) @ CV_TO_GL
        self.rot_gap = float(np.median(angle(rot_env[:, :, 2], scene["sourceRot"][:n, :, 2])))
        self.ok = self.gap < 0.02 and self.rot_gap < 1.0
        self.points = ((T[:3, :3] @ pts.T).T + T[:3, 3]) * self.factor
        self.grid = grid
        self.scene = scene

    def share(self, pos, rot, fov, frames):
        out = []
        for f in frames:
            cam = (rot[f].T @ (self.points - pos[f]).T).T
            xy, z, _ = image_xy(cam, np.full(len(cam), fov[f]), self.scene["width"], self.scene["height"],
                                self.scene["fxOverFy"])
            keep = (z > 0.05) & (xy[:, 0] >= 0) & (xy[:, 0] < self.scene["width"]) & \
                   (xy[:, 1] >= 0) & (xy[:, 1] < self.scene["height"])
            gx = (xy[keep, 0] / self.scene["width"] * self.grid[0]).astype(int)
            gy = (xy[keep, 1] / self.scene["height"] * self.grid[1]).astype(int)
            hit = np.zeros(self.grid[::-1], bool)
            hit[gy, gx] = True
            out.append(hit.mean())
        return np.array(out)


# ----------------------------------------------------------------------------

def find_shots(scene_dir, patterns):
    names = sorted(p.parent.name for p in (scene_dir / "shots").glob("*/trajectory.json"))
    if not patterns:
        return names
    return [n for n in names if any(fnmatch.fnmatch(n, pat) for pat in patterns)]


def flat_row(name, m):
    return {
        "shot": name,
        "orbitDeg": round(m["orbitDeg"], 1),
        "viewChangeMax": round(m["viewChangeDeg"]["max"], 1),
        "framesOver90": m["viewChangeDeg"]["framesOver90"],
        "heightMin": round(m["heightMetres"]["min"], 2), "heightEnd": round(m["heightMetres"]["end"], 2),
        "distStart": round(m["distanceMetres"]["start"], 2), "distMin": round(m["distanceMetres"]["min"], 2),
        "distEnd": round(m["distanceMetres"]["end"], 2), "distSpread": round(m["distanceMetres"]["spread"], 3),
        "collisionFrames": m["collisionFrames"],
        "manInFrame": round(m["manInFrame"]["share"], 3),
        "offAxisMax": round(m["manInFrame"]["offAxisDegMax"], 1),
        "imageHeightSpread": None if m["manInFrame"]["imageHeightSpread"] is None else round(m["manInFrame"]["imageHeightSpread"], 3),
        "jerkRms": round(m["smoothness"]["jerkRms"], 2),
        "angSpeedMax": round(m["smoothness"]["angularSpeedDegPerSecMax"], 1),
        "coverage": None if "coverage" not in m else round(m["coverage"]["mean"], 3),
        "coverageVsSource": None if "coverage" not in m else round(m["coverage"]["ratioToSource"], 3),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scene-dir", type=Path, required=True)
    p.add_argument("--reference", type=Path, default=None, help="merged reference folder (static map); omit to skip coverage")
    p.add_argument("--shots", nargs="*", default=None, help="shot names or patterns (default: all with trajectory.json)")
    p.add_argument("--collision", type=float, default=0.5)
    p.add_argument("--coverage-stride", type=int, default=8, help="score coverage every Nth frame")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    scene = load_scene(args.scene_dir)
    gap = check_source_start(scene, args.scene_dir)
    cov = None
    if args.reference:
        cov = Coverage(args.reference, scene)
        print(f"coverage: map -> scene world x{cov.factor:.4f}, source cameras agree to {cov.gap:.4f} m / {cov.rot_gap:.3f} deg"
              + ("" if cov.ok else "  -> NOT consistent, coverage skipped"))
        if not cov.ok:
            cov = None
    frames = np.arange(0, len(scene["times"]), args.coverage_stride)
    source_fov = np.full(len(scene["times"]), scene["sourceFovY"])
    source_cov = cov.share(scene["sourcePos"], scene["sourceRot"], source_fov, frames) if cov else None

    shots = find_shots(args.scene_dir, args.shots)
    if not shots:
        raise SystemExit("no matching shots with trajectory.json")
    args.out.mkdir(parents=True, exist_ok=True)
    results, rows = {}, []
    for name in shots:
        pos, rot, fov = load_shot(args.scene_dir / "shots" / name / "trajectory.json", scene["times"])
        m = path_metrics(pos, rot, fov, scene, args.collision)
        if cov:
            c = cov.share(pos, rot, fov, frames)
            m["coverage"] = {"mean": float(c.mean()), "min": float(c.min()),
                             "sourceMean": float(source_cov.mean()),
                             "ratioToSource": float(c.mean() / max(source_cov.mean(), 1e-9))}
        results[name] = m
        rows.append(flat_row(name, m))
        r = rows[-1]
        print(f"{name:34s} orbit {r['orbitDeg']:+6.1f}  view<= {r['viewChangeMax']:5.1f}  h {r['heightMin']:.2f}..{r['heightEnd']:.2f}  "
              f"d {r['distStart']:.2f}/{r['distMin']:.2f}/{r['distEnd']:.2f}  hit {r['collisionFrames']:3d}  "
              f"inframe {r['manInFrame']:.2f}" + (f"  cov {r['coverage']:.2f}" if r["coverage"] is not None else ""))
    (args.out / "path_metrics.json").write_text(json.dumps(
        {"scene": str(args.scene_dir), "reference": str(args.reference) if args.reference else None,
         "sourceStartCheckMetres": gap, "collisionMetres": args.collision, "shots": results}, indent=2))
    with open(args.out / "path_metrics.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"\n{len(rows)} shots -> {args.out}/path_metrics.csv and .json")


if __name__ == "__main__":
    main()
