#!/usr/bin/env python3
"""Run LAMP's camera planner on our prompts and save its camera paths.

This reproduces LAMP's own demo workflow (src/serve/app.py) without the web UI:

  1. object phase  - "<object text>. Generate Object Trajectory: "  -> bbox chain
  2. camera phase  - "<camera prompt>  Generate Camera Tags: "       -> camera chain
     (the camera phase sees the object exchange, as in the demo's chat history)
  3. LAMP's own projection code turns both into the cameras its video model
     would see (81 frames, 60 deg vertical FOV at 720x480).

Nothing here re-implements LAMP's coordinate conventions: the tag -> path ->
matrix steps are LAMP's own scripts, and the final cameras come from LAMP's
BBoxProjectionPipeline._prepare_trajectories. We only fix the handedness of
its output (see proper_camera) so other code can use ordinary rotations.

Run it with LAMP's venv, from anywhere:

  $W/lamp_venv/bin/python scripts/competitors/lamp/run_planner.py \
      --lamp-root $W/lamp --out-root $W/runs/lamp

Outputs, per prompt and seed, in <out-root>/<prompt id>/seed<k>/:
  object_raw.txt, camera_raw.txt   what the planner wrote
  bbox*.txt, bbox.json, cam*.txt, cam_json/   LAMP's intermediate files
  lamp_path.npz                    cameras and subject path (see save_path)
  guide_81.mp4                     LAMP's own guide video (optional)
  run.json                         settings, timings, which camera chain ran
"""

import argparse
import importlib.util
import json
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

OBJECT_SUFFIX = ". Generate Object Trajectory: "   # app.py, generation_type == "bbox"
CAMERA_SUFFIX = "  Generate Camera Tags: "         # app.py, generation_type == "camera"
GENERATION = {"max_new_tokens": 1024, "temperature": 0.2, "do_sample": True,
              "repetition_penalty": 1.0}          # app.py collect_all_inputs_base
REFLECT_X = np.diag([-1.0, 1.0, 1.0, 1.0])         # projection.py _reflect_x_left


# ----------------------------------------------------------------------------
# pure helpers (tested without the model)
# ----------------------------------------------------------------------------

def user_message(text):
    """A text-only chat turn in the format app.py builds."""
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def proper_camera(w2c_lamp, obj_lamp):
    """Turn LAMP's mirrored output into an ordinary camera and world.

    LAMP returns E = S @ W for the camera and q = S @ p for the subject, with
    S = diag(-1, 1, 1). E has determinant -1 (a mirror), so it is not a rotation.
    LAMP projects with E @ q. Since S @ S = I:

        E @ q = (E @ S) @ (S @ q)

    so W' = E @ S is a proper world-to-camera matrix (determinant +1) and
    p = S @ q is the subject in the matching world. Projections are unchanged.
    """
    w2c = np.asarray(w2c_lamp, float) @ REFLECT_X
    obj = np.einsum("ij,fjk->fik", REFLECT_X, np.asarray(obj_lamp, float))
    return w2c, obj


def project(K, w2c, points):
    """Pixel coordinates and depth of world points (OpenCV: z forward)."""
    cam = (w2c[:3, :3] @ points.T).T + w2c[:3, 3]
    pix = (K @ cam.T).T
    return pix[:, :2] / pix[:, 2:3], cam[:, 2]


def check_projection(K, w2c_lamp, obj_lamp, w2c, obj):
    """Largest pixel difference between LAMP's projection and ours (should be ~0)."""
    worst = 0.0
    for E, q, W, p in zip(w2c_lamp, obj_lamp, w2c, obj):
        a, za = project(K, E, q[None, :3, 3])
        b, zb = project(K, W, p[None, :3, 3])
        if za[0] > 0.01:
            worst = max(worst, float(np.abs(a - b).max()))
    return worst


def camera_chain_kind(stderr_first_try):
    """Name the chain app.py ended up using, for the run record."""
    return "free_form" if stderr_first_try is None else "relative"


# ----------------------------------------------------------------------------
# LAMP pieces
# ----------------------------------------------------------------------------

def load_planner(lamp_root, model_path, dtype, threads):
    import torch
    sys.path.insert(0, str(lamp_root))
    from src.utils import load_pretrained_model, get_model_name_from_path, disable_torch_init

    torch.set_num_threads(threads)
    disable_torch_init()
    # device "cpu": load_pretrained_model maps every layer to the CPU and loads
    # float16; flash-attention is GPU-only, so it is off.
    processor, model = load_pretrained_model(
        model_path=str(model_path), model_base=None,
        model_name=get_model_name_from_path(str(model_path)),
        device_map="cpu", device="cpu", use_flash_attn=False)
    model = model.to(getattr(torch, dtype)).eval()
    return processor, model


