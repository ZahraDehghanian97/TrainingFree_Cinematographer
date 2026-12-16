# Video → scene → camera shot → TTM video

A fully automatic, training-free pipeline. You give it **a video** and **a sentence describing the camera move**; it
reconstructs the scene, plans a camera trajectory with an LLM director, and renders the new-viewpoint video with
Time-to-Move (TTM, Wan 2.2).

```
 video + sentence
        │
        ▼
┌───────────────────────── PART 1  build_scene.py  (once per video) ─────────────────────────┐
│ ingest ─► subjects ─► pipeline (8 stages) ─► scale ─► register                             │
│ cut      VLM names    frontend, tracking,     metres   video/<scene>/                      │
│ the clip what to      export, SAM 3 segment,  per unit (calibrated environment             │
│          segment      build, camera, verify,  from the + scene.json)                       │
│                       render                  floor                                        │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
        │                                  video/<scene>/ is ready
        ▼
┌───────────────────────── PART 2  shot.sh  (once per camera request) ───────────────────────┐
│ llm-trajectory ─► ttm-prompt ─► ttm-inputs ─► ttm-generate                                  │
│ director + optimizer text for   re-rendered   Wan 2.2 render (1-2 h,                        │
│ → trajectory.json the video     guide video   waits for a free GPU)                         │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
```

One scene can have many shots, so the expensive reconstruction runs once and every new camera request reuses it.

---

## 1. Quick start

