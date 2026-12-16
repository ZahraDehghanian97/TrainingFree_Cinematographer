# Optimizer trajectory -> Vista4D

Vista4D (Eyeline) re-shoots a clip from a new camera path: it reconstructs the clip with Pi3X, renders that 4D point
cloud along the target cameras, and its video model fills in what the source never saw. Our part replaces its camera
UI: the optimizer plans the path in our scene, `trajectory_to_vista4d.py` turns it into Vista4D's camera file, and the
deployment's runner on dmla100 (`$VISTA4D_ROOT/tools/run_pianist.py`, 384p, 49 frames) renders and generates.

```
camera prompt ─► npm run video:prompt ─► shots/<shot>/trajectory.json (our scene, metres)
                                                   │
clip.mp4 ─► Pi3X reconstruction (reused) ──────────┤
                                                   ▼
                         trajectory_to_vista4d.py ─► vista4d/cameras_tfc.npz + .json + align.png
                                                   │
                run_pianist.py --camera-path  (or run_pianist_zoom.py with --allow-zoom)
                                                   ▼
                                 vista4d/<shot>.mp4 + comparison.mp4 + run.json
```

## One command (dmla100)

```bash
source /media/external20/morteza_abolghasemi/vista4d/env.sh
cd /media/external20/arian_fathi/TrainingFree_Cinematographer
mkdir -p logs
nohup "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_vista4d_shot.py --scene the-pianist --shot arc-a \
    --prompt "Slowly arc to his right while keeping him in frame." \
    --scene-prompt "A man in a tan jacket walks toward the camera through a ruined, deserted city street." \
    > logs/vista4d_arc-a.log 2>&1 < /dev/null &
```

