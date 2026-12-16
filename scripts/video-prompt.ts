/**
 * Prompt -> camera path for a registered video scene, using the repository's own LLM pipeline.
 *
 *   text prompt --(director LLM)--> CSL draft --(grounding LLM)--> bound CSL
 *               --(timeline solver)--> --(optimizer)--> trajectory   (metres, environment frame)
 *
 * Nothing about the LLM stages is reimplemented: this script calls `runPromptPipeline`
 * (src/pipeline/orchestrator.ts), the same function the Camera Lab web app uses, and adds only what
 * a video shot needs around it:
 *   1. pin the optimizer's first camera to the REAL source camera (hard keyframe, from the tracking sidecar);
 *      --free-start skips this: the optimizer then chooses the start pose itself (e.g. for Vista4D, which does not
 *      need frame 0 to match the source frame the way TTM does)
 *   2. plan only the generated clip's window (default 81 frames at 16 fps = 5.0 s), not the whole clip
 *   3. optionally hold the source lens during the shot (--auto-lens, see video-shot-lib.ts)
 *   4. open the network only for the two LLM stages (NET2_CMD, see below)
 *   5. write every intermediate as a file next to the shot, plus llm.json (models, tokens, timings)
 *
 * Usage (from the repo root; needs AI_GATEWAY_API_KEY in .env or the environment)
 *   npm run video:prompt -- --scene the-pianist --shot arc-a \
 *     --prompt "Slowly orbit the pianist to his right, then settle on a close frame." [--auto-lens]
 *
 * Options
 *   --scene, --shot        folders video/<scene>/shots/<shot>/ (see scripts/video-paths.ts)
 *   --prompt | --prompt-file   the director prompt (exactly one)
 *   --shot-seconds S       shot length planned by the director (default 5.0 = 81 frames at 16 fps)
 *   --start S              clip start inside the source video (default 0; shot window is [S, S+shot-seconds])
 *   --auto-lens            hold the source camera's field of view with a nonSubjectAware constraint
 *   --free-start           do not pin the first camera to the source camera (keyframes.json is written empty)
 *   --iterations N, --output-fps F   optimizer budget / output sampling (defaults: pipeline default, 16)
 *   --no-net2              do not call NET2_CMD (use when the machine already has internet)
 *
 * Network on the server: set NET2_CMD=/var/tmp/net2-control-1029/net2 in .env. The script runs
 * `$NET2_CMD login` before the director call and `$NET2_CMD logout` as soon as grounding has finished
 * (the optimizer needs no network), and always in `finally`.
 */
import * as fs from "node:fs";
import * as path from "node:path";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";

import { generateCameraDirectionDraft, repairDraftTiming } from "../src/pipeline/director";
import { runPromptPipeline, type DraftGenerator, type TimingRepairer } from "../src/pipeline/orchestrator";
import { resolveActionTimings } from "../src/timeline/timing";
import type { SubjectResolver } from "../src/types/subject-binding";
import { EnvironmentRepository } from "../src/pipeline/environment-repository";
import type { DirectorGenerationResult } from "../src/pipeline/director";
import { DEFAULT_OPTIONS } from "../src/optimizer/config/defaults";
import { assertCameraTrajectoryV1 } from "../web/src/trajectory-loader";
import { buildStartPin } from "./pin-start-from-tracking";
import { type SceneRegistry, scenePaths, shotPaths } from "./video-paths";
import { injectLensConstraint, lensRange, shiftToWindow, startPinError, trimTrajectory, waitForReachable } from "./video-shot-lib";

const KNOWN = new Set([
  "--scene", "--shot", "--prompt", "--prompt-file", "--shot-seconds", "--start",
  "--auto-lens", "--iterations", "--output-fps", "--no-net2", "--free-start",
]);
const FLAGS = new Set(["--auto-lens", "--no-net2", "--free-start"]);
// TTM: 81 frames at 16 fps span (81 - 1) / 16 = 5.0 s; the converter renders exactly that window.
export const DEFAULT_SHOT_SECONDS = 80 / 16;

function parseArgs(argv: readonly string[]): Map<string, string> {
  const values = new Map<string, string>();
  for (let index = 0; index < argv.length; index += 1) {
    const [name, inline] = argv[index]!.split("=", 2);
    if (!KNOWN.has(name!)) throw new Error(`Unknown option: ${argv[index]}`);
    values.set(name!, FLAGS.has(name!) ? "1" : inline ?? argv[++index] ?? "");
  }
  return values;
}