Prerequisites are described in [§3](#3-setup-once-per-machine). Then, on the server:

```bash
cd /media/external20/arian_fathi/TrainingFree_Cinematographer
export SCENE_MACHINE=/media/external20/arian_fathi/work/machine.json
set -a; . ./.env; set +a

/var/tmp/net2-control-1029/net2 login              # once, by hand (the LLM steps need the AI Gateway)

# Part 1 - the scene (long: reconstruction; resumable)
nohup python3 scripts/scene/build_scene.py --scene my-clip \
  --video /path/film.mp4 --start 12 --seconds 5.5 \
  --prompt "the camera orbits the man" > /media/external20/arian_fathi/work/scenes/my-clip.log 2>&1 &

# Part 2 - a shot (1-2 h of GPU)
NET2_CMD= SHOT=s1 bash scripts/ttm/shot.sh my-clip "Slowly orbit the man to his right." --auto-lens
```

`NET2_CMD=` (empty) stops the shot script from touching your network login. See [§8](#8-network-rules).

---

## 2. What each part produces

| Part | Command | Main outputs |
|---|---|---|
| 1 | `scripts/scene/build_scene.py` | `<work_root>/<scene>/` (heavy files) and `video/<scene>/` (registered scene) |
| 2 | `scripts/ttm/shot.sh` | `video/<scene>/shots/<shot>/` (plan, trajectory, run record) and `<TTM_ROOT>/experiments/<scene>-<shot>/` (video) |

Folder layout:

```
<work_root>/<scene>/                     heavy files, outside git
  clip.mp4                               the cut clip: "the video" of the scene from here on
  subjects/subjects.json                 what SAM 3 searches for        (VLM output, editable)
  subjects/subjects.proposal.json        raw VLM answer, scene description, subject reference
  config-run-N.json                      generated pipeline config
  run-N/                                 one supervisor pipeline run
    frontend/frontend.npz                depth, camera poses, intrinsics per frame
    tracking/  exported/                 dense 3D point tracks
    segmentation/masks.npz               SAM 3 masks (+ preview images)
    scene/                               scene.environment.json, scene.tracking.json, verification, preview
  scale.json                             the scale estimate and its basis
  driver_state.json  driver.log          step markers (hash of inputs) and the full log

video/<scene>/                           registered scene (small files, in the repo tree)
  source/                                raw environment + tracking sidecar (never edited)
  environment/                           calibrated copy in metres + its manifest.json
  scene.json                             metres-per-unit, description, subjectRef, scale basis, sources, pipelineRun
  shots/<shot>/                          one folder per camera request (see Part 2)
```

---

## 3. Setup (once per machine)

1. **Repo:** `npm install` (Node 22+; the server has v24), Python 3 with `numpy`, `ffmpeg` and `ffprobe` on `PATH`.
2. **`.env`** (copy `.env.example`): `AI_GATEWAY_API_KEY` (Vercel AI Gateway), optional `NET2_CMD` (the lab network login
   program), `NET2_WAIT_SECONDS` (default 90), `AI_GATEWAY_BASE_URL`, `TTM_ROOT`.
3. **`package.json`** must contain the scripts `video:register` and `video:prompt`
   (`"video:prompt": "ts-node ./scripts/video-prompt.ts"`).
   **What each pipeline needs.** Vista4D shots (single and long) build their scenes from Pi3X and no longer use
   SpaTracker, the separate SAM 3 run or the VLM; only TTM still does.

   | Pipeline | Scripts | Needs |
   |---|---|---|
   | Vista4D single shots | `new_clip.py`, `run_vista4d_shot.py` | the Vista4D install (`$VISTA4D_ROOT`: its venv with `cv2`, `scipy`, `OpenEXR`; `tools/run_pianist.py`; `models/Pi3X`), `machine.json` with `work_root` only |
   | Vista4D long shots | `new_clip.py --long`, `merge_windows.py`, `run_long_shot.py` | the above + Morteza's long-video tools (`longvideo/tools/stable_v3`), his runtime repo; write access to `longvideo/runs/` only for new clips |
   | TTM | `scripts/ttm/`, `build_scene.py` | every `machine.json` key below (SpaTracker, SAM 2/3, handoff), the TTM root and its Wan model, the internet (VLM) |

   On the shared server: after `source $VISTA4D_ROOT/env.sh`, set `TMPDIR` to a folder of your own (`env.sh` points it
   at Morteza's).

4. **`machine.json`** - everything that belongs to the computer rather than to a scene. For Vista4D only, it can be just
   `{"work_root": "<your heavy-outputs folder>"}`. For TTM, create it from a working pipeline config, or copy a
   colleague's and change `work_root`:
   ```bash
   python3 scripts/scene/build_scene.py --init-machine-from <working config.json> \
     --handoff <spatracker_handoff dir> --work-root <heavy outputs dir> --machine machine.json
   export SCENE_MACHINE=$PWD/machine.json
   ```
   Keys: `python` (venv with torch + SpaTrackerV2), `extra_site_packages` (optional), `frontend_weights`,
   `tracker_weights`, `sam2_source`, `sam2_checkpoint` (only hashed, never used), `sam3_source` (folder that contains the
   `sam3` package), `sam3_checkpoint` (`sam3.pt`), `sam3_version` (`sam3`), `gpu`, `frontend_memory_gb`,
   `tracker_memory_gb`, `sam_memory_gb`, `max_walls`, `handoff` (the supervisor's `spatracker_handoff_*` folder),
   `work_root`.
5. **Check everything:** `python3 scripts/scene/check_setup.py --run-tests` - every file we delivered (by hash), the
   tools, the temp folder, and per pipeline its install and tests. `--path vista4d`, `--path long` or `--path ttm`
   checks only what that pipeline needs (a Vista4D-only machine passes without any SpaTracker path). Fix any `[FAIL]`.

---

## 4. Part 1 - `build_scene.py`

```
python3 scripts/scene/build_scene.py --scene NAME --video FILE [--start S --seconds N] [--prompt "..."] [options]
```

`NAME`: lowercase letters, digits and hyphens. It becomes both folder names. The clip should be about 5-6 s (132 frames
worked; the driver warns above 240).

### 4.1 Steps

| Step | What happens | Why |
|---|---|---|
| **ingest** | ffmpeg cuts `[start, start+seconds]` into `clip.mp4` (frame-accurate, no audio, H.264). | The reconstruction needs one depth map per frame; a short clip keeps GPU memory small. |
| **subjects** | `propose_subjects.py` sends 3 frames + your sentence to `openai/gpt-6.1-sol` (reasoning effort *high*) through the AI Gateway. It answers with, per subject: a short search **phrase** (≤ 5 words, e.g. "man in tan jacket"), a plainer **fallback phrase** (≤ 3 words, e.g. "man"), `instances` (`one` or `all`), a label, `kind` (`human`/`object`), `ground_contact`; plus a scene description and how to refer to the subject. Validated and saved as `subjects.json`. | SAM 3 is a *concept* segmenter: it needs words, not boxes. Short phrases ground reliably; over-described ones find nothing. |
| **pipeline** | `run_pipeline_sam3.py` runs the supervisor's eight stages (frontend → tracking → export → **segment** → build → camera → verify → render) with the segment stage replaced by SAM 3. Waits for free GPU memory first. | Gives depth, camera, 3D tracks, masks, a gravity-aligned scene with a fitted floor, walls and one 3D box per subject per frame. |
| **scale** | `estimate_scale.py` ([§4.3](#43-how-the-scale-is-estimated)). | The reconstruction has arbitrary units; the optimizer works in metres. |
| **register** | `npm run video:register` multiplies every length by the factor, writes `video/<scene>/`, validates with the repository's loader; then `scene.json` gets `subjectRef`, a `scale` block (method, floor status, per-subject numbers, warnings) and `pipelineRun`. | Makes the scene usable by the director, optimizer and TTM converter. |

### 4.2 Resume, reruns and exit codes

- Every step stores a hash of its inputs in `driver_state.json`. **Rerunning the same command skips finished steps and
  resumes the broken one.**
- If the clip, the subjects or the machine settings change, the supervisor's pipeline cannot resume (it snapshots its
  inputs), so the driver starts `run-N+1` and keeps the old run. `--from <step>` forces that step and later ones;
  `--from pipeline` makes a fresh run.
- GPU: before the pipeline it waits until the largest stage cap is free (`--gpu-wait-mib` to override, `--wait-hours`
  limit). After a CUDA out-of-memory failure it waits again and resumes (`--retries`, default 2). Any other error stops.
- `--review` stops after *subjects* (exit 3) so you can read or edit `subjects.json`; run again without it to continue.
- `--frames N` cuts exactly N frames from `--start` instead of `--seconds` (49 for a Vista4D scene: see
  `scripts/vista4d/README.md`, "A new clip").
- `--meters-per-unit F` overrides the estimate; `--description "..."` overrides the VLM's scene description;
  `--dry-run` prints the plan only.

| Exit code | Meaning |
|---|---|
| 0 | scene ready |
| 1 | a step failed (the log path and the last lines are printed) |
| 2 | bad input (scene name, missing video, missing `machine.json`, ...) |
| 3 | stopped for review (`--review`) |
| 4 | no scale estimate possible - rerun with `--meters-per-unit F`; finished steps are kept |

### 4.3 How the scale is estimated

The reconstruction fits a floor plane and rotates the scene so the floor is at **y = 0** and **+Y is up**. The top of a
standing person's head is then `raw box centre.y + raw box size.y / 2`. That number does not depend on how much of the
body is cropped by the frame, because the floor is a separate plane:

```
metersPerUnit = 1.75 m / median over frames of (head-top height above the floor, in scene units)
```

- It uses the **raw per-frame measurements** (`rawMeasurementCenter/Size`), not the exported box (a constant
  high-quantile proxy with a 10 % margin that inflates the top by ~5 %).
- Frames where the person's mask touches the top rows of the picture are dropped (a clipped head looks shorter).
- Only subjects that are `human` **and** in ground contact count; several people → the median, with a warning if they
  disagree by more than 25 %.
- Warnings (the value is still used): head height varies > 15 % between frames; the bottom of the measurement is below
  the floor. Everything is recorded in `scale.json` and `video/<scene>/scene.json`.
- **No estimate** (exit 4) when there is no usable floor fit, no raw measurements, no standing person, or too few usable
  frames. Nothing is guessed silently.
- Why not "the visible box is 1.75 m": a subject cropped at the knees is only ~75 % of a person, so that rule overshoots
  by about 10 % or much more. (The earlier hand-chosen 15.2 was exactly 1.75 ÷ the cropped box height.)

On the test clip the estimate is **13.75 m/unit** (range 13.07-14.47 over frames) and reproduced to within 0.05 % in a
second full run. The registered man then walks at 1.47 m/s, a normal pace.

---

## 5. Part 2 - `shot.sh`

```
bash scripts/ttm/shot.sh <scene> "<camera request>" [--auto-lens] [other run_video_shot.py flags]
```

| Step | What happens |
|---|---|
| **llm-trajectory** | `npm run video:prompt`: the director LLM turns your sentence into a camera plan (CSL), grounded to the scene's subjects, a timeline, and the **optimizer** produces `trajectory.json` (91 samples), pinned to start exactly at the real source camera. `--auto-lens` holds the source field of view. |
| **ttm-prompt** | `make_ttm_prompt.py` writes the text prompt from the scene description, `subjectRef` and the plan. |
| **ttm-inputs** | `prepare_optimizer_view.py` re-renders the source video along the new camera (RGB-D reprojection) into `first_frame.png`, `motion_signal.mp4`, `mask.mp4`; prints the **valid-pixel fraction per frame**. It aborts rather than guess if frame 0 does not coincide with the source camera, if the zero-motion re-render does not reproduce the source frame (error ≤ 1), or if the trajectory has cuts. |
| **ttm-generate** | the supervisor's `run_pianist_experiment.py` (Wan 2.2 I2V) renders exactly 81 frames (5 s at 16 fps). It queues until a GPU has `--gpu-wait-mib` free (default 40960). 48 denoising steps: about 70 min on a quiet GPU, about 2 h on the shared one (152 s/step measured); the step counter is in the experiment's `ttm.log`. |

- **Vista4D scenes are built from Pi3X** (`scripts/scene/pi3_scene.py`, called by `scripts/vista4d/new_clip.py`): the
  scene comes from Vista4D's own reconstruction (cameras, depth, person masks), not from SpaTracker, so planning and
  rendering share one world. The SpaTracker pipeline (`build_scene.py`) stays for TTM scenes. See
  `scripts/vista4d/README.md`.
- **Shot window** (`video:prompt --start S --shot-seconds L`): the director plans the shot from 0; its plan is moved to
  scene time `[S, S + L]` before the optimizer (`shiftToWindow`: every absolute time + S). Distance/velocity event
  triggers are searched from S, so "when he stops" is the first stop inside the shot (a condition already true at S
  fires at S), and the scene's authored events are given to the director in shot time (outside the window dropped,
  overlapping ones clamped). A window from 0 behaves as before. `optimize-video-environment.ts --start S` searches events
  from S too (a hand-written CSL is already in scene time). Event-triggered actions' resolved starts are recorded in
  `metadata.json` (`options.eventActionStartSeconds`).
- Shot name: `SHOT=<name>`; otherwise `p-MMDD-HHMMSS`. Shots are never overwritten.
- Runs in the background and logs to `logs/<scene>-<shot>.log`; `FOREGROUND=1` stays attached.
- **Inspect first, render later:** `--skip-ttm` stops after the inputs (check `contact_sheet.png`, `manifest.json`,
  coverage); then `SHOT=<name> bash scripts/ttm/shot.sh <scene> - --resume` continues with the render.
- Outputs: `video/<scene>/shots/<shot>/` has `trajectory.json`, `csl.json`, `director-draft.json`, `binding.json`,
  `timeline.json`, `ttm_prompt.txt`, `llm.json` (models, tokens), `metadata.json` (lens range, start-pin error, warnings)
  and `run.json` (written when the run ends: `status`, `failedStep`, timings, settings). The video is in
  `<TTM_ROOT>/experiments/<scene>-<shot>/` (the log's last lines print `video:` and `comparison:`); progress of a running
  render is in that folder's `ttm.log`.
- Coverage: the fraction of pixels the re-render supports falls as the camera moves away (≈0.40 at the end of the orbit
  on the test scene). TTM generates the rest. A minimum at or below `--min-coverage` (0.25) is recorded as a warning;
  add `--strict-coverage` to abort instead. Other recorded warnings: the trajectory is longer than the clip, and a source
  aspect ratio that differs from the 832x448 output by more than 3 % (the frame is stretched, e.g. a 2.35 film).

---

## 6. Design decisions (and why)

- **SAM 3 with text phrases instead of SAM 2.1 with boxes.** The VLM only has to produce words; no coordinates to
  hallucinate. `instances: "one"` takes the track with the highest summed probability; `"all"` takes their union.
- **No candidate-picking step.** Fewer moving parts; a human can still `--review` the phrases.
- **Gates instead of silent errors.** SAM 3 finding nothing is a hard error naming the phrase (the fallback phrase is tried
  first); presence below 60 % of frames is a hard error; empty masks, > 80 % area and sudden area jumps are recorded as
  diagnostics in `mask_metadata.json`.
- **The supervisor's pipeline is wrapped, never edited.** `run_pipeline_sam3.py` loads it as a module, swaps the segment
  command and adds the SAM 3 files to the provenance hashes. We use `decord` and the supervisor's helpers as they are; no
  fallback packages.
- **Floor-referenced scale from raw measurements** ([§4.3](#43-how-the-scale-is-estimated)).
- **Network:** see [§8](#8-network-rules).
- **Everything resumable and hash-checked**, because a run takes hours and the GPU is shared.

---

## 7. When something goes wrong

| Symptom | Cause / action |
|---|---|
| `https://ai-gateway.vercel.sh did not become reachable` | The network route is closed. `net2 login` once by hand, check `curl -m 20 -o /dev/null -w "%{http_code}\n" https://ai-gateway.vercel.sh/v1/models` (200/401), rerun. Do not repeat `net2 login` between steps. |
| `SAM 3 found nothing for '<phrase>'` | Edit `subjects/subjects.json` (shorter, plainer phrase), rerun the same command; a new `run-N` is started. |
| Exit 4 `no scale estimate` | No floor fit / no standing person. Rerun with `--meters-per-unit F`. |
| `waiting for GPU 0: ...` | Shared GPU; the driver is waiting, not stuck. |
| CUDA out of memory | The driver waits and resumes up to `--retries` times; lower `*_memory_gb` in `machine.json` if it persists. |
| `Output is nonempty; use --resume` | Only when calling the supervisor's runner by hand; `build_scene.py` handles this by itself. |
| `the prompt is empty` (shot.sh) | The shell variable holding your sentence is empty. Set it in the same shell. |
| `run.json` says `failed` but steps look fine | It is written once at the end of a run; an older record may be stale. Read `status` and `failedStep`. |
| Two renders at once | Check with `ps -eo pid,etime,args | grep run_video_shot` and `nvidia-smi`. The queue waits for free memory. |

---

## 8. Network rules

The lab server reaches the internet only through a proxy that needs a login (`net2`). Only the LLM steps need it
(*subjects* in Part 1, *llm-trajectory* in Part 2); reconstruction and rendering are offline.

- Log in **once** by hand and verify with the `curl` above.
- Both scripts first probe the gateway. If it answers they **do not touch `net2`**. Only when it does not answer and
  `NET2_CMD` is set do they log in, and they log out only a session they opened themselves. (A login/logout over a working
  session used to cut it and leave the route dead.)
- On a machine with open internet (RunPod), leave `NET2_CMD` unset.
- Proxy variables: `HTTP_PROXY`/`HTTPS_PROXY` (both spellings) = `http://172.27.48.150:3128`; Node uses `NODE_USE_ENV_PROXY=1`.

---

## 9. Tests

```bash
HANDOFF=$PWD/spatracker_handoff_20261028 python3 -m unittest discover -s scripts/scene -p "test_*.py"
python3 -m unittest discover -s scripts/ttm -p "test_*.py"
npm run test:node
```
The segment tests need `cv2` (they skip with a message if it is missing; use the supervisor's python to run them).
All tests use fakes for the model, GPU, network and `npm`; real behaviour is covered by the runs on the server.

---

## 10. File map

| File | Role |
|---|---|
| `scripts/scene/build_scene.py` | Part 1 driver (ingest → register), resumable |
| `scripts/scene/propose_subjects.py` | VLM → `subjects.json` |
| `scripts/scene/segment_sam3.py` | SAM 3 concept segmentation, drop-in for the supervisor's segment stage |
| `scripts/scene/run_pipeline_sam3.py` | wraps the supervisor's `run_pipeline.py` with the SAM 3 stage |
| `scripts/scene/estimate_scale.py` | metres per unit from the head height above the floor |
| `scripts/scene/check_setup.py`, `install_manifest.json` | installation check |
| `scripts/register-video-environment.ts` | calibrate + register a scene |
| `scripts/video-prompt.ts`, `video-shot-lib.ts`, `video-paths.ts` | prompt → trajectory for a shot, shared helpers |
| `scripts/ttm/shot.sh`, `run_video_shot.py` | Part 2 driver |
| `scripts/ttm/make_ttm_prompt.py`, `prepare_optimizer_view.py` | TTM text prompt and TTM inputs |
| `src/pipeline/orchestrator.ts` | director → grounding → timeline → optimizer |

---

## 11. Status and known limits (2026-11-01)

Verified on real data (one test clip, one man walking through ruins): VLM subject extraction, SAM 3 inside the supervisor's
pipeline (eight stages), scale estimation (reproducible), registration, and the shot steps up to the TTM inputs, with
coverage equal to the earlier hand-built scene.

Not done yet:
- A full TTM render from an automatically built scene has not been inspected yet.
- Scenes with **no usable floor fit** stop with exit 4; a fallback from the VLM's "how much of the body is visible" is planned.
- An independent **head-size cross-check** of the scale (SAM 3 "head" ≈ 0.23 m) is planned; today only the floor-based
  estimate exists.
- Other kinds of footage (several people, crowds, moving subjects that leave the frame, no visible floor, non-human
  subjects) are untested; non-human subjects need a manual scale.
- Port to RunPod (bootstrap script, portable paths, HF token to download `sam3.pt`) and the other scenes.
