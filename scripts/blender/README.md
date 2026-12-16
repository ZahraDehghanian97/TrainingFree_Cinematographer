# Blender scenes from video (no reconstruction)

The environment and the source camera of a shot are recreated in Blender from image measurements, then exported in the
folder layout our optimizer already reads. No SpaTracker, no depth model. The optimizer's trajectory is meant for
Vista4D, in place of its camera UI (converter: `scripts/vista4d/`).

```
video ─► scenes/<scene>/make_spec.py ─► spec.json ─► build_scene.py ─► <scene>.blend + <scene>-static.glb
            (measurements + stated assumptions)            │
                                                           ├─► overlay.py / scenes/<scene>/check_room.py   accuracy check
                                                           └─► spec_to_environment.py ─► video/<scene>/  ─► npm run video:prompt
```

## Run it

Blender runs headless: any Python with the `bpy` module (`pip install bpy`) or `blender -b -P build_scene.py -- ...`.

```bash
S=scripts/blender/scenes/starwars-b
# 1. measurements -> spec (pose landmarks are cached in pose_landmarks.json; pose_landmarks.py regenerates them)
python3 $S/make_spec.py --video starwars.mp4 --pose $S/pose_landmarks.json --output $S/spec.json
# 2. Blender scene, static GLB, proxy renders for the check
python  scripts/blender/build_scene.py --spec $S/spec.json --out out/starwars-b --render-frames 77,160,257,325,349,373
# 3. accuracy (prints the error table, writes the overlay sheet)
python3 scripts/blender/overlay.py --spec $S/spec.json --video starwars.mp4 --renders out/starwars-b/renders \
        --output out/starwars-b/overlay.jpg --pose $S/pose_landmarks.json --belt 341:495,349:375,357:275,365:255,373:255
# 4. scene folder for the optimizer
python3 scripts/blender/spec_to_environment.py --spec $S/spec.json --glb out/starwars-b/starwars-b-static.glb --repo .
# 5. a camera path; --free-start lets the optimizer choose the first camera (default: pinned to the source camera)
npm run video:prompt -- --scene starwars-b --shot v1 --start 9.92 --shot-seconds 1.92 --free-start \
        --prompt "Slowly arc to her left while keeping her in frame."
```

## What is in the Blender scene

| collection | objects | notes |
|---|---|---|
| `environment_static` | `ground`, `ridge_*` (starwars-b), room boxes: walls, ceiling, furniture (severance-lobby) | boxes carry `role`, `label`, `approximate` as custom properties |
| `subjects` | `subject_1` (empty) + generic box mannequin, `subject_1_bounds` (wire box = optimizer bounds) | mannequin scaled to the box height |
| `cameras` | `source_camera`, keyframed location / rotation / lens every frame | Blender frame = source frame |

Coordinates: the spec and the environment are +Y up, camera looks along −Z, metres, origin on the ground below the first
source camera. Blender is Z-up, so points map `(x, y, z) → (x, −z, y)`; the GLB exporter maps back to Y-up.
`test_blender_scene.py` checks that Blender's camera puts points on the same pixels as the pinhole formula (within 0.05 px).

## starwars-b (shot B of the clip, source frames 77–382, 25 fps, letterbox rows 92–627)

How the camera was measured (details in `make_spec.py`):
- **Height:** on flat ground the horizon crosses an upright person at camera height. Her nose (MediaPipe pose) or belt
  (read by eye once the face leaves the frame) gives a known body height at a known image row; pixels per metre come
  from her shoulder width. No lens is needed for this.
- **Pitch and pan:** the far mountains on the right edge, matched against frame 300 frame by frame (no drift); the hazy
  sand edge only anchors the absolute horizon over frames 257–325, where both agree.
- **Lens and distance:** a featureless desert gives no parallax, so lens and distance are coupled. The tie is broken by
  assuming the camera dollies in at 1.1 m/s (her 1/size falls linearly during the dolly): fx = 10 822 px, about 210 mm
  on Super 35. Distances, the dolly length and the lens scale with that speed; heights and angles do not.
- **Who moves:** the image fixes only the camera-to-subject offset per frame. She stands still, so she is placed at her
  first-frame spot and the camera takes the whole change in that offset.

Result: she stands 16.8 m from the starting camera. The long-lens camera **dollies in about 7.9 m** (to about 9 m from her)
while panning right about 1°, stops around 10.2 s (f257), and then **lowers from 1.5 m to 1.0 m** between 13.0 and
14.6 s (a pedestal down with a slight tilt).

Accuracy (`overlay.py`, pixels in the 1280×535 frame):

| check | independent of the fit? | median | 90th pct / max |
|---|---|---|---|
| ridge vs mountains, right edge (used for pitch and pan) | no | 2.4 | 4.9 |
| ridge vs mountains, left edge | **yes** | 4.3 | 8.8 |
| nose / shoulders / belt rows | no (fitted) | 4.4 | max 15.8 |
| shoulder centre, horizontal | no (fitted) | 0.3 | max 0.6 |

