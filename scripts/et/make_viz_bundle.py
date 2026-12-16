#!/usr/bin/env python3
"""Collect E.T. samples for the Camera Lab web visualizer, in a public folder of their own.

The visualizer reads environments/manifest.json from its public folder and takes the
scene and the trajectory from the URL (?environment=<id>&trajectory=<path>). This writes:

  <out>/environments/manifest.json          one entry per sample (prompt = the caption)
  <out>/environments/et_<id>.json           the sample's scene (copied from the E.T. scene root)
  <out>/trajectories/et_<id>/gt.json        E.T.'s own camera, in our trajectory format
  <out>/trajectories/et_<id>/<shot>.json    each planned shot that exists (ours, LAMP, ...)
  <out>/et-index.html                       links: one row per sample, one link per trajectory

The repo's web/public stays untouched (scripts/audit-environments.ts expects only stadium
and factory there); serve this folder with web/vite.et.config.ts instead:

    ET_VIZ_PUBLIC=<out> npx vite --config web/vite.et.config.ts --configLoader runner
    then open http://127.0.0.1:4174/et-index.html

    $PY scripts/et/make_viz_bundle.py --scenes /media/external20/arian_fathi/work/et/scenes \
        --list <list> --count 20 --out /media/external20/arian_fathi/work/et/viz/pure

Wrong and suspicious samples (lists and report from scripts/et/find_suspects.py), with the
pinned shot planned on the fitted-box scenes added as an extra link:

    $PY scripts/et/make_viz_bundle.py --scenes .../scenes --list <list> --ids-file <suspects>/picks.txt \
        --report <suspects>/report.json --also .../scenes-fit:ours-pinned-caption:pinned-fit --out .../viz/suspects

--dossier also writes one page per sample (dossier/et_<id>.html, linked from the index):
the caption, the director's draft (director-cache-*.json) and, for every shot, every file
the pipeline left in its folder (CSL, grounding, timeline, diagnostics, error.txt; the
trajectory itself is left out), pretty-printed and folded, so a failure can be read end to end.

The index then shows, per sample, why it was picked, E.T.'s opening frame (which box fits,
hip / head in frame, distance), E.T.'s motion labels and each method's labels and accuracy.
"""

import argparse
import html
import json
import shutil
import sys
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "competitors"))
import lamp_to_tfc as lt  # noqa: E402

DEFAULT_SHOTS = ["ours-pinned-caption", "ours-free-caption", "lamp-caption-subject", "lamp-caption-world"]


def gt_trajectory(scene_dir):
    """E.T.'s camera (from the scene's tracking file) as a trajectory.json the visualizer loads."""
    env_path = next(q for q in sorted((scene_dir / "environment").glob("*.json")) if q.name != "manifest.json")
    env = json.loads(env_path.read_text())
    meta = json.loads((scene_dir / "scene.json").read_text())["et"]
    samples = json.loads((scene_dir / "source" / "scene.tracking.json").read_text())["cameraTrajectory"]["samples"]
    times = np.array([s["t"] for s in samples], float)
    pos = np.array([s["position"] for s in samples], float)
    rot = Rotation.from_quat([s["rotation"] for s in samples]).as_matrix()
    return env, lt.trajectory_document(env["id"], float(times[-1]), float(meta["fovYDegrees"]), times, pos, rot,
                                       "et_ground_truth")