- `--prompt` is the camera instruction (to the optimizer's LLM), any wording, like the TTM runner.
- Internet: the LLM step needs it and the script does **not** log in (it passes `--no-net2` to `video:prompt`). Log
  in in your own session before launching; you can log out once the log shows `=== camera:`. `--net2` lets
  `video:prompt` do its own login/logout as before.
- `--scene-prompt` is what the video shows (to Vista4D's video model). Default: `vista4dPrompt` or `description` in
  `video/<scene>/scene.json`.
- Lens, three modes. **Default:** the planner holds the source lens (`--auto-lens`); a remaining drift up to 2% of
  image size (`--lens-tolerance`, about +-0.3 deg at 15.4 deg) is held at the source lens with a warning, a bigger one
  stops the run at the camera step. **`--lock-lens`:** always render the source lens, whatever the plan did (camera
  position and rotation only). **`--allow-zoom`:** keep the planned zoom (see below). The two flags exclude each other.
- GPU memory (the cards are shared): `--max-vram-gib 16` caps inference's adaptive weight cache (uncapped, it grew to
  36 GiB and was crowded out by other jobs); `0` turns the adaptive cache off (fixed 6 GiB, slowest, smallest).
  `--min-free-gib 20` starts inference only on a card with that much free. `PYTORCH_ALLOC_CONF=expandable_segments:True`
  is set for the Vista4D step.
- `--resume` continues an interrupted shot: the same Vista4D run (finished stages and saved denoising steps are kept),
  the same camera file (not rewritten: a new file stamp would restart camera, render and inference), the scene prompt,
  seed and lens mode of the earlier `run.json`; then the copy and `comparison.mp4` as usual. A different
  `--scene-prompt` or `--seed` is refused, since generation would start over. Without `--resume` a used shot name is
  refused.
- `--skip-vista` stops after the camera file: check `vista4d/align.png` and the printed agreement, then run again
  with `--skip-llm` (reuses the trajectory) to render and generate. `--dry-run` prints the commands.
- `--shot` names the Vista4D run too (`tfc_<scene>_<shot>`); a used name is refused, nothing is overwritten.
- The generation is slow: 50 denoising steps of about 2.7 min each (about 2-2.5 h) with a 16-36 GiB cache; longer
  with a smaller cache or the fixed 6 GiB.

What you get in `video/<scene>/shots/<shot>/`: the shot files of `video:prompt`, `vista4d/cameras_tfc.npz` (+ its
report `.json`, `align.png`), `vista4d/<shot>.mp4`, `vista4d/comparison.mp4` (source | point cloud seen from our
camera | Vista4D), and `run.json` (prompts, frames, scale, warnings, commands, timings).

A ready shot made without the LLM is included for a first run: `video/the-pianist/shots/v4d-orbit` (a 16 degree arc to
his right, pinned at the clip's start, source lens):

```bash
nohup "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_vista4d_shot.py --scene the-pianist --shot v4d-orbit --skip-llm \
    --scene-prompt "A man in a tan jacket walks toward the camera through a ruined, deserted city street." \
    > logs/vista4d_v4d-orbit.log 2>&1 < /dev/null &
```

## Which frames: the clip and the shot window

`run_pianist.py` keeps the **centre 49 frames** of its input (Vista4D slices `(n-49)//2 ...`), and the shot must cover
exactly those. `pianist_s3/clip.mp4` is the first 132 frames of the scene's source video (1600x864, 23.976 fps), so the
reconstruction = source frames **41-89** (t = 1.71-3.71 s). Checked twice, independently: Pi3X's camera rotations
match ours best at a start of frames 37-41, and the man's mask in Vista4D's frames matches our subject box projected
through our camera best at frames 38-41 (2.9 px horizontally). The runner computes the window from the clip
(`--clip-first-source-frame`, default 0) and plans the shot from the first of these frames for 49 frames.

## A new clip (`new_clip.py`): our scene built from Pi3X

```bash
source /media/external20/morteza_abolghasemi/vista4d/env.sh
cd /media/external20/arian_fathi/TrainingFree_Cinematographer
export SCENE_MACHINE=/media/external20/arian_fathi/work/machine.json
nohup "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/new_clip.py --scene my-clip --video /path/film.mp4 --start 12.5 \
    --description "What the scene shows." --subject-label "the man in a tan jacket" \
    > logs/new_clip_my-clip.log 2>&1 < /dev/null &
```

1. **cut:** exactly 49 frames from `--start` into `<work_root>/<scene>/clip.mp4`.
2. **recon:** `recon_only.py` runs Vista4D's reconstruction (Pi3X + SAM 3, ~10 GiB) on that clip as
   `$VISTA4D_ROOT/runs/tfc_recon_<scene>`.
3. **scene:** `scripts/scene/pi3_scene.py` builds our scene from that reconstruction (below).
4. **register:** `npm run video:register` with the metres and `--description`; the scale basis goes into `scene.json`.
5. **link:** a `vista4d` block (clip, reconstruction run, first frame 0, 49 frames) in `video/<scene>/scene.json`.
   `run_vista4d_shot.py --scene <scene>` takes `--input`, `--recon-run` and `--clip-first-source-frame` from it.

No SpaTracker, no separate SAM 3 run, no VLM and no internet. `--description` becomes Vista4D's default scene prompt;
`--subject-label` is the main person's label (what the director's "him"/"her" binds to; default "Main person").
`--scene-builder spatracker` keeps the previous path (`build_scene.py`: VLM subjects, SpaTracker + SAM 3) for
comparison; TTM scenes still use it.

Why 49 frames: Vista4D's model takes exactly 49 and keeps the centre 49 of a longer clip. With a 49-frame clip our scene
and its reconstruction cover the same frames (the pianist needed frames 41-89 of a 132-frame clip). Each step resumes:
rerun the same command after a failure.

### `pi3_scene.py`: the scene from Vista4D's own reconstruction

One reconstruction for planning and for rendering: our scene IS Pi3X's world, rotated so the floor is y = 0 with +Y
up, and scaled to metres. The converter then needs no alignment estimate (below, "exact").

| Scene part | From Pi3X |
|---|---|
| source camera path and lens | `cameras.npz`, axes converted (OpenCV +Y down/+Z forward -> ours +Y up/-Z forward) |
| floor, up direction | RANSAC + least squares on static points below the cameras (normal within 25 deg of their down) |
| walls | up to three vertical planes among the remaining static points (thin boxes) |
| people | person mask x depth per 2D component, depth-filtered, linked over time; subject_1 = the longest track. Box = visible extent, centre half a body depth (0.3 m) behind the visible surface |
| metres | 1.75 m / median head-top height above the floor (frames with the head cut by the picture excluded), as `estimate_scale.py` |

It writes the same `scene.environment.json`, `scene.tracking.json` and `scale.json` as the SpaTracker pipeline (plus
`static_points.ply` to inspect), so registration, the optimizer, the pin and the shot runners are unchanged. It works
on a 49-frame `recon_and_seg` and on a long video's `global_reconstruction`. People only, for now (Vista4D's
reconstruction segments "person"); several people are separated by mask component and linked over time.

