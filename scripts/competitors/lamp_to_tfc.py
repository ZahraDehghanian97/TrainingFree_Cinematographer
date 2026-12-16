#!/usr/bin/env python3
"""Place LAMP's camera paths on one of our scenes, as shots our pipeline renders.

Input: the run folders of lamp/run_planner.py (each with lamp_path.npz: LAMP's
81 OpenCV cameras and its imagined subject path, in LAMP's own units).
Output: video/<scene>/shots/lamp-<prompt>-s<seed>-<mode>/trajectory.json in the
same format our planner writes, so

    run_long_shot.py --scene <scene> --shot lamp-... --skip-llm

converts and renders it with exactly the code our own shots go through.

How a LAMP path is placed (all in the scene's metric world: metres, +Y up,
camera looking down -Z, floor at y = 0):

  time    LAMP's 81 frames span the whole shot: frame i -> t = i/80 * duration.
          Positions are interpolated with a cubic spline, rotations with slerp.
  turn    A = R_source(0) R_lamp(0)^T, so LAMP's first camera has the source
          camera's orientation.
  scale   s = |source(0) - man(0)| / |lamp_camera(0) - lamp_subject(0)|, so the
          first camera-to-man distance is the real one.
  modes   subject: camera(t) = man(t) + s A (lamp_camera(t) - lamp_subject(t)) + c
                   LAMP's offset from ITS subject, applied to the real man's track.
                   c is one constant shift that puts the first camera exactly on
                   the source camera (reported as startShiftMetres).
          world:   camera(t) = source(0) + s A (lamp_camera(t) - lamp_camera(0))
                   LAMP's camera motion played in the world, ignoring the man.
  lens    the source lens (LAMP assumes 60 degrees vertical; we keep ours so the
          renders are comparable with our shots).

LAMP gets the man's real track, the real start pose and the real scale for free;
metadata.json records all of it.
"""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
from scipy.interpolate import CubicSpline
from scipy.spatial.transform import Rotation, Slerp

CV_TO_GL = np.diag([1.0, -1.0, -1.0])     # OpenCV camera axes (y down, z forward) -> ours (y up, -z forward)


# ----------------------------------------------------------------------------
# reading
# ----------------------------------------------------------------------------

def load_lamp(npz_path):
    """LAMP cameras as (positions, camera-to-world rotations in OUR camera axes, subject)."""
    z = np.load(npz_path)
    c2w = z["c2w"]
    R = c2w[:, :3, :3] @ CV_TO_GL          # same camera, axes renamed: forward is now -Z
    return c2w[:, :3, 3].copy(), R, z["subject"].copy()


def track_sampler(entity):
    """man(t): linear interpolation of the entity's position keyframes, held at the ends."""
    keys = entity["transform"]["position"]["keyframes"]
    ts = np.array([float(k["t"]) for k in keys])
    vs = np.array([k["value"] for k in keys], float)
    order = np.argsort(ts)
    ts, vs = ts[order], vs[order]

    def at(t):
        t = np.atleast_1d(np.asarray(t, float))
        return np.stack([np.interp(t, ts, vs[:, j]) for j in range(3)], axis=1)
    return at


def load_scene(scene_dir, start_shot):
    env_files = sorted((scene_dir / "environment").glob("*.json"))
    env_path = next(p for p in env_files if p.name != "manifest.json")
    env = json.loads(env_path.read_text())
    subjects = [e for e in env["entities"] if e.get("layout", {}).get("role") == "subject"]
    if len(subjects) != 1:
        raise ValueError(f"expected one subject entity in {env_path}, found {len(subjects)}")
    key = json.loads((scene_dir / "shots" / start_shot / "keyframes.json").read_text())
    start = next(k for k in key["keyframes"] if k["id"] == "source-camera-start")
    return {
        "env": env, "envPath": env_path, "subject": subjects[0],
        "man": track_sampler(subjects[0]),
        "startPosition": np.array(start["position"], float),
        "startRotation": Rotation.from_quat(start["rotation"]).as_matrix(),
        "fov": float(start["fovYDegrees"]),
        "duration": float(env["clock"]["durationSeconds"]),
        "fps": float(env["clock"].get("fpsHint", 24)),
    }


# ----------------------------------------------------------------------------
# placing
# ----------------------------------------------------------------------------

