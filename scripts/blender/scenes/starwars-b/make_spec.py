#!/usr/bin/env python3
"""Measure shot B of the Star Wars clip and write the scene spec that scripts/blender/build_scene.py turns into Blender.

    python3 make_spec.py --video starwars.mp4 --output spec.json [--pose poseB.json]

No reconstruction model is used. The geometry comes from three image measurements and three stated assumptions:

  measured per frame                      assumption (in spec.assumptions, change them there)
  - horizon row (sand / mountain edge)     - shoulder width 0.36 m, nose 1.55 m, shoulder 1.335 m, belt 1.02 m
  - shoulder width + nose/shoulder rows    - she stands still; the camera dollies in at 1.1 m/s (sets the lens)
    (MediaPipe pose, until f329)           - flat ground to the horizon, ridges 2 km away
  - belt row (by eye, f341-f381)
  - background pan (phase correlation of the side strips)

Why these give a camera:
  - On flat ground the horizon crosses any upright person at the camera's height, so
        camera height = height of a body point + (its image row - horizon row) / (pixels per metre on her).
    Pixels per metre come from her shoulder width, so this needs no lens.
  - Distance = focal * 0.36 / shoulder width. Lens and distance are coupled (a featureless desert gives no parallax);
    the dolly-speed assumption breaks the tie: her 1/size falls linearly in time (constant dolly speed), slope * speed
    gives focal * 0.36. 1.1 m/s -> fx = 10822 px (about 210 mm on Super 35). Change dollySpeedMps to rescale.
  - Pitch from the horizon row: pitch_down = atan((cy - horizon) / fx). Pan from the background shift.

Who moves: the image only gives the camera-to-subject offset per frame. She stands still, so she is fixed at her
first-frame position and the camera moves by the opposite of the change in that offset (the dolly in, then the
pedestal down). The far mountains are unaffected: 8 m of dolly against 2 km moves them < 3 px.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import cv2
import numpy as np

FPS = 25.0
FIRST, LAST = 77, 382                 # shot B, source frame numbers (inclusive)
TOP, BOTTOM = 92, 627                 # letterbox crop: content rows of the 1280x720 file
WIDTH, HEIGHT = 1280, BOTTOM - TOP
CX, CY = WIDTH / 2, HEIGHT / 2
ASSUME = {"shoulderWidthM": 0.36, "noseHeightM": 1.55, "shoulderHeightM": 1.335, "beltHeightM": 1.02,
          "dollySpeedMps": 1.1, "subjectHeightM": 1.70, "ridgeDistanceM": 2000.0}
# belt rows read by eye from the letterbox-cropped frames (f341-f381: the pose model loses her once the face leaves)
BELT_ROWS = {341: 495, 349: 375, 357: 275, 365: 255, 373: 255, 381: 250}
POSE_VALID_UNTIL = 329                # last frame where the nose is in frame and the pose is trustworthy
DOLLY_UNTIL = 257                     # the camera dollies in until about f257, then stops (pedestal down from ~f325)


def read_frames(video: Path) -> list[np.ndarray]:
    capture, frames = cv2.VideoCapture(str(video)), []
    while True:
        ok, frame = capture.read()
        if not ok:
            return frames
        frames.append(frame[TOP:BOTTOM])


def horizon_row(frame: np.ndarray) -> int:
    """First row (from the top) where the side strips are sand for 15 rows in a row."""
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV).astype(int)
    b, _, r = (frame[..., c].astype(int) for c in range(3))
    sand = ((r - b) > 45) & (hsv[..., 2] > 140) & (hsv[..., 1] > 70)
    cols = np.r_[0:int(WIDTH * .12), int(WIDTH * .88):WIDTH]
    fraction = sand[:, cols].mean(1)
    for y in range(int(HEIGHT * .15), HEIGHT - 15):
        if fraction[y:y + 15].min() > 0.85:
            return y
    raise ValueError("no horizon found")


MOUNTAIN_COLUMNS = (900, 1080)       # reference-frame columns of sky + far mountain that she never covers
PAN_SEARCH_PX = (-20, 260)           # the background moves ~200 px left during the shot (camera pans right)
ANCHOR_FRAMES = (257, 325)           # stretch where the sand edge and the mountains move together


REFERENCE_FRAME = 300


def sky_edge(frame: np.ndarray, xs: np.ndarray) -> np.ndarray:
    """Row of the first non-sky pixel per column (the mountain silhouette against the bright sky)."""
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV).astype(int)
    sky = (hsv[..., 2] > 165) & (hsv[..., 1] < 90)
    return np.array([np.argmin(sky[:, x]) if not sky[:, x].all() else np.nan for x in xs], float)


def mountain_shift(frames: list[np.ndarray]) -> dict[int, tuple[float, float]]:
    """(dx, dy) of the far mountain silhouette in px against the reference frame, matched per frame (no drift).

    The mountains are kilometres away, so their image motion is camera rotation only: dx gives the pan, dy the tilt.
    Each frame is matched to the reference directly; integrating frame-to-frame shifts drifted ~30 px over the shot.
    The sand edge (horizon_row) is hazy and wanders 15-28 px against them, so it only anchors the absolute row.
    """
    x0, x1 = MOUNTAIN_COLUMNS
    xs = np.arange(0, WIDTH)
    reference = sky_edge(frames[REFERENCE_FRAME], xs)
    inner = np.arange(x0, x1, 2)
    out = {}
    for i in range(FIRST, LAST + 1):
        profile = sky_edge(frames[i], xs)
        best = None
        for shift in range(PAN_SEARCH_PX[0], PAN_SEARCH_PX[1] + 1):   # profile(x + dx) vs reference(x)
            moved = inner + shift
            ok = (moved >= 0) & (moved < WIDTH)
            diff = profile[moved[ok]] - reference[inner[ok]]
            diff = diff[~np.isnan(diff)]
            if len(diff) < 40:
                continue
            dy = float(np.median(diff))
            cost = float(np.mean(np.abs(diff - dy)))
            if best is None or cost < best[0]:
                best = (cost, float(shift), dy)
        out[i] = (best[1], best[2])
    return out


def smooth(values: np.ndarray, radius: int) -> np.ndarray:
    kernel = np.ones(2 * radius + 1) / (2 * radius + 1)
    padded = np.pad(values, radius, mode="edge")
    return np.convolve(padded, kernel, mode="valid")


def quat_mul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return [aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz]


def camera_rotation(pan_right_rad: float, pitch_down_rad: float) -> list[float]:
    """Environment frame (+Y up, camera looks along -Z): yaw about +Y, then pitch about the camera's +X."""
    yaw = [0.0, math.sin(-pan_right_rad / 2), 0.0, math.cos(-pan_right_rad / 2)]
    pitch = [math.sin(-pitch_down_rad / 2), 0.0, 0.0, math.cos(-pitch_down_rad / 2)]
    return quat_mul(yaw, pitch)