On the pianist reconstruction: camera 1.69 m above the floor (eye level), the man's head top 1.75 m, the frame's lower
edge at his mid-thigh as in the picture, 1.71 m from the camera with Pi3X's 29.5 deg lens. Planned arc + conversion:
source agreement 0.00 deg / 0.0000 units, no lens warnings. The old SpaTracker scene had him at 6.2 m with a 15.4 deg
lens: the two scenes agree on the picture but not on the lens, and Vista4D renders with Pi3X's.

### What `recon_only.py` changes in Morteza's runner (tell him)

It loads `$VISTA4D_ROOT/tools/run_pianist.py` unchanged (nothing copied or edited) and changes two things in memory:
`STAGES = ("recon",)`, so the stage loop ends after the reconstruction, and `save_state()` adds `"reconOnly": true`
and a note to the run's state file and sets `"final_video": null` on completion. The reconstruction command, its
inputs, GPU waiting, logs, resume and validation are the runner's own, so a later `--reuse-recon-from tfc_recon_<scene>`
recomputes and accepts its signature. Checked against the server copy of `run_pianist.py` (GPU parts stubbed): only
recon ran, the label was written, the reuse check accepted it and refused a different clip. Runs it creates:
`runs/tfc_recon_<scene>/`, `state/tfc_recon_<scene>.json`, `logs/tfc_recon_<scene>/` in the deployment.

## Long videos (Morteza's pipeline, our camera)

Morteza's long-video pipeline (`$VISTA4D_ROOT/longvideo/tools/stable_v3`) makes 10 s videos: 240 frames at 24 fps,
seven 49-frame windows starting at 0, 32, ..., 192 that share 17 frames. Pi3X + SAM 3 run per window, the windows are
aligned into one world (Sim(3) on the static overlap) and smoothed through the shared frames
(`preprocessed/global_reconstruction`, 240 frames); generation carries 5 latent positions from window to window
(latent continuation). His camera is a fixed 90-degree orbit made by `make_orbit()` in `prepare_stable_longvideo.py`;
these scripts give it the optimizer's camera instead.

```bash
# 1. the scene (once per clip): his raw run (cut + per-window reconstruction), his prepare, our scene from it
"$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/new_clip.py --scene my-long --video FILM --start S --long \
    --description "What the scene shows." --subject-label "the man"
#    or reuse an existing raw run:  ... --long --raw-run $VISTA4D_ROOT/longvideo/runs/<run>
# 2. a shot: one plan for the whole 10 s, converted, prepared and rendered (stops for inspection)
"$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_long_shot.py --scene my-long --shot orbit-a --prompt "..."
# 3. after checking the seven renders: generation (latent continuation) and his QA
"$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/run_long_shot.py --scene my-long --shot orbit-a --resume --generate
```

- **Frames.** His driver always takes the first 10 s of its input (nearest real frame to each i/24 s, center crop to
  672x384), so `new_clip.py --long` cuts 10.5 s from `--start` first. It then runs his prepare once, unchanged
  (`<work_root>/<scene>/long_reference`, CPU), and builds our scene with `pi3_scene.py` from that global
  reconstruction: our scene is the long video's own world, 240 frames.
- **Camera.** The plan starts at t = 0 and covers the whole video (no window shift). The global source cameras exist
  only after a prepare, so `run_long_shot.py` uses the scene's reference prepare (or runs one, `<run>/reference`), converts our
  trajectory against that reference (`--source-frames 0-239`, 240 cameras), and runs the prepare again through
  `long_camera.py`, which replaces only `make_orbit()`: each of our cameras is re-attached to this run's source camera
  of the same frame (`target_i = poses_i . reference_i^-1 . ours_i`), frame 0 is exact, the lens is his constant
  first-frame lens times our plan's zoom (none by default), and his subject-in-front check is repeated. Everything
  after (static map, window slicing, manifest, renders, generation) is his code, unchanged. Checked against his
  `geometry.make_orbit`: feeding his own orbit through the launcher returns it unchanged (2e-16) with his lens.