def resample(p, R, obj, times, duration):
    """LAMP's frames spread evenly over [0, duration], resampled at `times`."""
    u = np.linspace(0.0, duration, len(p))
    pos = CubicSpline(u, p, axis=0)(times)
    sub = CubicSpline(u, obj, axis=0)(times)
    rot = Slerp(u, Rotation.from_matrix(R))(times).as_matrix()
    return pos, rot, sub


def place(lamp_p, lamp_R, lamp_obj, start_p, start_R, man_at, times, mode):
    """Camera positions and rotations in the scene world (see module docstring)."""
    A = start_R @ lamp_R[0].T
    lamp_dist = np.linalg.norm(lamp_p[0] - lamp_obj[0])
    real_dist = np.linalg.norm(start_p - man_at(times[:1])[0])
    if lamp_dist < 1e-9:
        raise ValueError("LAMP's first camera sits on its subject; no scale can be set")
    s = real_dist / lamp_dist
    if mode == "subject":
        raw = man_at(times) + s * (lamp_p - lamp_obj) @ A.T
        shift = start_p - raw[0]
        pos = raw + shift
    elif mode == "world":
        shift = np.zeros(3)
        pos = start_p + s * (lamp_p - lamp_p[0]) @ A.T
    else:
        raise ValueError(f"unknown mode {mode!r}")
    rot = A @ lamp_R
    return pos, rot, {"scale": s, "turn": A, "startShift": shift,
                      "lampStartDistance": lamp_dist, "realStartDistance": real_dist}


def derivatives(pos, times):
    v = np.gradient(pos, times, axis=0)
    return v, np.gradient(v, times, axis=0)


def path_checks(pos, rot, man):
    """Quick numbers for the shot's metadata (full metrics come later)."""
    to_man = man - pos
    dist = np.linalg.norm(to_man, axis=1)
    forward = -rot[:, :, 2]                       # camera looks down its -Z
    ahead = np.einsum("ij,ij->i", forward, to_man) / np.maximum(dist, 1e-9)
    off_axis = np.degrees(np.arccos(np.clip(ahead, -1, 1)))
    return {
        "cameraHeightMetres": {"min": float(pos[:, 1].min()), "max": float(pos[:, 1].max())},
        "belowFloorFrames": int((pos[:, 1] < 0).sum()),
        "distanceToManMetres": {"min": float(dist.min()), "max": float(dist.max()),
                                "start": float(dist[0]), "end": float(dist[-1])},
        "manOffViewAxisDegrees": {"median": float(np.median(off_axis)), "max": float(off_axis.max())},
        "manBehindCameraFrames": int((ahead <= 0).sum()),
    }


# ----------------------------------------------------------------------------
# writing
# ----------------------------------------------------------------------------

def trajectory_document(scene_id, duration, fov, times, pos, rot, action_id):
    v, a = derivatives(pos, times)
    quats = Rotation.from_matrix(rot).as_quat()          # x, y, z, w
    samples = [{"t": round(float(t), 9), "position": p.tolist(), "rotation": q.tolist(),
                "fovYDegrees": fov, "positionVelocity": vv.tolist(),
                "positionAcceleration": aa.tolist(), "actionId": action_id}
               for t, p, q, vv, aa in zip(times, pos, quats, v, a)]
    return {
        "schemaVersion": "1.0", "kind": "cameraTrajectory", "environmentId": scene_id,
        "clock": {"durationSeconds": duration, "timeUnit": "second"},
        "coordinates": {"handedness": "right", "upAxis": "+Y", "cameraForwardAxis": "-Z",
                        "lengthUnit": "meter", "rotationOrder": "quaternion-xyzw"},
        "intrinsics": {"projection": "perspective", "fovYDegrees": fov,
                       "aspectRatio": 16 / 9, "near": 0.05, "far": 1000},
        "orientation": {"mode": "quaternion"},
        "interpolation": {"position": "quinticHermite"},
        "samples": samples,
    }


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def shot_name(prompt_id, seed, mode):
    return f"lamp-{prompt_id.replace('_', '-')}-s{seed}-{mode}"