def ridge(frames: list[np.ndarray], views: dict[int, tuple[float, float]], fx: float, centre: list[float]) -> list[list[float]]:
    """Mountain silhouette placed 2 km from the reference camera (centre): the reference frame where she does not
    cover it, frame 77 elsewhere (the dolly between the two views is < 3 px at 2 km).

    views[frame] = (horizon row, pan in px against the reference). A column's world azimuth is its image azimuth plus
    the frame's pan, its elevation is measured from that frame's horizon row.
    """
    xs = np.arange(0, WIDTH, 8)
    elevations, azimuths = [], []
    for index, blocked in ((REFERENCE_FRAME, (440, 900)), (FIRST, (480, 640))):
        horizon, pan_px = views[index]
        tops = sky_edge(frames[index], xs)
        elevation = np.arctan((horizon - tops) / fx)
        elevation[(xs >= blocked[0]) & (xs <= blocked[1])] = np.nan
        elevations.append(elevation)
        azimuths.append(np.arctan((xs - CX) / fx) + np.arctan(-pan_px / fx))
    # one azimuth grid covering both views (the camera pans ~1 deg, so frame 77 sees further left)
    grid = np.arange(min(a.min() for a in azimuths), max(a.max() for a in azimuths), 8 / fx)

    def on_grid(az, el):
        inside = (grid >= az.min()) & (grid <= az.max())
        values = np.interp(grid, az, el)            # NaNs propagate from blocked columns
        values[~inside] = np.nan
        return values

    reference, other = on_grid(azimuths[0], elevations[0]), on_grid(azimuths[1], elevations[1])
    elev = np.where(np.isnan(reference), other, reference)
    good = ~np.isnan(elev)
    elev = np.interp(np.arange(len(elev)), np.flatnonzero(good), elev[good])
    elev = np.clip(smooth(elev, 1), 0.0, None)
    distance = ASSUME["ridgeDistanceM"]
    points = []
    for azimuth, e in zip(grid, elev):
        points.append([round(centre[0] + distance * math.sin(azimuth), 2), round(centre[1] + distance * math.tan(e), 2),
                       round(centre[2] - distance * math.cos(azimuth), 2)])
    return points


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--pose", type=Path, required=True, help="MediaPipe landmarks per frame (pose_landmarks.py)")
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args(argv)

    frames = read_frames(args.video)
    pose = {int(k): v for k, v in json.loads(args.pose.read_text()).items()}
    frame_ids = np.arange(FIRST, LAST + 1)
    sand_edge = np.array([horizon_row(frames[i]) for i in frame_ids], float)
    shift = mountain_shift(frames)
    mountain_dx = np.array([shift[i][0] for i in frame_ids])
    mountain_dx = mountain_dx - mountain_dx[0]       # pan 0 at the first frame: the start camera looks along -Z
    mountain_dy = np.array([shift[i][1] for i in frame_ids])
    anchor = (frame_ids >= ANCHOR_FRAMES[0]) & (frame_ids <= ANCHOR_FRAMES[1])
    # horizon row per frame = mountain-tracked tilt, placed at the sand edge where the two agree
    horizon = mountain_dy + np.median(sand_edge[anchor] - mountain_dy[anchor])

    # ---- subject size per frame (pose) -> lens from the constant dolly speed
    shoulder = np.array([abs(pose[i]["lsh"][0] - pose[i]["rsh"][0]) if i in pose and i <= POSE_VALID_UNTIL else np.nan
                         for i in frame_ids])
    dolly = (frame_ids >= FIRST) & (frame_ids <= DOLLY_UNTIL)
    t = (frame_ids - FIRST) / FPS
    slope = -np.polyfit(t[dolly & ~np.isnan(shoulder)], 1 / shoulder[dolly & ~np.isnan(shoulder)], 1)[0]
    fx = ASSUME["dollySpeedMps"] / slope / ASSUME["shoulderWidthM"]
    distance_fit = fx * ASSUME["shoulderWidthM"] * (1 / shoulder)

    # ---- camera height per frame: nose (pose) until f325, belt rows after
    height = np.full(len(frame_ids), np.nan)
    lateral = np.full(len(frame_ids), np.nan)
    for k, i in enumerate(frame_ids):
        if i in pose and i <= POSE_VALID_UNTIL:
            p = pose[i]
            ppm = shoulder[k] / ASSUME["shoulderWidthM"]
            height[k] = ASSUME["noseHeightM"] + (p["nose"][1] - horizon[k]) / ppm
            lateral[k] = ((p["lsh"][0] + p["rsh"][0]) / 2 - CX) / ppm
    standing_ppm = np.nanmedian(shoulder[(frame_ids > DOLLY_UNTIL) & (frame_ids <= POSE_VALID_UNTIL)]) / ASSUME["shoulderWidthM"]
    for i, row in BELT_ROWS.items():
        height[i - FIRST] = ASSUME["beltHeightM"] + (row - horizon[i - FIRST]) / standing_ppm
    known = ~np.isnan(height)
    height = np.interp(np.arange(len(height)), np.flatnonzero(known), height[known])
    height = smooth(height, 6)
    distance = np.where(np.isnan(distance_fit), np.nan, distance_fit)
    good = ~np.isnan(distance)
    distance = smooth(np.interp(np.arange(len(distance)), np.flatnonzero(good), distance[good]), 6)
    good = ~np.isnan(lateral)
    lateral = smooth(np.interp(np.arange(len(lateral)), np.flatnonzero(good), lateral[good]), 6)
    pitch_down = np.arctan((CY - smooth(horizon, 3)) / fx)
    pan_right = np.arctan(-smooth(mountain_dx, 3) / fx)

    # her offset from the camera, measured in the camera's view, turned into world axes with the camera's yaw
    psi = -pan_right                                  # yaw about +Y (positive = camera turned left)
    offset_x = lateral * np.cos(psi) - distance * np.sin(psi)
    offset_z = -lateral * np.sin(psi) - distance * np.cos(psi)
    # she stands still at her first-frame spot; the camera is wherever that offset puts it (dolly in, then pedestal)
    her_x, her_z = float(offset_x[0]), float(offset_z[0])
    cam_x, cam_z = her_x - offset_x, her_z - offset_z
    facing = math.degrees(math.atan2(float(np.mean(cam_x)) - her_x, float(np.mean(cam_z)) - her_z))  # toward the camera

    fy = fx
    camera, subject = [], []
    for k, i in enumerate(frame_ids):
        tt = round(float(t[k]), 4)
        camera.append({"t": tt, "sourceFrame": int(i),
                       "position": [round(float(cam_x[k]), 4), round(float(height[k]), 4), round(float(cam_z[k]), 4)],
                       "rotation": [round(v, 8) for v in camera_rotation(pan_right[k], pitch_down[k])],
                       "intrinsics": {"fx": round(fx, 2), "fy": round(fy, 2), "cx": CX, "cy": CY,
                                      "imageSize": [WIDTH, HEIGHT]}})
        subject.append({"t": tt, "position": [round(her_x, 4), ASSUME["subjectHeightM"] / 2, round(her_z, 4)],
                        "yawDegrees": round(facing, 3)})
    spec = {
        "schemaVersion": "1.0", "kind": "blenderSceneSpec", "sceneId": "starwars-b",
        "description": "A woman in light wrap clothing stands in a flat desert; the camera dollies in toward her, "
                       "stops, and lowers while she reaches for the weapon at her belt.",
        "source": {"video": args.video.name, "fps": FPS, "frames": [FIRST, LAST], "letterboxRows": [TOP, BOTTOM],
                   "imageSize": [WIDTH, HEIGHT]},
        "coordinates": {"upAxis": "+Y", "cameraForwardAxis": "-Z", "lengthUnit": "meter",
                        "origin": "ground point below the source camera at the first frame"},
        "assumptions": {**ASSUME, "fxPixels": round(fx, 1),
                        "focalMmSuper35": round(fx / WIDTH * 24.89, 1),
                        "note": "lens, distances and the dolly length scale together with dollySpeedMps; heights and angles do not"},
        "ground": {"y": 0.0, "size": round(2.2 * ASSUME["ridgeDistanceM"]), "surface": "sand"},
        "camera": {"id": "source_camera", "samples": camera},
        "subjects": [{"id": "subject_1", "label": "woman in light wrap clothing", "kind": "human",
                      "size": [0.5, ASSUME["subjectHeightM"], 0.3], "samples": subject}],
        "backdrop": [{"id": "ridge_1", "label": "distant mountain ridge (silhouette, assumed 2 km)",
                      "points": ridge(frames, {i: (float(horizon[i - FIRST]), float(mountain_dx[i - FIRST]))
                                              for i in (FIRST, REFERENCE_FRAME)}, fx,
                                      camera[REFERENCE_FRAME - FIRST]["position"])}],
        "measurement": {"horizonSource": "far-mountain tilt (columns %d-%d), anchored to the sand edge over frames %d-%d"
                                         % (*MOUNTAIN_COLUMNS, *ANCHOR_FRAMES),
                        "sandEdgeMinusHorizonPx": [round(float(v), 1) for v in (sand_edge - horizon)]},
        "vista4dWindow": {"sourceFrames": [325, 373], "t": [round((325 - FIRST) / FPS, 4), round((373 - FIRST) / FPS, 4)],
                          "note": "49 frames, the camera's pedestal down"},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(spec, indent=1))
    print(f"fx {fx:.0f} px ({spec['assumptions']['focalMmSuper35']} mm S35); camera height "
          f"{height.min():.2f}-{height.max():.2f} m; subject distance {distance.min():.1f}-{distance.max():.1f} m; "
          f"dolly {math.hypot(cam_x[-1], cam_z[-1]):.1f} m")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