- **Where things go.** Raw runs (step 1) are written by his driver into `$VISTA4D_ROOT/longvideo/runs/tfc_long_<scene>`
  (his driver fixes that location); shot runs go to `/media/external20/arian_fathi/work/longvideo/runs/<scene>_<shot>`
  (`--run-root`). His tools, runtime and models are only read.
- **Cost.** Reference and prepare: CPU, minutes. Seven window renders: GPU, a few minutes each. Generation: the
  longest part (seven windows of 50 denoising steps); `--max-vram-gib` (default 16) and `--min-free-gib` (20) as for
  single shots.

## Zoom

`run_pianist.py` refuses camera files whose intrinsics differ from the reconstruction's, although Vista4D renders them.
With `--allow-zoom`:
1. `video:prompt` runs without `--auto-lens`, so the optimizer may change the field of view during the shot (the start
   is still pinned to the source lens);
2. the converter scales fx and fy by tan(fov_start/2) / tan(fov/2) (zoom about the principal point);
3. `run_pianist_zoom.py` launches the same `run_pianist.py` (loaded unchanged from `$VISTA4D_ROOT/tools`) with one
   check replaced: frame 0's pose and intrinsics still identical, principal point and fx/fy ratio unchanged on every
   frame, focal length within 1/4x-4x. GPU waiting, adaptive VRAM, resume and logs are the runner's own.

## How the cameras are mapped (`trajectory_to_vista4d.py`)

Our source camera (`source/scene.tracking.json`, positions x `metersPerTrackerUnitApplied` = metres) and Pi3X's
(`recon_and_seg/cameras.npz`, OpenCV axes, first camera = identity, arbitrary scale) are the same physical camera.

- **Exact** (a scene from `pi3_scene.py` of this same reconstruction: its tracking records the `cameras.npz` hash):
  k = 1 / metres per unit, and our source camera is Pi3X's, so the source agreement is 0. The estimates below are
  still computed and reported as a check.
- **Scale k** otherwise (Pi3X units per metre): from Pi3X's median depth inside the person mask against our subject's distance
  (box centre minus half its depth), the default, because our shots are framed on the subject and this puts him where
  Pi3X's point cloud has him. From the two source-camera paths (least squares) when there is no subject or depth.
  Both are reported.
- **follow-source** (default): the target's offset from our source camera, in that camera's own frame and scaled by k,
  is applied to Pi3X's source camera of the same frame: `c2w_i = A_i · S_k(B_i^-1 · T_i)`. Pi3X's own record of the
  source motion is kept, so a scale that fits the subject but not the camera travel causes no drift.
  `--alignment global` maps the whole path with one similarity fixed at frame 0. Both give the same cameras when the
  two reconstructions agree (tested).
- Frame 0 is written bit-exact; intrinsics are the reconstruction's (or zoomed, see above).

Report checks (`cameras_tfc.json`, printed): **source rotation agreement** (our source camera vs Pi3X's, per frame; a
few tenths of a degree is normal, several degrees means a wrong frame range), the pin error, both scales, and two lens
warnings: plan lens vs source lens, and Pi3X's lens estimate vs ours.

### What the pianist reconstruction showed (SpaTracker scene)

- Rotation agreement 0.72 deg median (1.0 max): the frame range is right.
- **Pi3X estimates a much wider lens than our scene** (fovY 29.5 vs 15.4 deg). As a result its world has different
  proportions: path scale 0.319 vs depth scale 0.171 (the depth ratio itself is steady, 0.171 +- 0.005 over the clip).
  With follow-source + depth scale the man stays where the plan frames him; distances along the view (an orbit radius,
  a dolly length) are only as right as Pi3X's lens. Which lens is right is not settled: both are model estimates.
- Reprojecting Pi3X's own colour + depth into our cameras keeps the man framed through the arc; the black areas are
  what the source never saw, which Vista4D generates.

## Tests

`python3 -m unittest discover -s scripts/vista4d -p "test_*.py"` (38 tests, no GPU): a synthetic reconstruction with a
known similarity is recovered; axes (right/up/back -> +X/-Y/-Z); the runner's own checks; zoom and unpinned starts
refused; follow-source = global when consistent; lens warnings; the window and timing on the real pianist scene; the
runner's commands with and without zoom and a dry run; the relaxed zoom check and the launcher's patch; the lens lock;
the reconstruction-only launcher, new_clip.py's commands and the scene.json block the shot runner reads.