def note_html(note):
    """find_suspects.py's per-sample record as a few lines under the caption."""
    if not note:
        return ""
    ff = note["firstFrame"]
    lines = []
    if note.get("why"):
        lines.append("<b>picked:</b> " + html.escape(", ".join(note["why"])))
    lines.append(f"<b>opening frame:</b> box {html.escape(str(ff['box'] or 'none fits'))}, "
                 f"hip {'in' if ff['hipInFrame'] else 'out'}, head {'in' if ff['headInFrame'] else 'out'}, "
                 f"{ff['distance']:.2f} m from the hip")
    if "track" in note:
        tr = note["track"]
        lines.append(f"<b>track:</b> hip rises/falls {tr['hipVerticalRange']:.2f} m, travels {tr['hipTravel']:.2f} m "
                     f"(path {tr['hipPath']:.2f} m); camera rises/falls {tr['cameraVerticalRange']:.2f} m")
    if "pushIn" in note:
        pi = note["pushIn"]
        dolly = ("no draft" if pi.get("dollyMoves") is None else
                 "; ".join(f"{m['act']} [{', '.join(m['targets']) or 'no subject'}]" for m in pi["dollyMoves"])
                 or "no dolly in draft")
        lines.append(f"<b>push-in check:</b> {pi['wrongFrames']} push-in frames labelled "
                     + html.escape(", ".join(f"{k} {v}" for k, v in list(pi["predictedAs"].items())[:3]))
                     + f"; along the lens: world {pi['world']:+.2f} m/s, relative to the character "
                     f"{pi['relative']:+.2f} m/s, character approaching {pi['subjectApproach']:+.2f} m/s; "
                     f"aim {pi['aim']:.0f}&deg;; <b>{html.escape(pi['verdict'])}</b>; draft dolly: {html.escape(dolly)}")
    lines.append("<b>E.T.:</b> " + html.escape(note["gtLabels"]))
    for m, r in note["methods"].items():
        if "error" in r:
            lines.append(f"<b>{html.escape(m)}:</b> <span class=err>failed: {html.escape(r['error'])}</span>")
        else:
            lines.append(f"<b>{html.escape(m)}:</b> acc {r['accuracy']:.2f}, false pull-out {r['falsePullOut']:.2f}; "
                         + html.escape(r["labels"]))
    return "<div class=note>" + "<br>".join(lines) + "</div>"


MAX_FILE_BYTES = 1_500_000
SKIP_FILES = {"trajectory.json"}   # the path itself: opened in Camera Lab, not read as text


def file_block(path, name=None):
    """One file as a folded section: JSON pretty-printed, anything else as text, large files cut."""
    raw = path.read_bytes()
    cut = len(raw) > MAX_FILE_BYTES
    text = raw[:MAX_FILE_BYTES].decode("utf-8", "replace")
    if path.suffix == ".json" and not cut:
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    note = f" (first {MAX_FILE_BYTES // 1000} kB of {len(raw) // 1000} kB)" if cut else ""
    is_error = path.name == "error.txt"
    return (f"<details{' open' if is_error else ''}><summary><code>{html.escape(name or path.name)}</code>"
            f" <span class=dim>{len(raw) // 1000} kB{note}</span></summary><pre>{html.escape(text)}</pre></details>")