def generate(processor, model, history, text, seed):
    """One chat turn, as app.run_qwen_inference does it (text only)."""
    import torch
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    message = user_message(text)
    conversation = history + [message]
    prompt = processor.apply_chat_template(conversation, tokenize=False,
                                           add_generation_prompt=True)
    inputs = processor(text=[prompt], padding=True, return_tensors="pt")
    with torch.no_grad():
        out = model.generate(**inputs, **GENERATION)
    reply = processor.batch_decode(out[:, inputs["input_ids"].shape[1]:],
                                   skip_special_tokens=True)[0].strip()
    if reply:
        history.append(message)
        history.append({"role": "assistant", "content": reply})
    return reply


def run_script(lamp_root, name, *args):
    cmd = [sys.executable, str(lamp_root / "src" / "scripts" / name), *map(str, args)]
    return subprocess.run(cmd, cwd=lamp_root, check=True, text=True, capture_output=True)


def object_chain(lamp_root, d, reply):
    """app.process_bbox_text: reply -> bbox.json (subject path)."""
    (d / "bbox.txt").write_text(reply, encoding="utf-8")
    run_script(lamp_root, "qwen_to_tag.py", d / "bbox.txt", d / "bbox.txt")
    run_script(lamp_root, "bbox_to_traj.py", d / "bbox.txt", d / "bbox_traj.txt")
    run_script(lamp_root, "object_to_json.py", d / "bbox_traj.txt", d / "bbox.json")


def camera_chain(lamp_root, d, reply):
    """app.process_camera_text: reply -> cam_json/ ; returns which chain ran."""
    (d / "cam.txt").write_text(reply, encoding="utf-8")
    (d / "cam_json").mkdir(exist_ok=True)
    run_script(lamp_root, "qwen_to_tag.py", d / "cam.txt", d / "cam_tag.txt")
    first_error = None
    try:   # free-form tags: camera-only path
        run_script(lamp_root, "generate_camera_trajectory.py", d / "cam_tag.txt", d / "cam_traj.txt")
    except subprocess.CalledProcessError as e:   # orbit/tail/rotation tags: relative to the subject
        first_error = e.stderr
        run_script(lamp_root, "generate_relative_trajectory.py", "-obj", d / "bbox_traj.txt",
                   "-tag", d / "cam_tag.txt", "-o", d / "cam_traj.txt")
    run_script(lamp_root, "traj_to_et.py", d / "cam_traj.txt", d / "cam_traj_matrix.txt")
    run_script(lamp_root, "et_to_json.py", d / "cam_traj_matrix.txt", d / "cam_json")
    return camera_chain_kind(first_error), first_error


