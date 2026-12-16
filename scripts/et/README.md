# E.T. benchmark (LAMP's Table 2 protocol)

Text -> camera path on E.T.'s test splits, scored with E.T.'s own metrics
(DIRECTOR's code): motion-tag F1 and CLaTr score.

## Pieces

| File | Runs with | Does |
|---|---|---|
| `et_lib.py` | — | E.T. <-> scene mapping (axes, floor, human box, lens) |
| `et_to_scene.py` | `$PY` | samples -> scene folders our pipeline plans on (`<root>/video/et_<id>/`) |
| `../et-batch.ts` | `npx ts-node` | our planner on each sample (generateShot, start pinned or free) |
| `tfc_to_et.py` | `$PY` | planned shots -> E.T. `traj` format (KITTI camera-to-world, 25 fps) |
| `evaluate_f1.py` | the E.T. venv | DIRECTOR's motion-tag F1 (imported from a DIRECTOR clone) |
| `evaluate_clatr.py` | the E.T. venv | CLaTr score with the official checkpoint and DIRECTOR's encoders/features |
| `lamp_et_place.py` | `$PY` | LAMP runs -> shots on the E.T. scenes (pianist adapter functions, real character track) |
| `../competitors/lamp/run_planner_et.py` | `lamp_venv` | LAMP's planner on the E.T. lists and captions |
| `test_et.py`, `test_lamp_et_place.py` | `$PY` | conversions, round trip, LAMP placement |
| `test_clatr_feature.py` | the E.T. venv | our CLaTr input feature == DIRECTOR's `get_feature` |
| `box_fit.py` | the E.T. venv | does the 1.75 m box fit E.T.'s first frame; false pull-outs per fit category |
| `find_suspects.py` | the E.T. venv | wrong and suspicious samples -> id lists + report.json for the visualizer |
| `make_debug_set.py` | python3 | a fixed debug set (~55 samples by group) from the suspects reports, for checking each fix |
| `score_debug.py` | the E.T. venv | runs on the debug set, per group: planned, frame accuracy, F1, failure reasons |
| `check_triggers.py` | python3 | velocity triggers in the drafts vs the character track (what-if for stopped / moving) |
| `check_vocabulary.py` | python3 | share of drafts turning a caption word into the right movement, per director version |
| `make_viz_bundle.py` + `../../web/vite.et.config.ts` | `$PY`, `npx vite` | chosen samples (scene, E.T.'s camera, ours, LAMP) for the Camera Lab visualizer, served from their own public folder |

## Mapping

E.T.: OpenCV axes (y down), metres, character starts at the origin, 25 fps.
Scene: +Y up, camera looks down -Z, floor at y = 0.
`p_scene = diag(1,-1,-1) p_et + (0, c, 0)`, `R_scene = F R_et F`, with `c` the floor
(0.93 m below the median hip). The hip becomes a 0.5 x 1.75 x 0.3 m box whose centre
is 5.5 cm below the hip. Lens from `intrinsics` (image 2cx x 2cy).

`--subject-box fit` (pinned runs, scenes in their own root): the subject is the largest
head-anchored box E.T.'s opening frame shows whole: full 1.75 m, waist-up 1.0 m,
head-shoulders 0.6 m or head 0.3 m, all hanging from the head top 0.82 m above the hip.
Tighter than the head box but the head centre or hip still in frame -> the head box
("head-cropped"). Neither in frame -> full box, `et.subjectInFirstFrame: false`, id in `<list>_unframed.txt`
(`analyze_f1.py --exclude` leaves those out).

## Order

1. scenes: `et_to_scene.py --split pure --count 200 --seed 0 --root $ETR`
2. round trip: `tfc_to_et.py --shot @ground-truth ...` then `evaluate_f1.py` on it and on `--pred gt` (same F1, ~1.0)
3. plan: `et-batch.ts --caption caption --shot ours-pinned-caption` (then `--free-start` as `ours-free-caption`)
4. convert and score: `tfc_to_et.py` + `evaluate_f1.py` + `evaluate_clatr.py`
5. LAMP: `run_planner_et.py` -> `lamp_et_place.py` -> `tfc_to_et.py --shot lamp-caption-subject` -> the same two scorers

CLaTr always scores against `caption_clip/seq` (the camera + character caption), as DIRECTOR does.

Review: `find_suspects.py` (lists incl. `review.txt` = every wrong or failed sample) ->
`make_viz_bundle.py --ids-file <suspects>/review.txt --report <suspects>/report.json --dossier`
(a details page per sample: director drafts and every file in each shot folder).

6. view: `make_viz_bundle.py --list <list> --count 20 --out $VIZ`, then `ET_VIZ_PUBLIC=$VIZ npx vite --config web/vite.et.config.ts --configLoader runner` and open `http://127.0.0.1:4174/et-index.html`

## Director versions

Drafts are cached per caption, director model and director instructions version
(`director-cache-<caption>-<model>-v<N>.json`, `DIRECTOR_PROMPT_VERSION` in `src/pipeline/director.ts`).
Bump the version with every change to the director's instructions: the next run then writes fresh drafts,
and earlier drafts stay on disk. The first benchmark's drafts carry no version (v10).
