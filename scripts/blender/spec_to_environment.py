#!/usr/bin/env python3
"""Turn a Blender scene spec into the scene folder our optimizer already reads (no SpaTracker, no reconstruction).

    python3 scripts/blender/spec_to_environment.py --spec spec.json --glb <scene>-static.glb [--repo .] [--video <mp4>]

Writes video/<scene>/ in the same layout as the video pipeline (scripts/video-paths.ts):
  environment/<scene>.json       EnvironmentV1: ground, backdrop model, room boxes (walls, furniture...), subject(s)
                                 with keyframed or fixed positions, anchors
  environment/manifest.json      the per-scene allowlist read by EnvironmentRepository
  environment/models/<scene>-static.glb   copy of the static model (ground + ridges) exported by build_scene.py
  source/scene.tracking.json     the source camera, so `buildStartPin` (pin-start-from-tracking.ts) works unchanged
  scene.json                     registry; metersPerTrackerUnitApplied = 1 because the spec is already in metres

Times: environment t = 0 is the spec's first source frame. Pure Python (no bpy), so it is unit-tested.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path


def entity_box(entity_id, label, role, purpose, position, size, color, rotation=(0, 0, 0, 1)):
    return {"id": entity_id, "label": label,
            "visual": {"type": "primitive", "shape": "box", "params": {"size": [1, 1, 1]}, "color": color},
            "bounds": {"type": "box", "min": [-0.5, -0.5, -0.5], "max": [0.5, 0.5, 0.5]},
            "layout": {"role": role, "purpose": purpose},
            "transform": {"space": "world", "position": list(position), "rotation": list(rotation), "scale": list(size)}}


def hex_colour(rgba) -> str:
    return "#" + "".join(f"{int(round(max(0.0, min(1.0, c)) * 255)):02x}" for c in rgba[:3])


def build_environment(spec: dict, model_url: str) -> dict:
    scene = spec["sceneId"]
    fps = spec["source"]["fps"]
    first, last = spec["source"]["frames"]
    duration = (last - first) / fps
    ground = spec["ground"]
    half = ground["size"] / 2
    entities = [
        {"id": "static_backdrop", "label": "Ground and distant backdrop (authored in Blender from the video)",
         "visual": {"type": "model", "url": model_url, "fitToBounds": False,
                    "fallback": {"type": "primitive", "shape": "box", "params": {"size": [0, 0, 0]}, "color": "#a6b8c7"}},
         "occlusion": {"transparent": True},
         "transform": {"space": "world", "position": [0, 0, 0], "rotation": [0, 0, 0, 1], "scale": [1, 1, 1]}},
        entity_box("static_floor", f"Flat ground ({ground.get('surface', 'ground')})", "floor",
                   "Authored ground plane at y=0; thickness is a display proxy",
                   (0.0, ground["y"] - 0.05, 0.0), (ground["size"], 0.1, ground["size"]), "#c49a66"),
    ]
    for box in spec.get("boxes", []):
        # each box is its own entity so the optimizer sees walls/furniture as solid (collision + occlusion)
        purpose = box.get("label", box["id"]) + (" (approximate)" if box.get("approximate") else " (measured)")
        entities.append(entity_box(box["id"], box.get("label", box["id"]), box.get("role", "prop"), purpose,
                                   box["center"], box["size"], hex_colour(box.get("color", (0.8, 0.8, 0.8)))))
    anchors = []
    for subject in spec["subjects"]:
        samples = subject["samples"]
        positions = [s["position"] for s in samples]
        # a subject that never moves is written as a fixed position, a moving one as keyframes
        position = list(positions[0]) if all(p == positions[0] for p in positions) else \
            {"interpolation": "linear", "extrapolation": "hold",
             "keyframes": [{"t": s["t"], "value": s["position"]} for s in samples]}
        entities.append({
            "id": subject["id"], "label": subject["label"],
            "visual": {"type": "primitive", "shape": "box", "params": {"size": [1, 1, 1]}, "color": "#efb564"},
            "bounds": {"type": "box", "min": [-0.5, -0.5, -0.5], "max": [0.5, 0.5, 0.5]},
            "layout": {"role": "subject", "purpose": f"Authored {subject.get('kind', 'subject')} proxy, keyframed from the video"},
            "transform": {"space": "world",
                          "position": position,
                          "rotation": [0, 0, 0, 1],
                          "scale": list(subject["size"])}})
        anchors.append({"id": f"{subject['id']}_center", "entityId": subject["id"], "label": subject["label"],
                        "localAnchor": [0, 0, 0],
                        "localBounds": {"type": "box", "min": [-0.5, -0.5, -0.5], "max": [0.5, 0.5, 0.5]}})
    reach = max(30.0, max(abs(v) for s in [*spec["subjects"], spec["camera"]] for k in s["samples"]
                          for v in (k["position"][0], k["position"][2])) * 1.5)
    return {
        "schemaVersion": "1.0", "kind": "environment", "id": scene, "promptExampleId": scene,
        "prompt": f"Environment authored in Blender from video ({spec.get('description', '')})".strip(),
        "clock": {"durationSeconds": round(duration, 6), "timeDomain": "playback", "fpsHint": fps},
        "coordinates": {"handedness": "right", "upAxis": "+Y", "cameraForwardAxis": "-Z", "lengthUnit": "meter",
                        "rotationOrder": "quaternion-xyzw", "metricScale": {"status": "calibrated", "metersPerUnit": 1}},
        "evaluation": {"distanceMetric": "boundsSurface", "epsilon": 0.001},
        "world": {"profile": "studio", "background": "#121a24",
                  "overviewCamera": {"position": [reach * 0.8, reach * 0.6, reach * 0.4], "target": [0, 1, -reach / 3]},
                  "grid": {"size": round(2 * reach, 3), "divisions": 20},
                  "ground": {"y": ground["y"], "size": [round(2 * half, 3), round(2 * half, 3)], "render": False,
                             "continuation": "none", "details": "authored", "surface": ground.get("surface", "concrete")}},
        "entities": entities,
        "semanticAnchors": anchors,
    }


def build_tracking(spec: dict) -> dict:
    return {"schemaVersion": "1.0", "kind": "authoredCameraTrack",
            "origin": "blender-scene-spec",
            "coordinates": {"upAxis": "+Y", "cameraForwardAxis": "-Z", "lengthUnit": "meter",
                            "rotationOrder": "quaternion-xyzw"},
            "assumptions": spec.get("assumptions", {}),
            "cameraTrajectory": {"samples": [
                {"t": s["t"], "sourceFrame": s.get("sourceFrame"), "position": s["position"], "rotation": s["rotation"],
                 "intrinsics": s["intrinsics"]} for s in spec["camera"]["samples"]]}}


def write_scene(spec: dict, glb: Path, repo: Path, video: str | None = None) -> Path:
    scene = spec["sceneId"]
    base = repo / "video" / scene
    (base / "environment" / "models").mkdir(parents=True, exist_ok=True)
    (base / "source").mkdir(parents=True, exist_ok=True)
    model_name = f"{scene}-static.glb"
    shutil.copyfile(glb, base / "environment" / "models" / model_name)
    environment = build_environment(spec, f"models/{model_name}")
    env_text = json.dumps(environment, indent=1) + "\n"
    (base / "environment" / f"{scene}.json").write_text(env_text)
    (base / "environment" / "manifest.json").write_text(json.dumps({
        "schemaVersion": "1.0", "kind": "environmentManifest",
        "environments": [{"id": scene, "promptExampleId": scene, "title": f"Blender · {scene}",
                          "prompt": environment["prompt"], "durationSeconds": environment["clock"]["durationSeconds"],
                          "url": f"/environments/{scene}.json"}]}, indent=2) + "\n")
    (base / "source" / "scene.tracking.json").write_text(json.dumps(build_tracking(spec), indent=1) + "\n")
    (base / "source" / "blender-spec.json").write_text(json.dumps(spec, indent=1) + "\n")
    registry = {"schemaVersion": "1.0", "kind": "videoScene", "sceneId": scene,
                "sourceEnvironmentId": f"blender_{scene}",
                "sourceEnvironmentSha256": hashlib.sha256(env_text.encode()).hexdigest(),
                "metersPerTrackerUnitApplied": 1,
                "description": spec.get("description", ""),
                "origin": "blender-scene-spec"}
    if video:
        registry["sources"] = {"video": video}
    (base / "scene.json").write_text(json.dumps(registry, indent=1) + "\n")
    return base


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--glb", type=Path, required=True)
    ap.add_argument("--repo", type=Path, default=Path.cwd())
    ap.add_argument("--video", help="absolute path of the source video on the machine that renders (stored in scene.json)")
    args = ap.parse_args(argv)
    base = write_scene(json.loads(args.spec.read_text()), args.glb, args.repo, args.video)
    print(f"wrote {base}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
