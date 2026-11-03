#!/usr/bin/env python3
"""Run the supervisor's pipeline with the `segment` stage replaced by SAM 3 (scripts/scene/segment_sam3.py).

Why a wrapper and not an edit: the handoff folder is the supervisor's. `run_pipeline.py` hard-codes the segment command
(SAM 2.1 + box prompts) and rejects config keys it does not know, so we load it as a module, take out our three extra
keys, and wrap two of its functions:

  commands(config)    -> same dict, but result["segment"] is our segment_sam3.py call (same runtime_bootstrap, same
                         inputs/outputs, so the stage's output hashes, resume logic and every later stage are unchanged)
  provenance(config)  -> same hashes, plus the SAM 3 checkpoint, the sam3 source and our segment script, so a resumed run
                         refuses to continue if any of them changed (the supervisor's rule: "use a new output_dir")

Extra config keys (all absolute paths except sam3_version):
  "sam3_source":     folder containing the sam3 package        (e.g. .../CoT-RVS/sam3)
  "sam3_checkpoint": sam3.pt
  "sam3_version":    "sam3" (default) or "sam3.1"
and "sam_device" must be "cuda" (SAM 3 has no CPU path); "sam_memory_gb" is the per-process GPU cap for the stage.
`sam2_source` / `sam2_checkpoint` stay required by the supervisor's loader and are only hashed, never used.

Usage (same flags as run_pipeline.py)
  python scripts/scene/run_pipeline_sam3.py --config config.json --plan
  python scripts/scene/run_pipeline_sam3.py --config config.json            # first run
  python scripts/scene/run_pipeline_sam3.py --config config.json --resume   # after a failure
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEGMENT_SCRIPT = HERE / "segment_sam3.py"
EXTRA_KEYS = ("sam3_source", "sam3_checkpoint", "sam3_version")
EXTRAS: dict = {}


def load_handoff(handoff: Path):
    path = handoff / "run_pipeline.py"
    if not path.is_file():
        raise SystemExit(f"run_pipeline.py not found in {handoff}")
    spec = importlib.util.spec_from_file_location("handoff_run_pipeline", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["handoff_run_pipeline"] = module
    spec.loader.exec_module(module)
    return module


def split_config(path: Path):
    raw = json.loads(path.read_text())
    extras = {key: raw.pop(key) for key in EXTRA_KEYS if key in raw}
    for key in ("sam3_source", "sam3_checkpoint"):
        value = extras.get(key)
        if not (isinstance(value, str) and Path(value).expanduser().is_absolute()):
            raise SystemExit(f"config key {key} must be an absolute path")
        extras[key] = str(Path(value).expanduser().resolve())
    extras.setdefault("sam3_version", "sam3")
    if extras["sam3_version"] not in ("sam3", "sam3.1"):
        raise SystemExit("sam3_version must be 'sam3' or 'sam3.1'")
    if raw.get("sam_device") != "cuda":
        raise SystemExit('SAM 3 needs "sam_device": "cuda" in the config')
    return raw, extras


def patch(rp):
    original_commands, original_provenance = rp.commands, rp.provenance

    def commands(config):
        result = original_commands(config)
        root = Path(config["output_dir"])
        masks, exported = root / "segmentation", root / "exported"
        result["segment"] = [[config["python"], "-B", "-u", str(rp.BUNDLE / "runtime_bootstrap.py"), str(SEGMENT_SCRIPT),
                              "--video", config["video"], "--subjects", config["subjects"],
                              "--tracks", str(exported / "tracks.npz"), "--output", str(masks),
                              "--handoff-pipeline", str(rp.BUNDLE / "pipeline"),
                              "--sam3-source", EXTRAS["sam3_source"], "--checkpoint", EXTRAS["sam3_checkpoint"],
                              "--version", EXTRAS["sam3_version"], "--device", config["sam_device"],
                              "--memory-gb", str(config["sam_memory_gb"])]]
        return result

    def provenance(config):
        result = original_provenance(config)
        checkpoint = Path(EXTRAS["sam3_checkpoint"])
        rp.require(checkpoint.is_file(), f"Missing SAM 3 checkpoint: {checkpoint}")
        result["sam3_checkpoint"] = rp.digest(checkpoint)
        result["sam3_version"] = EXTRAS["sam3_version"]
        result["segment_sam3.py"] = rp.digest(SEGMENT_SCRIPT)
        source = Path(EXTRAS["sam3_source"])
        package = source / "sam3"
        rp.require(package.is_dir(), f"sam3_source must contain the sam3 package folder: {package}")
        for path in sorted(package.rglob("*.py")):
            if "__pycache__" not in path.parts:
                result["sam3/" + str(path.relative_to(package))] = rp.digest(path)
        return result

    rp.commands, rp.provenance = commands, provenance


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--handoff", type=Path, default=None, help="folder with the supervisor's run_pipeline.py "
                    "(default: the first spatracker_handoff_* folder next to this repo's root)")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--from-stage")
    args = ap.parse_args(argv)

    config_path = args.config.resolve()
    raw, extras = split_config(config_path)
    handoff = args.handoff
    if handoff is None:
        found = sorted(p for p in HERE.parents[1].glob("spatracker_handoff_*")
                       if p.is_dir() and (p / "run_pipeline.py").is_file())   # not the .zip next to the folder
        if not found:
            raise SystemExit("no spatracker_handoff_* folder with run_pipeline.py found; pass --handoff")
        handoff = found[-1]
    rp = load_handoff(Path(handoff).resolve())
    EXTRAS.update(extras)
    patch(rp)

    with tempfile.TemporaryDirectory() as tmp:
        stripped = Path(tmp) / "config.json"
        stripped.write_text(json.dumps(raw))
        forwarded = ["run_pipeline.py", "--config", str(stripped)]
        for flag in ("plan", "resume"):
            if getattr(args, flag):
                forwarded.append("--" + flag)
        if args.from_stage:
            forwarded += ["--from-stage", args.from_stage]
        sys.argv = forwarded
        rp.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