def load_projection(lamp_root):
    path = lamp_root / "src" / "scripts" / "projection.py"
    spec = importlib.util.spec_from_file_location("lamp_projection", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.BBoxProjectionPipeline


def save_path(Pipeline, d):
    """LAMP's own cameras (81 frames), made proper, plus intrinsics."""
    pipe = Pipeline()
    w2c_lamp, obj_lamp = pipe._prepare_trajectories(
        str(d / "cam_json" / "0000.json"), str(d / "bbox.json"), 0.0)
    w2c_lamp, obj_lamp = np.array(w2c_lamp), np.array(obj_lamp)
    w2c, obj = proper_camera(w2c_lamp, obj_lamp)
    error = check_projection(pipe.K, w2c_lamp, obj_lamp, w2c, obj)
    if error > 1e-6:
        raise RuntimeError(f"projection check failed: {error:.3g} px")
    dets = np.linalg.det(w2c[:, :3, :3])
    if not np.allclose(dets, 1.0, atol=1e-5):
        raise RuntimeError(f"cameras are not proper rotations (det {dets.min():.3f}..{dets.max():.3f})")
    np.savez(d / "lamp_path.npz",
             w2c=w2c, c2w=np.linalg.inv(w2c), subject=obj[:, :3, 3],
             K=pipe.K, width=pipe.width, height=pipe.height, fov_y=pipe.fov_y,
             note="OpenCV world-to-camera (x right, y down, z forward); LAMP units "
                  "(scene normalised to radius 5); subject = LAMP's imagined path")
    return {"frames": len(w2c), "projectionCheckPx": error}


def guide_video(lamp_root, d):
    run_script(lamp_root, "projection.py", d / "bbox.json", d / "cam_json" / "0000.json", d / "cam_json")
    made = d / "cam_json" / "0000_projection.mp4"
    if made.exists():
        shutil.copy2(made, d / "guide_81.mp4")


# ----------------------------------------------------------------------------

def run_one(lamp_root, processor, model, Pipeline, d, object_text, prompt, seed, args):
    d.mkdir(parents=True, exist_ok=True)
    record = {"prompt": prompt, "objectText": object_text, "seed": seed,
              "model": str(args.model_path), "dtype": args.dtype, "generation": GENERATION,
              "tool": "tfc lamp/run_planner"}
    t0 = time.time()
    history = []
    obj_reply = generate(processor, model, history, object_text + OBJECT_SUFFIX, seed)
    (d / "object_raw.txt").write_text(obj_reply, encoding="utf-8")
    object_chain(lamp_root, d, obj_reply)
    cam_reply = generate(processor, model, history, prompt + CAMERA_SUFFIX, seed)
    (d / "camera_raw.txt").write_text(cam_reply, encoding="utf-8")
    record["cameraChain"], first_error = camera_chain(lamp_root, d, cam_reply)
    if first_error:
        record["freeFormError"] = first_error.strip()[-500:]
    record.update(save_path(Pipeline, d))
    if not args.no_video:
        guide_video(lamp_root, d)
    record["seconds"] = round(time.time() - t0, 1)
    (d / "run.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    return record


def main():
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--lamp-root", type=Path, required=True)
    p.add_argument("--model-path", type=Path, default=None,
                   help="default: <lamp-root>/src/qwen_checkpoints/LAMP-Qwen-2.5-VL")
    p.add_argument("--prompts", type=Path, default=here / "prompts.json")
    p.add_argument("--out-root", type=Path, required=True)
    p.add_argument("--seeds", type=int, nargs="+", default=[0, 1, 2])
    p.add_argument("--only", nargs="*", default=None, help="prompt ids to run")
    p.add_argument("--dtype", default="float32", choices=["float32", "bfloat16", "float16"])
    p.add_argument("--threads", type=int, default=16, help="CPU threads (shared server)")
    p.add_argument("--no-video", action="store_true", help="skip LAMP's 81-frame guide video")
    p.add_argument("--overwrite", action="store_true")
    args = p.parse_args()

    lamp_root = args.lamp_root.resolve()
    args.model_path = (args.model_path or lamp_root / "src" / "qwen_checkpoints" / "LAMP-Qwen-2.5-VL").resolve()
    spec = json.loads(args.prompts.read_text(encoding="utf-8"))
    prompts = [q for q in spec["prompts"] if not args.only or q["id"] in args.only]

    jobs = []
    for q in prompts:
        for s in args.seeds:
            d = args.out_root / q["id"] / f"seed{s}"
            if (d / "run.json").exists() and not args.overwrite:
                print(f"skip {q['id']} seed {s} (done; --overwrite to redo)")
                continue
            jobs.append((q, s, d))
    if not jobs:
        print("nothing to do")
        return

    print(f"loading planner from {args.model_path} ({args.dtype}, {args.threads} threads) ...")
    processor, model = load_planner(lamp_root, args.model_path, args.dtype, args.threads)
    Pipeline = load_projection(lamp_root)

    summary = []
    for q, s, d in jobs:
        print(f"\n== {q['id']}  seed {s}")
        try:
            r = run_one(lamp_root, processor, model, Pipeline, d, spec["object_text"], q["text"], s, args)
            print(f"   {r['cameraChain']} path, {r['frames']} frames, {r['seconds']} s")
            summary.append({"id": q["id"], "seed": s, "ok": True, "chain": r["cameraChain"]})
        except Exception as e:   # keep going; one bad reply should not stop the batch
            msg = getattr(e, "stderr", None) or str(e)
            print(f"   FAILED: {msg.strip()[-400:]}")
            (d / "error.txt").write_text(str(msg), encoding="utf-8")
            summary.append({"id": q["id"], "seed": s, "ok": False, "error": str(msg).strip()[-400:]})
    args.out_root.mkdir(parents=True, exist_ok=True)
    (args.out_root / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\n{sum(x['ok'] for x in summary)}/{len(summary)} runs ok -> {args.out_root}/summary.json")


if __name__ == "__main__":
    main()