function writeJson(filePath: string, value: unknown): void {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, `${JSON.stringify(value, null, 2)}\n`, "utf8");
}

/** Load KEY=VALUE lines from .env without overriding variables that are already set. */
function loadDotEnv(file = path.resolve(process.cwd(), ".env")): void {
  if (!fs.existsSync(file)) return;
  for (const line of fs.readFileSync(file, "utf8").split(/\r?\n/)) {
    const match = /^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$/.exec(line);
    if (!match || line.trim().startsWith("#")) continue;
    if (process.env[match[1]!] === undefined) process.env[match[1]!] = match[2]!.replace(/^(['"])(.*)\1$/, "$2");
  }
}

function net2(command: string | undefined, action: "login" | "logout"): void {
  if (!command) return;
  try {
    execFileSync(command, [action], { stdio: "inherit", timeout: 60_000 });
  } catch (error) {
    // A failed logout must not hide a successful run; a failed login is fatal for the LLM stages.
    if (action === "login") throw new Error(`${command} login failed: ${error instanceof Error ? error.message : error}`);
    console.warn(`warning: ${command} logout failed (${error instanceof Error ? error.message : error})`);
  }
}

export interface ShotRequest {
  scene: string;
  shot: string;
  prompt: string;
  /** Repository root that contains video/ (default: current directory). */
  root?: string;
  start?: number;
  shotSeconds?: number;
  autoLens?: boolean;
  /** Pin the first camera to the source camera (default true). false = the optimizer picks the start pose. */
  pinStart?: boolean;
  iterations?: number;
  outputFps?: number;
  /** Program run with `login` before and `logout` after the LLM stages. */
  net2Command?: string;
  /** Test injection: replaces the director LLM call. */
  draftGenerator?: DraftGenerator;
  /** Test injection: replaces the grounding LLM (see runPromptPipeline). */
  subjectResolver?: SubjectResolver;
  /** One director repair when an event never happens (see runPromptPipeline); false turns it off. */
  timingRepair?: TimingRepairer | false;
}

export async function generateShot(request: ShotRequest) {
  const { scene, shot: shotName, prompt } = request;
  const root = request.root ?? process.cwd();
  const sceneDir = scenePaths(scene, root);
  const shot = shotPaths(scene, shotName, root);
  const environment = await new EnvironmentRepository(sceneDir.environmentDirectory).load(scene);
  const registry = JSON.parse(fs.readFileSync(sceneDir.sceneRegistry, "utf8")) as SceneRegistry;

  const start = request.start ?? 0;
  const requested = request.shotSeconds ?? DEFAULT_SHOT_SECONDS;
  if (!Number.isFinite(start) || start < 0 || !Number.isFinite(requested) || requested <= 0) {
    throw new Error("start must be >= 0 and shotSeconds must be > 0");
  }
  const shotSeconds = Math.min(requested, environment.clock.durationSeconds - start);
  if (shotSeconds <= 0) throw new Error("the shot window is outside the source clip");
  const outputFps = request.outputFps ?? 16;
  const iterations = request.iterations
    ?? (Number(process.env.PIPELINE_OPTIMIZER_ITERATIONS) || DEFAULT_OPTIONS.iterations);
  const autoLens = request.autoLens === true;
  const pinStart = request.pinStart !== false;

  // 1. pin the real source camera at the start of the window (optional). The source camera is still read when
  //    --auto-lens needs its field of view; with neither, the scene does not need a source camera at all.
  const pin = pinStart || autoLens ? buildStartPin(scene, start, root) : undefined;
  const userKeyframes = pinStart && pin ? pin.keyframes : [];
  fs.mkdirSync(shot.directory, { recursive: true });
  writeJson(shot.keyframes, {
    environmentId: scene, keyframes: userKeyframes,
    ...(pinStart ? {} : { note: "start pose not pinned (--free-start): the optimizer chose the first camera" }),
  });
  fs.writeFileSync(shot.prompt, `${prompt}\n`, "utf8");

  // 2./3. the director call is wrapped only to (a) capture token usage, (b) optionally add the lens
  const generate: DraftGenerator = request.draftGenerator ?? generateCameraDirectionDraft;
  let directorResult: DirectorGenerationResult | undefined;
  let lensActions: string[] = [];
  let eventActions: string[] = [];
  // the director writes the shot from t = 0; the scene, the pin and the trim use scene time [start, start + length]
  const place = (result: DirectorGenerationResult): DirectorGenerationResult => {
    directorResult = result;
    const shifted = shiftToWindow(result.draft, start);
    eventActions = shifted.eventTriggeredActionIds;
    if (!autoLens || !pin) return { ...result, draft: shifted.draft };
    const injected = injectLensConstraint(shifted.draft, pin.fovYDegrees);
    lensActions = injected.actionIds;
    return { ...result, draft: injected.draft };
  };
  const draftGenerator: DraftGenerator = async (text, duration, options) => place(await generate(text, duration, options));
  // A timing repair works on the director's own draft (shot time, no injected lens), then is placed the same way.
  const repairBase = request.timingRepair === false ? false : (request.timingRepair ?? repairDraftTiming);
  const timingRepair: TimingRepairer | false = repairBase === false ? false
    : async (text, duration, _placedDraft, failure, options) =>
      place(await repairBase(text, duration, directorResult!.draft, failure, options));

  // 4. network only while the LLMs run, and only a session this script opened itself.
  //    If the Gateway already answers, someone (you, in the shell) has a working session: leave it alone.
  //    Calling `net2 login` again, or `logout` afterwards, used to cut that session and left the route dead.
  let online = false;
  const goOffline = (): void => {
    if (!online) return;
    online = false;
    net2(request.net2Command, "logout");
  };
  if (request.net2Command !== undefined) {
    const gateway = process.env.AI_GATEWAY_BASE_URL ?? "https://ai-gateway.vercel.sh";
    const alreadyOpen = await waitForReachable(gateway, 8_000).then((status) => status, () => undefined);
    if (alreadyOpen !== undefined) {
      console.log(`[network] ${gateway} already reachable (HTTP ${alreadyOpen}); keeping the existing session`);
    } else {
      net2(request.net2Command, "login");
      online = true;   // from here on, this script is responsible for logging out
      // `net2 login` returns before traffic flows; wait until the Gateway answers (any HTTP status counts).
      try {
        const status = await waitForReachable(gateway, Number(process.env.NET2_WAIT_SECONDS ?? 90) * 1000);
        console.log(`[network] ${gateway} reachable after login (HTTP ${status})`);
      } catch (error) {
        goOffline();
        throw error;
      }
    }
  }

  let result;
  try {
    result = await runPromptPipeline(environment, prompt, {
      shotDurationSeconds: shotSeconds,
      windowStart: start,              // events searched from the window start; scene events given in shot time
      userKeyframes,
      draftGenerator,
      timingRepair,
      ...(request.subjectResolver === undefined ? {} : { subjectResolver: request.subjectResolver }),
      optimizer: { iterations, outputFps },
      onProgress: (update) => {
        console.log(`[${update.stage}] ${update.status}${update.elapsedMilliseconds === undefined ? "" : ` (${(update.elapsedMilliseconds / 1000).toFixed(1)} s)`}`);
        // Offline once the timeline resolved: a timing repair (one more director and grounding call) may follow
        // the first grounding.
        if (update.stage === "timeline" && update.status === "completed") goOffline();
      },
    });
  } finally {
    goOffline();
  }

  // 5. outputs, same names as optimize-video-environment.ts so TTM tooling is unchanged
  const end = result.resolvedCsl.totalDuration;          // already in scene time (shiftToWindow)
  const plannedSeconds = end - start;
  const trajectory = trimTrajectory(result.trajectory, start, end);
  assertCameraTrajectoryV1(trajectory);
  const lens = lensRange(trajectory);
  const pinError = pinStart && pin ? startPinError(trajectory, pin.keyframes[0]!) : null;

  writeJson(shot.directorDraft, result.draftCsl);
  writeJson(shot.csl, result.resolvedCsl);
  writeJson(shot.binding, { schemaVersion: "1.0", bindings: result.bindings });
  writeJson(shot.timeline, result.timeline);
  writeJson(shot.trajectory, trajectory);
  writeJson(shot.diagnostics, { diagnostics: result.diagnostics, compiledPlan: result.compiledPlan });
  writeJson(shot.llm, {
    schemaVersion: "1.0",
    kind: "videoShotLlmRecord",
    models: result.models,
    directorUsage: directorResult?.usage ?? null,
    directorRepairAttempts: directorResult?.repairAttempts ?? null,
    groundingUsage: null, // the orchestrator does not expose grounding token usage
    timingsMilliseconds: result.timings,
  });
  const warnings: string[] = [];
  if (lens && lens.max - lens.min > 0.5) {
    warnings.push(`lens drifts ${lens.min.toFixed(2)}-${lens.max.toFixed(2)} deg during the shot`
      + `${pin ? ` (source ${pin.fovYDegrees.toFixed(2)})` : ""}; `
      + (autoLens ? "check the CSL" : "rerun with --auto-lens to hold it"));
  }
  // event-triggered actions: where they landed (events are searched from the window start, so inside the shot)
  const eventStarts: Record<string, number> = {};
  if (eventActions.length > 0) {
    for (const timed of resolveActionTimings(result.resolvedCsl.sections, result.resolvedCsl.totalDuration, environment,
      { eventsNotBefore: start })) {
      if (eventActions.includes(timed.id)) eventStarts[timed.id] = timed.startTime!;
    }
  }
  if (Math.abs(plannedSeconds - shotSeconds) > 0.01) {
    warnings.push(`the director planned ${plannedSeconds} s but ${shotSeconds} s was requested; `
      + `TTM renders ${shotSeconds} s, so the end of the plan would be cut or the clip would be too short`);
  }
  if (pinError !== null && pinError > 0.01) warnings.push(`first sample is ${pinError.toFixed(3)} m from the pinned source camera`);
  const metadata = {
    schemaVersion: "1.0",
    kind: "videoShotMetadata",
    sceneId: scene,
    shotId: shotName,
    environmentId: environment.id,
    origin: "prompt-pipeline",
    promptSha256: createHash("sha256").update(prompt).digest("hex"),
    metersPerTrackerUnitApplied: registry.metersPerTrackerUnitApplied,
    sourceEnvironmentSha256: registry.sourceEnvironmentSha256,
    options: {
      iterations, outputFps, windowStartSeconds: start, windowEndSeconds: end,
      requestedShotSeconds: shotSeconds, autoLens, pinStart, planShiftedBySeconds: start, eventActionStartSeconds: eventStarts,
    },
    sourceCamera: pin ? { fovYDegrees: pin.fovYDegrees, sampleTime: pin.sourceTime } : null,
    lensInjectedActionIds: lensActions,
    lensRangeDegrees: lens,
    startPinErrorMeters: pinError,
    warnings,
    referenceType: "optimizer-output",
    measuredGroundTruth: false,
  };
  writeJson(shot.metadata, metadata);
  return { result, trajectory, metadata, shot };
}

async function main(): Promise<void> {
  loadDotEnv();
  const args = parseArgs(process.argv.slice(2));
  const scene = args.get("--scene");
  const shot = args.get("--shot");
  if (!scene || !shot) throw new Error("--scene and --shot are required");
  if (args.has("--prompt") === args.has("--prompt-file")) throw new Error("pass exactly one of --prompt or --prompt-file");
  const prompt = (args.has("--prompt") ? args.get("--prompt")! : fs.readFileSync(args.get("--prompt-file")!, "utf8")).trim();
  if (prompt.length === 0) throw new Error("the prompt is empty");
  if (!process.env.AI_GATEWAY_API_KEY && !process.env.VERCEL_OIDC_TOKEN) {
    throw new Error("AI_GATEWAY_API_KEY is not set (put it in .env; see .env.example).");
  }
  const number = (name: string): number | undefined => args.has(name) ? Number(args.get(name)) : undefined;
  const { result, trajectory, metadata, shot: shotFiles } = await generateShot({
    scene, shot, prompt,
    ...(number("--start") === undefined ? {} : { start: number("--start")! }),
    ...(number("--shot-seconds") === undefined ? {} : { shotSeconds: number("--shot-seconds")! }),
    ...(number("--iterations") === undefined ? {} : { iterations: number("--iterations")! }),
    ...(number("--output-fps") === undefined ? {} : { outputFps: number("--output-fps")! }),
    autoLens: args.has("--auto-lens"),
    pinStart: !args.has("--free-start"),
    ...(args.has("--no-net2") || !process.env.NET2_CMD ? {} : { net2Command: process.env.NET2_CMD }),
  });
  const d = result.diagnostics;
  const lens = metadata.lensRangeDegrees;
  console.log(`${scene}/${shot}: loss ${d.initialLoss.toFixed(3)} -> ${d.finalLoss.toFixed(3)}, `
    + `${trajectory.samples.length} samples, lens ${lens ? `${lens.min.toFixed(2)}-${lens.max.toFixed(2)}` : "n/a"} deg`
    + ` -> ${path.relative(process.cwd(), shotFiles.trajectory)}`);
  for (const warning of metadata.warnings) console.warn(`warning: ${warning}`);
}

if (require.main === module) {
  main().catch((error) => {
    console.error(error instanceof Error ? error.message : error);
    process.exit(1);
  });
}
