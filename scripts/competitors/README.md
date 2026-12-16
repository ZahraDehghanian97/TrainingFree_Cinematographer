# Competitor runs

Tools for running other methods on our clips with the same prompts, so their
results can be compared with ours.

## LAMP (CVPR 2026): text -> camera path

LAMP turns a sentence into a camera program with a fine-tuned Qwen2.5-VL-7B,
then into a camera path. `lamp/run_planner.py` runs its planner and its own
conversion scripts, and saves the cameras its video model would see.

Setup (once, on the server; everything stays under `$W`):

    source /media/external20/arian_fathi/work/competitors/lamp_env.sh
    source $W/lamp_venv/bin/activate
    uv pip install opencv-python-headless==4.11.0.86

Run (CPU is fine; about a few minutes per run):

    python scripts/competitors/lamp/run_planner.py --lamp-root $W/lamp --out-root $W/runs/lamp

- Prompts and the object sentence are in `lamp/prompts.json`.
- `--seeds 0 1 2` (default) runs each prompt three times; LAMP samples at temperature 0.2.
- `--only orbit_left` runs one prompt; finished runs are skipped unless `--overwrite`.
- `--threads 16` (default) limits CPU use on the shared server.

Each run folder holds what the planner wrote, LAMP's intermediate files,
`lamp_path.npz` (81 OpenCV world-to-camera matrices, the subject path, K) and
LAMP's own guide video `guide_81.mp4`.

Tests (no model needed): `python -m unittest scripts/competitors/lamp/test_run_planner.py`

### Placing LAMP's paths on our scene

`lamp_to_tfc.py` (our env, `$PY`) turns every run into a shot of the scene,
`shots/lamp-<prompt>-s<seed>-<mode>/trajectory.json`, in our planner's format:

    $PY scripts/competitors/lamp_to_tfc.py --scene-dir video/pianist-long-aligned --lamp-runs $W/runs/lamp

- `subject` mode: LAMP's camera offset from its imagined subject, applied to the real man's track.
- `world` mode: LAMP's camera motion played in the world from the source camera, ignoring the man.
- Both start exactly at the source camera, at the real distance, with our lens.
  `metadata.json` records the scale, the turn, the start shift and quick checks
  (camera height, distance to the man, how far he drifts off the view axis).

Render like any of our shots, without the planner:

    $PY scripts/vista4d/run_long_shot.py --scene pianist-long-aligned --shot lamp-orbit-left-s0-subject --skip-llm

Tests: `$PY -m unittest scripts/competitors/test_lamp_to_tfc.py`

## Path metrics (any planner)

`path_metrics.py` scores every shot of a scene from its `trajectory.json`
against the same man's track, street, source camera and static map:

    $PY scripts/competitors/path_metrics.py --scene-dir video/pianist-long-aligned \
        --reference /media/external20/arian_fathi/work/longvideo/merged/stable_v3_v6 \
        --shots "ours-*" "lamp-*" --out /media/external20/arian_fathi/work/competitors/metrics

Columns: orbit angle (+ = toward the start view's screen left), largest view
change from the source (past ~90 deg the generator invents), camera height,
distance to the man (start/min/end, spread), collision frames (< 0.5 m), share
of frames with the man in view, off-axis angle, framing steadiness, jerk,
angular speed, and coverage by the static map (also relative to the source camera).

Tests: `$PY -m unittest scripts/competitors/test_path_metrics.py`
