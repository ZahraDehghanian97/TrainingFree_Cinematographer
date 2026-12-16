# Long-video reconstruction (Pi3X, windowed)

Work on the long-video reconstruction that Morteza's `longvideo/tools/stable_v3` builds: 49-frame Pi3X windows
(overlap 17), Sim(3)-aligned into one 240-frame `global_reconstruction`, plus a fused `static_map.npz` that every
target view is rendered from.

## Step 1: diagnose (read-only, CPU)

```bash
cd /media/external20/arian_fathi/TrainingFree_Cinematographer
R=/media/external20/morteza_abolghasemi/vista4d/longvideo/runs/pianist_90deg_10s_384p240_stable_v3
python3 scripts/longvideo/diagnose_reconstruction.py --prepared $R/preprocessed \
    --output-dir /media/external20/arian_fathi/work/longvideo/diagnostics/stable_v3
```

It reads only the prepared folder and writes only to `--output-dir`. A few minutes on CPU.

| Output | Question it answers |
|---|---|
| A `consistency.png` | Do frames far apart agree on the static scene? (The summary also gives the error in target-view pixels, f × baseline × |1/z − 1/D| with the target camera's offset at that frame, and splits agreement by near / mid / far thirds of the depth: monocular depth noise grows with distance, so a fixed 4% means less far away.) Frame j's static points are projected into frame i and compared with frame i's depth: agreement (|dz|/z ≤ 4%) and free-space conflicts (the point lands in front of what frame i saw). Window joins are drawn as lines. If distant frames disagree, a non-causal map would paste misaligned copies (ghosts), and alignment has to be fixed first. |
| B `completeness.png` | How much of what each source frame saw does the map keep? The current capped map vs an uncapped map from every 2nd frame. This is what the frame stride and the 750k cap lose. |
| C `target_coverage.png` | How much of the target (orbit) view is covered at each frame: current map, full non-causal map (all frames), causal map (frames up to now), window-local points. Non-causal gain = full − causal; cap loss = full − current; whatever is uncovered even by the full map was never seen, and only the video model can fill it. |
| D `seams.png` | Camera step, rotation step (between distinct frames, per frame of time: repeated source frames are skipped), focal length and median static depth per frame. Each join is searched over its window overlap: the largest step there against the steps just outside it, next to a control (the same statistic in the middle of each window). |
| E `target_views.jpg` | The target view at four times, rendered from the current, full and causal maps. |
| `report.json` | All the numbers, plus the per-window alignment stats from the manifest. |

## Step 2: global alignment and an all-frame static map (CPU)

```bash
python3 scripts/longvideo/global_align.py --prepared $R/preprocessed \
    --output-dir /media/external20/arian_fathi/work/longvideo/aligned/stable_v3
```

Writes a corrected copy of the prepared folder (same layout, re-hashed `manifest.json`) and runs the diagnostics on it
into `<output>/diagnostics/`. His folder is only read.

| What | How |
|---|---|
| Window drift | One Sim(3) correction per window (window 0 fixed), each about its own pivot (its middle camera) so neighbours' scale differences do not slide the camera through the overlap, blended through the overlaps with his smootherstep weights, fitted on depth agreement between **all** sampled frame pairs, not only neighbours. |
| Lens | One focal length for the whole clip (`--per-window-focal` to allow one per window). |
| Depth | `--depth-disparity` (default on; `--no-depth-disparity` to skip): per-window inverse-depth shift (near and far rescale differently). `--depth-knots N`: depth scale at N knots over time. `alignment_report.json` → `sampledPairAgreement.aligned.breakdown` shows the remaining error by source depth, source frame and frame gap. |
| Planes | Depth alone cannot see a window sliding along the floor or a facade; a robust camera-path smoothness term (acceleration of the path smoothed over ~4 distinct frames, so it sees speed bumps at the joins through Pi3X jitter) removes that freedom. `--smoothness` scales its weight (default 1). |
| Static map | Candidates from every 3rd frame, each verified against every 6th frame; free-space conflicts reject, points seen once are kept; each point is averaged over the views whose measured surface is within 8% of it (`--no-average` to keep one observation); `--no-fit` rebuilds only the map of an already aligned folder; one point per voxel at his voxel size; an even random subset if over the 750k cap. His `static_map.npz` keys and dtypes. |
| Targets | His orbit cameras (`cameras_global.npz`, `windows/*/cameras_tgt.npz`) and the subject centres move with the same per-frame correction. The manifest's `orbit` block is his original record. |
| Duplicates | `alignment_report.json` lists repeated source frames and Pi3X's camera step on them (should be 0: that is the jitter). |

Test: `python3 -m unittest discover -s scripts/longvideo -p "test_*.py"` (synthetic scenes with known answers;
the alignment test recovers planted per-window scale, rotation, shift and lens errors).

## Step 3: rebuild from the raw windows (CPU, needs read access to `<run>/raw/`)

```bash
python3 scripts/longvideo/merge_windows.py --prepared $R/preprocessed \
    --output-dir /media/external20/arian_fathi/work/longvideo/merged/stable_v3
```

`global_align.py` corrects his finished merge, where the 17 overlap frames are already a blend of two windows that
disagreed; that left speed bumps at the joins. `merge_windows.py` starts from each window's own Pi3X output:

| Step | What |
|---|---|
| Fit | The same model as Step 2 (per-window Sim(3) about its middle camera, one lens, per-window inverse-depth shift), on depth agreement between sampled frames of all windows, plus: each overlap frame exists in both neighbouring windows, and the two corrected copies must agree in camera position and rotation. |
| Blend | Only then are neighbours blended through the overlap as his merge does (smootherstep, log depth, slerp, linear position). |
| His parts (read only, `--tools-dir`) | Foreground temporal depth filter, subject centres, his orbit (same degrees/direction). Without them the report notes it and the target is the source camera. |
| Map, diagnostics | As Step 2 (view-averaged map); `merge_report.json` shows how far apart the two copies of each overlap frame were before and after. |

The output is a prepared folder. With it as a scene's `vista4dLong.reference`, `run_long_shot.py` uses it as is
(`scripts/vista4d/use_reference.py`) instead of re-running his prepare, which would redo his alignment.

Repeated source frames and the person: `merge_windows.py` gives every run of identical source frames one shared
geometry (the mean of its estimates) and places the people of a repeated frame on the straight line between their
two real positions, so they advance steadily instead of in two-frame steps (on stable_v3 the man had jumped 15-25 px
sideways on each repeated frame late in the 90-degree orbit: 27 -> 6 jumps > 8 px). With several people this is done
only when they all move alike; otherwise the frame is left as is and the report says why. `--no-repeat-fix`,
`--no-repeat-interpolation`. Steadying the person's distance over time is OFF by default (`--person-smoothing`):
it assumes one person walking steadily, and changed stable_v3 by at most 0.6%.

## Comparing renders

```bash
python3 scripts/longvideo/compare_renders.py --render "Morteza's=$R/preprocessed" --render "ours=<merged folder>" \
    --output /media/external20/arian_fathi/work/longvideo/compare/orbit.mp4
```

A side-by-side video of any number of rendered prepared folders (same stitching rule for all), and a JSON report of
the person's frame-to-frame jumps on frames where only the person is lit, with the jumps at repeated source frames
counted.
