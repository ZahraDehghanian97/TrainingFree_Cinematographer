# Optimizer trajectory -> TTM inputs

`prepare_optimizer_view.py` turns the optimizer's `trajectory.json` into the folder that
Time-to-Move (`run-wan.sh --input-path`) expects:

    input/first_frame.png   frame 0 of the source video (TTM keeps it)
    input/motion_signal.mp4 the source scene re-rendered along the optimizer camera (RGB-D reprojection)
    input/mask.mp4          white = pixels the re-render supports (TTM re-injects them), black = to be generated
    input/prompt.txt        text prompt (override with --prompt-file)
    (+ camera_path.npz, contact_sheet.png, manifest.json, sparse_projection.mp4, source_reference.mp4 for checking)

It must live next to the supervisor's `prepare_pianist_novel_view.py` (it imports its renderer).

## One command (prompt -> video)
Shortest form, on the server (picks a unique shot name, runs in the background, logs to `logs/`):

    bash scripts/ttm/shot.sh the-pianist "Slowly orbit the pianist to his right, then settle on a close frame." --auto-lens

The same thing spelled out:

    python3 scripts/ttm/run_video_shot.py --scene the-pianist --shot arc-a --auto-lens \
        --prompt "Slowly orbit the pianist to his right, then settle on a close frame."
Runs the three stages below in order (`video:prompt`, `make_ttm_prompt.py`, the converter), then queues the supervisor's
`run_pianist_experiment.py` on a free GPU, and writes `video/<scene>/shots/<shot>/run.json` (prompt, models, tokens, CSL
hash, lens range, coverage, warnings, TTM settings, timings, git commit). Needs `video:register --video ... --frontend ...`
once per scene and `TTM_ROOT` (default the supervisor's TTM folder). Useful flags: `--skip-llm` (omit `--prompt`; reuse a
shot folder made on a machine with internet), `--skip-ttm` (inspect the inputs first), `--dry-run`, `--gpu-wait-mib`.
It never overwrites an existing `experiments/<scene>-<shot>/`; the supervisor's runner renders exactly 81 frames (5.0 s).
A `grant_access` PermissionError at the very end of the runner is tolerated when the video and comparison already exist.
Inspect first, then continue: run once with `--skip-ttm`, look at `contact_sheet.png` and `manifest.json` in the case's
`input/`, then continue the same shot with `--resume` (no `--prompt`): the inputs are reused if their manifest matches the
shot's trajectory, and the TTM generation starts. Via the wrapper: `SHOT=<name> bash scripts/ttm/shot.sh <scene> - --resume`.
Long runs: `nohup python3 scripts/ttm/run_video_shot.py ... > shot.log 2>&1 &`.

## Repo side - from a text prompt (the pin must use the same --start as the converter)
    npm run video:prompt -- --scene the-pianist --shot arc-a --auto-lens --prompt "Slowly orbit the pianist to his right."
    python3 scripts/ttm/make_ttm_prompt.py --scene-dir video/the-pianist --shot arc-a   # -> shots/arc-a/ttm_prompt.txt
    # copy video/the-pianist/shots/arc-a/{trajectory.json,ttm_prompt.txt} and video/the-pianist/scene.json to the server
    # (hand-written CSL instead of a prompt: `npm run video:pin` + `npm run video:optimize`, see video/README.md)

`video:prompt` plans 5.0 s by default = the 81 frames at 16 fps the converter renders ((81-1)/16 s). For another
length set `--shot-seconds S` and use `--frames S*16+1` below (and `--num-frames` for TTM: 49, 81 or 113).

## Server (dmla100), from /media/external20/morteza_abolghasemi/TTM
    E=experiments/pianist_right15_20261016
    python tools/prepare_optimizer_view.py \
      --video $E/source/the-pianist.mp4 --frontend $E/source/frontend.npz --sidecar $E/source/scene.tracking.json \
      --trajectory <path>/trajectory.json --scene-registry <path>/scene.json \
      --prompt-file <path>/ttm_prompt.txt \
      --output experiments/pianist_orbit25/input --start 0
    # inspect contact_sheet.png and manifest.json (coverage per frame) BEFORE the 70-minute run
    bash run-wan.sh --input-path experiments/pianist_orbit25/input \
      --output-path experiments/pianist_orbit25/ttm_orbit25.mp4 --num-frames 81 --num-inference-steps 50 \
      --tweak-index 2 --tstrong-index 5 --guidance-scale 3.5 --max-area 372736 --offload model --seed 0

## Safety checks (the script aborts rather than guess)
- trajectory frame 0 must coincide with the source camera (position/rotation tolerances) - otherwise the clip would jump;
- frame 0 re-render must reproduce the source frame (zero-motion reprojection error <= 1);
- trajectories with cuts (`cutBefore`) are rejected.

## Warnings (recorded in `manifest.json` under `warnings` and printed; the run still completes)
- low coverage: minimum per-frame coverage <= `--min-coverage` (0.25). Large arcs on a narrow lens leave most of the frame
  for TTM to generate. Add `--strict-coverage` to abort instead.
- the trajectory is longer than the clip: the end of the planned move is not rendered.
- the source aspect differs from the output (832x448 = 1.857) by more than 3%: the frame is stretched
  (e.g. forrest-gump 2.35). Geometry stays consistent, but TTM sees an anamorphic image.

## TTM text prompt (make_ttm_prompt.py)

Layout copied from the pianist prompts that worked: rich scene description, "Preserve the ... appearance, clothing,
expression and continuous movement.", one qualitative camera sentence (no numbers), "Realistic film texture ...".
The description is the part that matters: put 1-2 specific sentences in `video/<scene>/scene.json`
(`"description"`: subject appearance, clothing, setting, lighting; optional `"subjectRef": "him"`).
`--prompt-style soft|numeric|none` (driver and script) renders the same trajectory with different wording for comparison.