def write_dossier(out_file, sample_id, scene_dir, shot_dirs, note):
    """Everything about one sample on one page: caption, notes, director drafts, every shot's files."""
    parts = [f"<h1>E.T. {html.escape(sample_id)}</h1>",
             "<p><a href='../et-index.html'>&larr; index</a></p>",
             f"<p><b>caption:</b> {html.escape((scene_dir / 'caption.txt').read_text(encoding='utf-8').strip())}</p>"]
    cam = scene_dir / "caption_cam.txt"
    if cam.exists():
        parts.append(f"<p><b>camera caption:</b> {html.escape(cam.read_text(encoding='utf-8').strip())}</p>")
    parts.append(note_html(note))
    drafts = sorted(scene_dir.glob("director-cache-*.json"))
    parts.append("<h2>Director drafts</h2>" + ("".join(file_block(d) for d in drafts) or "<p class=dim>none cached</p>"))
    for label, shot_dir in shot_dirs:
        files = sorted(f for f in shot_dir.rglob("*") if f.is_file() and f.name not in SKIP_FILES) if shot_dir.exists() else []
        parts.append(f"<h2>{html.escape(label)}</h2>"
                     + ("".join(file_block(f, str(f.relative_to(shot_dir))) for f in files) or "<p class=dim>no files</p>"))
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(
        "<!doctype html><meta charset='utf-8'><title>E.T. " + html.escape(sample_id) + "</title>"
        "<style>body{font:14px system-ui;margin:24px;max-width:1200px}pre{background:#f6f6f6;padding:10px;"
        "overflow:auto;max-height:70vh;font-size:12px}summary{cursor:pointer;margin:6px 0}.dim{color:#888}"
        ".note{color:#444;font-size:13px;line-height:1.5}.err{color:#b00}h2{margin-top:28px}</style>"
        + "".join(parts), encoding="utf-8")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scenes", type=Path, required=True)
    p.add_argument("--list", type=Path, required=True)
    p.add_argument("--count", type=int, default=20, help="first N ids of the list (0 = all)")
    p.add_argument("--ids", nargs="*", default=None, help="these ids instead of the first N")
    p.add_argument("--shots", nargs="*", default=DEFAULT_SHOTS)
    p.add_argument("--ids-file", type=Path, default=None, help="a file of ids (e.g. find_suspects.py picks.txt)")
    p.add_argument("--report", type=Path, default=None, help="find_suspects.py report.json, shown in the index")
    p.add_argument("--also", action="append", default=[],
                   help="ROOT:SHOT[:LABEL], a shot from another scene root (e.g. the fitted-box scenes)")
    p.add_argument("--dossier", action="store_true", help="also write a page per sample with the director draft and shot files")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    ids = args.ids or (args.ids_file.read_text().split() if args.ids_file else args.list.read_text().split())
    if not args.ids and not args.ids_file and args.count:
        ids = ids[: args.count]
    notes = json.loads(args.report.read_text()) if args.report else {}
    extra = []
    for spec in args.also:
        parts = spec.split(":")
        extra.append((Path(parts[0]), parts[1], parts[2] if len(parts) > 2 else parts[1]))
    (args.out / "environments").mkdir(parents=True, exist_ok=True)
    entries, rows = [], []
    for sample_id in ids:
        scene = f"et_{sample_id}"
        scene_dir = args.scenes / "video" / scene
        if not scene_dir.exists():
            continue
        env, gt = gt_trajectory(scene_dir)
        shutil.copy2(next(q for q in sorted((scene_dir / "environment").glob("*.json")) if q.name != "manifest.json"),
                     args.out / "environments" / f"{scene}.json")
        tdir = args.out / "trajectories" / scene
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "gt.json").write_text(json.dumps(gt))
        available = ["gt"]
        for shot in args.shots:
            src = scene_dir / "shots" / shot / "trajectory.json"
            if src.exists():
                shutil.copy2(src, tdir / f"{shot}.json")
                available.append(shot)
        for root, shot, label in extra:
            src = root / "video" / scene / "shots" / shot / "trajectory.json"
            if src.exists():
                shutil.copy2(src, tdir / f"{label}.json")
                available.append(label)
        caption = (scene_dir / "caption.txt").read_text(encoding="utf-8").strip()
        entries.append({"id": scene, "promptExampleId": scene, "title": f"E.T. {sample_id}", "prompt": caption,
                        "durationSeconds": env["clock"]["durationSeconds"], "url": f"/environments/{scene}.json",
                        "optimizedTrajectoryUrl": f"/trajectories/{scene}/{available[1] if len(available) > 1 else 'gt'}.json",
                        "optimizedTrajectoryStale": False})
        if args.dossier:
            shot_dirs = [(shot, scene_dir / "shots" / shot) for shot in args.shots]
            shot_dirs += [(label, root / "video" / scene / "shots" / shot) for root, shot, label in extra]
            write_dossier(args.out / "dossier" / f"{scene}.html", sample_id, scene_dir, shot_dirs,
                          notes.get(sample_id))
        links = " ".join(f'<a href="./?environment={scene}&amp;trajectory=trajectories/{scene}/{name}.json">{name}</a>'
                         for name in available)
        if args.dossier:
            links += f' <a href="./dossier/{scene}.html"><b>details</b></a>'
        cam_file = scene_dir / "caption_cam.txt"
        cam_line = (f"<div class=note><b>camera caption:</b> {html.escape(cam_file.read_text(encoding='utf-8').strip())}</div>"
                    if cam_file.exists() else "")
        rows.append(f"<tr><td><code>{html.escape(sample_id)}</code></td><td>{html.escape(caption)}{cam_line}"
                    f"{note_html(notes.get(sample_id))}</td><td>{links}</td></tr>")
    if not entries:
        raise SystemExit("no scenes found for these ids")
    (args.out / "environments" / "manifest.json").write_text(json.dumps(
        {"schemaVersion": "1.0", "kind": "environmentManifest", "environments": entries}, indent=1))
    (args.out / "et-index.html").write_text(
        "<!doctype html><meta charset='utf-8'><title>E.T. samples</title>"
        "<style>body{font:14px system-ui;margin:24px}td{padding:6px 10px;border-bottom:1px solid #ddd;vertical-align:top}"
        "a{margin-right:10px}.note{margin-top:6px;color:#444;font-size:12.5px;line-height:1.5}.err{color:#b00}</style><h1>E.T. samples</h1>"
        "<p>Each link opens the sample in Camera Lab with that camera path (gt = E.T.'s own camera).</p>"
        "<table><tr><th>sample</th><th>caption</th><th>open with</th></tr>" + "".join(rows) + "</table>")
    print(f"{len(entries)} samples -> {args.out}   (index: {args.out}/et-index.html)")


if __name__ == "__main__":
    main()
