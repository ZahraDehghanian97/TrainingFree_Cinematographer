#!/usr/bin/env python3
"""One command: video + camera request  ->  a registered scene that `scripts/ttm/shot.sh` can use.

    python3 scripts/scene/build_scene.py --scene my-clip --video /path/film.mp4 --start 12 --seconds 5.5 \
        --prompt "the camera orbits the man" --machine machine.json

Steps (each writes a marker in <work>/<scene>/driver_state.json holding a hash of its inputs; a rerun skips a step whose
marker still matches and whose outputs exist, so a crash, Ctrl+C or out-of-memory error costs only the broken step):

  ingest    cut the clip (frame-accurate, no audio) -> clip.mp4. The reconstruction needs one depth map per frame and a
            short clip keeps GPU memory small, so the clip becomes "the video" of the scene.
  subjects  scripts/scene/propose_subjects.py: a VLM turns the prompt + frames into short phrases for SAM 3.
  pipeline  scripts/scene/run_pipeline_sam3.py: the supervisor's eight stages with SAM 3 as the segmenter. Waits for free
            GPU memory first; after an out-of-memory failure it waits again and resumes (--retries).
  scale     scripts/scene/estimate_scale.py: metres per scene unit from the head height above the floor.
  register  `npm run video:register`, then the scene's subjectRef and the scale basis are merged into video/<scene>/scene.json.

Why a new run folder sometimes: the supervisor's pipeline snapshots its config and the hashes of its inputs and refuses to
resume if any changed. When the clip, the subjects or the settings change, the driver therefore starts <work>/<scene>/run-N+1
and keeps the old run. Unchanged inputs resume the same run folder from the failed stage.

Network: `subjects` needs the AI Gateway. If it already answers, nothing touches net2. Only if it does not answer and NET2_CMD is
set, the driver logs in, and it logs out afterwards only a session it opened itself (a login/logout over a working session
used to cut it).

Setup once per machine:
  python3 scripts/scene/build_scene.py --init-machine-from <existing pipeline config.json> --handoff <spatracker_handoff dir> \
      --work-root <folder for heavy outputs> --machine machine.json

--frames N cuts exactly N frames from --start (instead of --seconds); a Vista4D scene uses 49 (scripts/vista4d/new_clip.py).
Flags: --from <step> forces that step and the later ones, --review stops (exit 3) after `subjects`, --dry-run prints and
runs nothing, --meters-per-unit F overrides the estimate, --description "..." overrides the VLM's scene description.
Exit codes: 0 done, 2 bad input, 3 stopped for review, 4 no scale estimate (give --meters-per-unit), 1 a step failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import estimate_scale  # noqa: E402

STEPS = ("ingest", "subjects", "pipeline", "scale", "register")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MACHINE_FROM_CONFIG = ("python", "frontend_weights", "tracker_weights", "sam2_source", "sam2_checkpoint", "sam3_source",
                       "sam3_checkpoint", "sam3_version", "extra_site_packages", "spatracker_repo", "gpu", "max_walls",
                       "frontend_memory_gb", "tracker_memory_gb", "sam_memory_gb")
MACHINE_REQUIRED = ("python", "frontend_weights", "tracker_weights", "sam2_source", "sam2_checkpoint", "sam3_source",
                    "sam3_checkpoint", "handoff", "work_root")
GATEWAY = "https://ai-gateway.vercel.sh"
MAX_COMFORT_FRAMES = 240
OOM = re.compile(r"out of memory|CUDA error: out of memory|CUBLAS_STATUS_ALLOC_FAILED", re.I)


class DriverError(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def sha256_text(*parts) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(str(part).encode())
        h.update(b"\0")
    return h.hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


# ---------------------------------------------------------------- side effects (injected in tests)
def run_command(command, cwd=None, env=None, log: Path | None = None) -> tuple[int, str]:
    """Run, stream the output to the screen and the log, return (exit code, last 4000 characters)."""
    print("+ " + " ".join(str(c) for c in command), flush=True)
    process = subprocess.Popen([str(c) for c in command], cwd=cwd, env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, bufsize=1)
    tail, stream = "", log.open("a") if log else None
    assert process.stdout is not None
    for line in process.stdout:
        sys.stdout.write(line)
        if stream:
            stream.write(line)
        tail = (tail + line)[-4000:]
    process.wait()
    if stream:
        stream.close()
    return process.returncode, tail


def gateway_answers(url: str = GATEWAY, timeout: float = 8.0) -> bool:
    try:
        request = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(request, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True          # any HTTP status proves the route is open
    except Exception:
        return False


def gpu_free_mib(gpu: int) -> int | None:
    if not shutil.which("nvidia-smi"):
        return None
    result = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits", "-i", str(gpu)],
                            capture_output=True, text=True)
    try:
        return int(result.stdout.strip().splitlines()[0])
    except (IndexError, ValueError):
        return None


class Services:
    """Everything that touches the outside world, replaceable in tests."""
    def __init__(self):
        self.run = run_command
        self.gateway_answers = gateway_answers
        self.gpu_free_mib = gpu_free_mib
        self.sleep = time.sleep


# ---------------------------------------------------------------- machine settings
def init_machine(args) -> int:
    source = json.loads(Path(args.init_machine_from).read_text())
    machine = {key: source[key] for key in MACHINE_FROM_CONFIG if source.get(key) is not None}
    machine["sam3_version"] = machine.get("sam3_version", "sam3")
    for flag, key in (("handoff", "handoff"), ("work_root", "work_root")):
        value = getattr(args, flag)
        if not value:
            raise DriverError(f"--{flag.replace('_', '-')} is required with --init-machine-from", 2)
        machine[key] = str(Path(value).expanduser().resolve())
    missing = [k for k in MACHINE_REQUIRED if k not in machine]
    if missing:
        raise DriverError(f"the config has no value for: {', '.join(missing)}", 2)
    write_json(Path(args.machine), machine)
    print(f"wrote {args.machine} ({len(machine)} settings). Check the paths, then build a scene.")
    return 0


def load_machine(path: Path) -> dict:
    try:
        machine = json.loads(path.read_text())
    except OSError:
        raise DriverError(f"machine settings not found: {path} (create with --init-machine-from)", 2)
    missing = [k for k in MACHINE_REQUIRED if k not in machine]
    if missing:
        raise DriverError(f"{path} lacks: {', '.join(missing)}", 2)
    return machine


def pipeline_config(machine: dict, clip: Path, subjects: Path, run_dir: Path, slug: str) -> dict:
    keep = {k: v for k, v in machine.items() if k not in ("handoff", "work_root")}
    keep.update(video=str(clip), subjects=str(subjects), output_dir=str(run_dir), slug=slug, sam_device="cuda")
    return keep


# ---------------------------------------------------------------- the driver
class Scene:
    def __init__(self, args, machine, services: Services):
        self.args, self.machine, self.sv = args, machine, services
        self.name = args.scene
        self.work = Path(machine["work_root"]) / self.name
        self.clip = self.work / "clip.mp4"
        self.subjects_dir = self.work / "subjects"
        self.subjects = self.subjects_dir / "subjects.json"
        self.proposal = self.subjects_dir / "subjects.proposal.json"
        self.scale_file = self.work / "scale.json"
        self.log = self.work / "driver.log"
        self.state_path = self.work / "driver_state.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.is_file() else {"steps": {}}
        self.forced = set(STEPS[STEPS.index(args.from_step):]) if args.from_step else set()

    # -- bookkeeping
    def done(self, step: str, digest: str, outputs: list[Path], respect_force: bool = True) -> bool:
        record = self.state["steps"].get(step)
        return ((not respect_force or step not in self.forced) and record is not None and record["digest"] == digest
                and all(Path(o).exists() for o in outputs))

    def mark(self, step: str, digest: str, outputs: list[Path]) -> None:
        self.state["steps"][step] = {"digest": digest, "outputs": [str(o) for o in outputs],
                                     "finishedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        write_json(self.state_path, self.state)

    def banner(self, step: str, text: str) -> None:
        print(f"\n=== {step}: {text}", flush=True)

    def call(self, command, cwd=None, env=None):
        self.work.mkdir(parents=True, exist_ok=True)
        return self.sv.run(command, cwd=cwd, env=env, log=self.log)

    def fail(self, step: str, code: int, tail: str):
        raise DriverError(f"{step} failed (exit {code}); see {self.log}\n{tail[-600:]}")

    # -- step 1
    def ingest(self):
        a = self.args
        source = Path(a.video).expanduser().resolve()
        if not source.is_file():
            raise DriverError(f"video not found: {source}", 2)
        stat = source.stat()
        parts = ["ingest-v1", source, stat.st_size, int(stat.st_mtime), a.start, a.seconds]
        if a.frames:
            parts.append(f"frames={a.frames}")      # only when given, so scenes cut before --frames existed stay valid
        digest = sha256_text(*parts)
        if self.done("ingest", digest, [self.clip]):
            return self.banner("ingest", "skipped (unchanged)")
        length = f"{a.frames} frames" if a.frames else f"{a.seconds or 'the whole video'} s"
        self.banner("ingest", f"cutting {length} from {a.start} s")
        command = ["ffmpeg", "-y", "-v", "error", "-ss", str(a.start), "-i", str(source)]
        if a.frames:
            command += ["-frames:v", str(a.frames)]   # exact count: Vista4D's model takes exactly 49 frames
        elif a.seconds:
            command += ["-t", str(a.seconds)]
        command += ["-an", "-c:v", "libx264", "-preset", "slow", "-crf", "12", "-pix_fmt", "yuv420p", str(self.clip)]
        code, tail = self.call(command)
        if code != 0:
            self.fail("ingest", code, tail)
        frames = self.count_frames()
        print(f"clip: {frames} frames")
        if a.frames and frames != a.frames:
            raise DriverError(f"the clip has {frames} frames, not {a.frames}: the video ends before "
                              f"{a.start} s + {a.frames} frames", 2)
        if frames > MAX_COMFORT_FRAMES:
            print(f"WARNING: {frames} frames is long for one reconstruction (memory and time); "
                  f"consider --seconds. Continuing.", file=sys.stderr)
        self.mark("ingest", digest, [self.clip])

    def count_frames(self) -> int:
        result = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                                 "stream=nb_read_frames", "-of", "default=nw=1:nk=1", str(self.clip)],
                                capture_output=True, text=True)
        try:
            return int(result.stdout.strip())
        except ValueError:
            return 0

    # -- step 2
    def with_network(self, action):
        """Run `action` with the gateway reachable; open (and later close) a net2 session only if none works."""
        if self.sv.gateway_answers():
            print("[network] gateway already reachable; keeping the existing session")
            return action()
        net2 = os.environ.get("NET2_CMD")
        if not net2:
            raise DriverError(f"{GATEWAY} does not answer and NET2_CMD is not set; open the network and rerun", 1)
        print(f"[network] gateway not reachable; {net2} login")
        code, tail = self.sv.run([net2, "login"], log=self.log)
        if code != 0:
            self.fail("network login", code, tail)
        try:
            deadline = time.time() + float(os.environ.get("NET2_WAIT_SECONDS", 90))
            while not self.sv.gateway_answers():
                if time.time() > deadline:
                    raise DriverError(f"{GATEWAY} did not become reachable after net2 login", 1)
                self.sv.sleep(3)
            return action()
        finally:
            self.sv.run([net2, "logout"], log=self.log)

    def subjects_step(self):
        a = self.args
        digest = sha256_text("subjects-v1", sha256_file(self.clip), a.prompt, os.environ.get("SUBJECTS_MODEL", ""))
        if self.done("subjects", digest, [self.subjects, self.proposal]) and not a.force_subjects:
            self.banner("subjects", "skipped (unchanged)")
        else:
            self.banner("subjects", "asking the VLM what to segment")
            command = [sys.executable, HERE / "propose_subjects.py", "--video", self.clip, "--out", self.subjects_dir,
                       "--slug", self.name, "--prompt", a.prompt]
            if a.force_subjects:
                command.append("--force")
            code, tail = self.with_network(lambda: self.call(command, env=self.child_env()))
            if code != 0:
                self.fail("subjects", code, tail)
            self.mark("subjects", digest, [self.subjects, self.proposal])
        doc = json.loads(self.subjects.read_text())
        for s in doc["subjects"]:
            print(f"  subject {s['id']}: '{s['phrase']}' (fallback '{s.get('fallback_phrase')}'), "
                  f"{s['kind']}, instances={s['instances']}")
        if a.review:
            raise DriverError(f"stopped for review: edit {self.subjects} if needed, then rerun without --review", 3)

    def child_env(self):
        env = dict(os.environ)
        dotenv = REPO / ".env"
        if dotenv.is_file():
            for line in dotenv.read_text().splitlines():
                match = re.match(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)$", line)
                if match and match.group(1) not in env:
                    env[match.group(1)] = match.group(2).strip().strip("'\"")
        return env

    # -- step 3
    def run_dir(self, n: int) -> Path:
        return self.work / f"run-{n}"

    def pipeline_step(self):
        m = self.machine
        base = {k: v for k, v in pipeline_config(m, self.clip, self.subjects, Path("RUN"), self.name).items()}
        digest = sha256_text("pipeline-v1", json.dumps(base, sort_keys=True), sha256_file(self.clip), sha256_file(self.subjects))
        n = self.state.get("runIndex", 1)
        previous = self.state.get("pipelineDigest")

        def outputs_of(index: int) -> list[Path]:
            run_ = self.run_dir(index)
            return [run_ / "scene" / "scene.environment.json", run_ / "scene" / "scene.tracking.json",
                    run_ / "frontend" / "frontend.npz", run_ / "segmentation" / "masks.npz"]

        complete = self.done("pipeline", digest, outputs_of(n), respect_force=False)
        if previous is not None and (previous != digest or (complete and "pipeline" in self.forced)):
            n += 1                    # inputs changed (or a redo was asked for): the old run cannot be resumed, keep it
            print(f"starting run-{n}; run-{n - 1} is kept")
        run, outputs = self.run_dir(n), outputs_of(n)
        if self.done("pipeline", digest, outputs) and self.state.get("runIndex") == n:
            return self.banner("pipeline", f"skipped (run-{n} complete)")
        self.state.update(runIndex=n, pipelineDigest=digest)
        write_json(self.state_path, self.state)
        config_path = self.work / f"config-run-{n}.json"
        write_json(config_path, pipeline_config(m, self.clip, self.subjects, run, self.name))
        self.banner("pipeline", f"run-{n} (8 stages with SAM 3)")
        need_mib = int(max(m.get("frontend_memory_gb", 60), m.get("tracker_memory_gb", 55), m.get("sam_memory_gb", 32)) * 1024)
        need_mib = int(self.args.gpu_wait_mib or need_mib)
        for attempt in range(self.args.retries + 1):
            self.wait_for_gpu(int(m.get("gpu", 0)), need_mib)
            command = [sys.executable, HERE / "run_pipeline_sam3.py", "--config", config_path, "--handoff", m["handoff"]]
            if run.exists() and any(run.iterdir()):
                command.append("--resume")
            code, tail = self.call(command, env=self.child_env())
            if code == 0:
                break
            if not OOM.search(tail) or attempt == self.args.retries:
                self.fail("pipeline", code, tail)
            print(f"out of GPU memory (attempt {attempt + 1}); waiting for free memory, then resuming", flush=True)
        missing = [str(o) for o in outputs if not o.exists()]
        if missing:
            raise DriverError("the pipeline finished but these outputs are missing: " + ", ".join(missing))
        self.mark("pipeline", digest, outputs)

    def wait_for_gpu(self, gpu: int, need_mib: int) -> None:
        deadline = time.time() + self.args.wait_hours * 3600
        announced = False
        while True:
            free = self.sv.gpu_free_mib(gpu)
            if free is None or free >= need_mib:
                return
            if time.time() > deadline:
                raise DriverError(f"GPU {gpu} never had {need_mib} MiB free ({free} MiB free now)")
            if not announced:
                print(f"waiting for GPU {gpu}: {free} MiB free, {need_mib} MiB needed", flush=True)
                announced = True
            self.sv.sleep(60)

    # -- step 4
    def scale_step(self):
        a = self.args
        run = self.run_dir(self.state["runIndex"])
        tracking = run / "scene" / "scene.tracking.json"
        digest = sha256_text("scale-v1", sha256_file(tracking), sha256_file(self.subjects), a.meters_per_unit, a.human_height)
        if self.done("scale", digest, [self.scale_file]):
            return self.banner("scale", f"skipped ({json.loads(self.scale_file.read_text())['metersPerUnit']} m/unit)")
        self.banner("scale", "metres per scene unit")
        if a.meters_per_unit:
            result = {"schemaVersion": "1.0", "kind": "sceneScaleEstimate", "metersPerUnit": a.meters_per_unit,
                      "method": "manual", "warnings": []}
        else:
            masks = run / "segmentation" / "masks.npz"
            try:
                result = estimate_scale.estimate(json.loads(tracking.read_text()), json.loads(self.subjects.read_text()),
                                                 estimate_scale.load_masks(masks), a.human_height)
            except estimate_scale.Unavailable as error:
                raise DriverError(f"no scale estimate: {error}\nRerun with --meters-per-unit F once you know a factor.", 4)
        for warning in result["warnings"]:
            print(f"WARNING (scale): {warning}", file=sys.stderr)
        write_json(self.scale_file, result)
        print(f"metersPerUnit = {result['metersPerUnit']} ({result['method']})")
        self.mark("scale", digest, [self.scale_file])

    # -- step 5
    def register_step(self):
        a = self.args
        run = self.run_dir(self.state["runIndex"])
        proposal = json.loads(self.proposal.read_text())
        scale = json.loads(self.scale_file.read_text())
        description = a.description or proposal.get("sceneDescription", "")
        subject_ref = proposal.get("subjectRef", "")
        registry = REPO / "video" / self.name / "scene.json"
        digest = sha256_text("register-v1", scale["metersPerUnit"], description, subject_ref, run,
                             sha256_file(run / "scene" / "scene.tracking.json"))
        if self.done("register", digest, [registry]):
            return self.banner("register", "skipped (unchanged)")
        self.banner("register", f"video/{self.name}")
        command = ["npm", "run", "video:register", "--", "--scene", self.name,
                   "--environment", run / "scene" / "scene.environment.json", "--tracking", run / "scene" / "scene.tracking.json",
                   "--meters-per-unit", scale["metersPerUnit"], "--video", self.clip, "--frontend", run / "frontend" / "frontend.npz"]
        if description:
            command += ["--description", description]
        code, tail = self.call(command, cwd=REPO)
        if code != 0:
            self.fail("register", code, tail)
        document = json.loads(registry.read_text())
        if subject_ref:
            document["subjectRef"] = subject_ref
        document["scale"] = {"metersPerUnit": scale["metersPerUnit"], "method": scale["method"],
                             "assumedAdultHeightMeters": scale.get("assumedAdultHeightMeters"),
                             "floor": scale.get("floor"), "subjects": scale.get("subjects"), "warnings": scale["warnings"]}
        document["pipelineRun"] = str(run)
        write_json(registry, document)
        self.mark("register", digest, [registry])

    def execute(self):
        steps = {"ingest": self.ingest, "subjects": self.subjects_step, "pipeline": self.pipeline_step,
                 "scale": self.scale_step, "register": self.register_step}
        for step in STEPS:
            steps[step]()
        print(f"\nScene '{self.name}' is ready: video/{self.name}/\nMake a shot with:\n"
              f"  bash scripts/ttm/shot.sh {self.name} \"<your camera request>\" --auto-lens")


def plan(args, machine) -> int:
    work = Path(machine["work_root"]) / args.scene
    print(f"scene {args.scene}: work folder {work}")
    for step in STEPS:
        print(f"  - {step}")
    print(f"machine: {json.dumps({k: machine[k] for k in ('python', 'handoff', 'sam3_checkpoint')}, indent=2)}")
    return 0


def parse(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scene", help="scene name (lowercase letters, digits, hyphens); becomes video/<scene>/")
    ap.add_argument("--video")
    ap.add_argument("--prompt", default="", help="the camera request (a hint for what matters)")
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--seconds", type=float)
    ap.add_argument("--frames", type=int, help="cut exactly this many frames from --start instead of --seconds "
                                               "(49 for a Vista4D scene)")
    ap.add_argument("--machine", type=Path, default=Path(os.environ.get("SCENE_MACHINE", REPO / "machine.json")))
    ap.add_argument("--meters-per-unit", type=float)
    ap.add_argument("--human-height", type=float, default=estimate_scale.DEFAULT_HEIGHT_M)
    ap.add_argument("--description")
    ap.add_argument("--from", dest="from_step", choices=STEPS)
    ap.add_argument("--review", action="store_true")
    ap.add_argument("--force-subjects", action="store_true")
    ap.add_argument("--retries", type=int, default=2, help="extra attempts after a GPU out-of-memory failure")
    ap.add_argument("--gpu-wait-mib", type=int, default=0, help="free GPU memory to wait for (default: the largest stage cap)")
    ap.add_argument("--wait-hours", type=float, default=24)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--init-machine-from", type=Path, help="create --machine from an existing pipeline config.json")
    ap.add_argument("--handoff", help="with --init-machine-from: the supervisor's spatracker_handoff folder")
    ap.add_argument("--work-root", help="with --init-machine-from: where heavy outputs go")
    return ap.parse_args(argv)


def main(argv=None, services: Services | None = None) -> int:
    args = parse(argv)
    try:
        if args.init_machine_from:
            return init_machine(args)
        if not args.scene or not args.video:
            raise DriverError("--scene and --video are required", 2)
        if not SLUG.match(args.scene):
            raise DriverError("--scene must be lowercase letters, digits and hyphens (it becomes a folder name)", 2)
        if args.seconds is not None and args.seconds <= 0:
            raise DriverError("--seconds must be positive", 2)
        if args.frames is not None and (args.frames <= 0 or args.seconds is not None):
            raise DriverError("--frames must be positive and cannot be combined with --seconds", 2)
        if args.meters_per_unit is not None and args.meters_per_unit <= 0:
            raise DriverError("--meters-per-unit must be positive", 2)
        machine = load_machine(args.machine)
        if args.dry_run:
            return plan(args, machine)
        Scene(args, machine, services or Services()).execute()
        return 0
    except DriverError as error:
        print(f"\nbuild_scene: {error}", file=sys.stderr)
        return error.code


if __name__ == "__main__":
    sys.exit(main())