def convert(run_dir, scene, scene_dir, mode, overwrite):
    record = json.loads((run_dir / "run.json").read_text())
    prompt_id, seed = run_dir.parent.name, record["seed"]
    name = shot_name(prompt_id, seed, mode)
    out = scene_dir / "shots" / name
    if (out / "trajectory.json").exists() and not overwrite:
        return name, None
    duration, fps = scene["duration"], scene["fps"]
    times = np.arange(int(round(duration * fps)) + 1) / fps        # every frame time, 0 .. duration
    lp, lR, lo = load_lamp(run_dir / "lamp_path.npz")
    lp, lR, lo = resample(lp, lR, lo, times, duration)
    pos, rot, info = place(lp, lR, lo, scene["startPosition"], scene["startRotation"],
                           scene["man"], times, mode)
    out.mkdir(parents=True, exist_ok=True)
    scene_id = scene["env"]["id"]
    doc = trajectory_document(scene_id, duration, scene["fov"], times, pos, rot, f"lamp_{prompt_id}")
    (out / "trajectory.json").write_text(json.dumps(doc, indent=1))
    checks = path_checks(pos, rot, scene["man"](times))
    meta = {
        "schemaVersion": "1.0", "kind": "videoShotMetadata", "sceneId": scene_id, "shotId": name,
        "environmentId": scene_id, "origin": "competitor-lamp", "referenceType": "competitor-output",
        "measuredGroundTruth": False,
        "competitor": {
            "method": "LAMP (CVPR 2026)", "prompt": record["prompt"], "objectText": record["objectText"],
            "seed": seed, "cameraChain": record.get("cameraChain"), "placement": mode,
            "lampRun": str(run_dir), "lampPathSha256": sha256(run_dir / "lamp_path.npz"),
            "scaleMetresPerLampUnit": info["scale"], "turn": info["turn"].tolist(),
            "startShiftMetres": float(np.linalg.norm(info["startShift"])),
            "lampStartDistance": info["lampStartDistance"],
            "realStartDistanceMetres": info["realStartDistance"],
            "givenToLamp": ["man's real track (subject mode)", "source start pose", "real scale",
                            "our lens (LAMP assumes 60 deg)"],
            "tool": "tfc competitors/lamp_to_tfc",
        },
        "environmentSha256": sha256(scene["envPath"]),
        "checks": checks,
    }
    (out / "metadata.json").write_text(json.dumps(meta, indent=2))
    return name, meta


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scene-dir", type=Path, required=True, help="video/<scene>")
    p.add_argument("--lamp-runs", type=Path, required=True,
                   help="run_planner.py --out-root, or one <prompt>/seed<k> folder")
    p.add_argument("--modes", nargs="+", default=["subject", "world"], choices=["subject", "world"])
    p.add_argument("--start-shot", default="orbit-a",
                   help="any shot of the scene whose keyframes.json holds source-camera-start")
    p.add_argument("--overwrite", action="store_true")
    args = p.parse_args()

    scene = load_scene(args.scene_dir, args.start_shot)
    runs = ([args.lamp_runs] if (args.lamp_runs / "lamp_path.npz").exists()
            else sorted(r.parent for r in args.lamp_runs.glob("*/seed*/lamp_path.npz")))
    if not runs:
        raise SystemExit(f"no lamp_path.npz under {args.lamp_runs}")
    made = []
    for run in runs:
        for mode in args.modes:
            name, meta = convert(run, scene, args.scene_dir, mode, args.overwrite)
            if meta is None:
                print(f"skip {name} (exists; --overwrite to redo)")
                continue
            c = meta["checks"]
            print(f"{name}: scale {meta['competitor']['scaleMetresPerLampUnit']:.3f} m/unit, "
                  f"start shift {meta['competitor']['startShiftMetres']:.3f} m, "
                  f"height {c['cameraHeightMetres']['min']:.2f}..{c['cameraHeightMetres']['max']:.2f} m, "
                  f"man {c['distanceToManMetres']['min']:.2f}..{c['distanceToManMetres']['max']:.2f} m, "
                  f"off-axis max {c['manOffViewAxisDegrees']['max']:.0f} deg")
            made.append(name)
    if made:
        scene_id = args.scene_dir.name
        print("\nrender each (renders only; add --resume --generate later):")
        for name in made:
            print(f"  $PY scripts/vista4d/run_long_shot.py --scene {scene_id} --shot {name} --skip-llm")


if __name__ == "__main__":
    main()