Vista4D window: frames 325–373 (49 frames, environment t = 9.92–11.84 s), the pedestal down.

## severance-lobby (the Severance clip, source frames 117–195 of 609, letterbox rows 92–628)

```bash
S=scripts/blender/scenes/severance
# 1. person masks + pose (any Python with mediapipe, e.g. 3.11)
python  $S/pose_masks.py --video severance.mp4 --first 100 --last 418 --output-dir work/severance
# 2. measurements -> spec (OpenCV + SciPy; ~5 min; every stage is cached in the work folder)
python3 $S/make_spec.py --video severance.mp4 --work work/severance --output $S/spec.json --report
# 3. the room drawn through the recreated camera over the real frames
python3 $S/check_room.py --spec $S/spec.json --video severance.mp4 --output out/severance/check.jpg
# 4-5. Blender scene and the optimizer's scene folder, as for starwars-b
python  scripts/blender/build_scene.py --spec $S/spec.json --out out/severance --render-frames 125,150,170,184
python3 scripts/blender/spec_to_environment.py --spec $S/spec.json --glb out/severance/severance-lobby-static.glb --repo .
```

The clip is 24 fps material in a 30 fps file: one frame in five repeats. Repeats are dropped before any measurement;
Blender and spec frame numbers stay those of the 30 fps file.

How it was measured (no depth or reconstruction model; modules in `scenes/severance/`):
- **Lens** (`lines.py`): perpendicular room edges have vanishing points v1, v2 with (v1−c)·(v2−c) = −f². Found by RANSAC
  with no lens assumed: median 1010 px over 70 pairs; the agreement of all room lines with the box axes peaks at
  1065 px. Used: fx = 1065 px (62° horizontal).
- **Rotation** (`lines.py`, `camera.py`): each frame's segments are fitted to the room's three axes (52 of 64 frames
  anchored this way); a feature chain fills the blurred frames and picks the 90° branch; its drift is removed between
  anchors.
- **Position** (`matchmove.py`): background corners are tracked (KLT, each step checked against the known rotations),
  then cameras are placed by resection and refined by bundle adjustment: 462 points, reprojection 0.62 px median,
  3.6 px 90th percentile.
- **Scale**: the floor is the lowest triangulated point seen in 6+ frames (nothing lies below the floor); the camera
  starts right behind his head, so its height there is his head height, **assumed 1.72 m**. All distances scale with it.
- **Room** (`room.py`): measured in the same solve, so camera and room agree by construction. Side walls from wall bases
  projected onto the floor (z −3.26 / +3.55), back wall just behind the farthest points (x 7.34: clock, plant and chairs
  stand against it), ceiling 3.03 m from the walls' top edges, chairs and plant from point clusters, the clock from its
  dark disc (2.11 m up). `--report` prints every value with its support, and which ones fell back to a default.
- **Him** (`subject.py`): distance from his head width (0.19 m with hair) and shoulder-joint width (0.40 m), median of
  the two; direction from the measured camera. He walks out of the elevator from x 0.7 m to 3.6 m.

Result: the camera starts inside the elevator 0.3 m behind his head at 1.72 m, follows him through the doors
(threshold at x ≈ 0.67 m, f167) and out into the lobby (1.8 m by f184), then starts swinging round to his right.
Check: `check_room.py` draws the measured room and his box over the frames; clock, plant, chairs, light panel and the
lobby's corners land on their edges through the span.

Vista4D window: frames 125–184, 49 unique frames (t = 0.27–2.23 s): from behind him in the elevator as the doors open,
through the doorway. Feed Vista4D those 49 frames without the repeats (`spec.vista4dWindow.uniqueFrames`).

Why the span ends at f195: the camera then whips around him with heavy motion blur on blank white walls; no background
track survives the whip, so later frames (circling him, the elevator view, the corridor chase) can't be placed in this
room frame. Their rotation is measurable, their position is not.

## Limits

- severance-lobby: scale rests on the 1.72 m head-height assumption (±5–10 %); the table, elevator door (1.1 × 2.2 m)
  and the corridor through the left wall are approximate (`approximate: true` on those boxes).
- One subject, a generic mannequin; arms and hands are not animated.
- Background beyond the source view is not known: flat ground plus the observed ridge only.
- Lens, distances and the dolly length depend on the dolly-speed assumption (`spec.assumptions.dollySpeedMps`).
- Vista4D crops its input to 16:9 itself (from a 2.39:1 frame it keeps the central ~951 columns) during
  reconstruction; the target cameras use the reconstruction's own intrinsics, so the converter does no crop maths
  (`scripts/vista4d/`).
