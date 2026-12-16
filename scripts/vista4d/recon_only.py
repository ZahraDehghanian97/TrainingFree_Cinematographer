#!/usr/bin/env python3
"""Run only Vista4D's reconstruction stage (Pi3X depth/cameras + SAM 3 person masks) for a new clip.

    "$VISTA4D_ROOT/venv/bin/python" scripts/vista4d/recon_only.py --input <clip.mp4> --run-name tfc_recon_<scene> \\
        [--gpu auto --wait-for-gpu]

Why: run_pianist.py always runs all four stages (recon -> its own lateral camera -> render -> ~8 h of inference). A new
clip only needs the reconstruction; our shots then reuse it with `--reuse-recon-from tfc_recon_<scene>`, each with its
own camera. This launcher loads run_pianist.py UNCHANGED from $VISTA4D_ROOT/tools (nothing is copied or edited) and
changes two things in memory only:

  1. STAGES = ("recon",): the stage loop stops after the reconstruction. Its command, inputs, GPU selection, logs,
     resume and output validation are run_pianist.py's own, so the stage signature is exactly the one that
     `--reuse-recon-from` recomputes and checks later.
  2. save_state() labels the run's state file: "reconOnly": true, and on completion "final_video": null (run_pianist.py
     would otherwise record a video path that never exists). `--reuse-recon-from` requires "status": "complete",
     which the run then has, honestly: everything it was asked to do is done.

Refused: --camera-path, --reuse-recon-from and --rerun-from other than recon (they belong to later stages).
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

NOTE = ("reconstruction only (TrainingFree_Cinematographer scripts/vista4d/recon_only.py): no camera, render or "
        "inference stage was run; use this run with --reuse-recon-from")
REFUSED = ("--camera-path", "--reuse-recon-from")


def load_runner(root: Path):
    path = root / "tools" / "run_pianist.py"
    spec = importlib.util.spec_from_file_location("run_pianist", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_pianist"] = module
    spec.loader.exec_module(module)
    stages = getattr(module, "STAGES", None)
    if not stages or stages[0] != "recon" or not callable(getattr(module, "save_state", None)):
        raise RuntimeError(f"{path} has no STAGES starting with 'recon' or no save_state(); this launcher no longer matches it")
    original_save = module.save_state

    def save_state(filename, state):
        state["reconOnly"] = True
        state["reconOnlyNote"] = NOTE
        if state.get("status") == "complete":
            state["final_video"] = None
        original_save(filename, state)

    module.STAGES = ("recon",)
    module.save_state = save_state
    return module


def check_arguments(argv: list[str]) -> None:
    for flag in REFUSED:
        if any(a == flag or a.startswith(flag + "=") for a in argv):
            raise ValueError(f"{flag} has no meaning for a reconstruction-only run")
    for flag in ("--input", "--run-name"):
        if not any(a == flag or a.startswith(flag + "=") for a in argv):
            raise ValueError(f"give {flag} (the default would be the pianist test run)")
    if "--rerun-from" in argv and argv[argv.index("--rerun-from") + 1:argv.index("--rerun-from") + 2] != ["recon"]:
        raise ValueError("--rerun-from can only be recon here")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root = Path(os.environ.get("VISTA4D_ROOT", "/media/external20/morteza_abolghasemi/vista4d"))
    for i, value in enumerate(argv):
        if value == "--root" and i + 1 < len(argv):
            root = Path(argv[i + 1])
    try:
        check_arguments(argv)
        module = load_runner(root)
    except (ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    sys.argv = [str(root / "tools" / "run_pianist.py"), *argv]
    try:
        return module.main()
    except KeyboardInterrupt:
        print("Interrupted; stage state was preserved for rerun.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
