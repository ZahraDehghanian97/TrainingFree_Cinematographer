import type { CameraOptimizerInput, CameraStateSample, CompiledLossPlan } from "../types";
import type { ObjectiveEvaluator } from "../solver/objective";
import { DEFAULT_OPTIONS } from "../config/defaults";
import { initializeCameraStates } from "./index";
import { seedMotionKey, type SeedChoices } from "./seed-defaults";
import { minimumAngularProgress, minimumTranslationProgress } from "../shared/movement-preferences";
import { samplePrimitiveSubject } from "../scene/primitive-context";
import { FramingCoverageError } from "./framing-distance";

export interface SceneAwareSeedResult {
  states: CameraStateSample[];
  /** Null when the unsearched baseline has a non-finite objective. */
  baselineLoss: number | null;
  evaluatedCandidateCount: number;
  /** Only with TFC_SEED_DUMP set: the best candidates, the baseline and the chosen one (debugging the search). */
  seedDump?: SeedDump;
}

/** One evaluated seed: what it chose, how it scored, and how far it moves the camera. */
export interface SeedDumpEntry {
  choices: Record<string, unknown>;
  loss: number;
  safety: number;
  pathMeters: number;
  maxStepMeters: number;
  firstStepMeters: number;
  /** Lens at the first, second and last seed sample (a jump after a pinned lens shows here). */
  fovYDegrees: [number, number, number];
  /** The largest weighted terms of this seed's loss, by term type (only for the listed entries). */
  topTerms?: Array<[string, number]>;
}

export interface SeedDump {
  baseline: SeedDumpEntry | null;
  chosen: SeedDumpEntry | null;
  /** The best candidates by the search's own ordering (safe first, then loss + 1e5 x safety). */
  best: SeedDumpEntry[];
  /** The shortest candidates evaluated, whatever their score: were near-still paths tried at all? */
  shortest: SeedDumpEntry[];
}

const SEED_DUMP_SIZE = 10;

function dumpEntry(choices: SeedChoices, states: readonly CameraStateSample[], loss: number, safety: number): SeedDumpEntry {
  let pathMeters = 0;
  let maxStepMeters = 0;
  for (let index = 1; index < states.length; index += 1) {
    const step = Math.hypot(...states[index]!.position.map((value, axis) => value - states[index - 1]!.position[axis]!));
    pathMeters += step;
    maxStepMeters = Math.max(maxStepMeters, step);
  }
  const firstStepMeters = states.length > 1
    ? Math.hypot(...states[1]!.position.map((value, axis) => value - states[0]!.position[axis]!)) : 0;
  return {
    choices: {
      ...choices,
      ...(choices.movementAmounts ? { movementAmounts: Object.fromEntries(choices.movementAmounts) } : {}),
    },
    loss, safety, pathMeters, maxStepMeters, firstStepMeters,
    fovYDegrees: [states[0]?.fovYDegrees ?? NaN, states[1]?.fovYDegrees ?? NaN, states.at(-1)?.fovYDegrees ?? NaN],
  };
}

/** The five largest weighted terms of a seed, summed by term type. */
function topTerms(evaluator: ObjectiveEvaluator, states: CameraStateSample[]): Array<[string, number]> {
  const byType = new Map<string, number>();
  for (const entry of evaluator.evaluate(states, true).breakdown) {
    byType.set(entry.type, (byType.get(entry.type) ?? 0) + entry.weightedLoss);
  }
  return [...byType].sort((a, b) => b[1] - a[1]).slice(0, 5);
}

/**
 * Explore coherent whole-shot choices before optimizing individual samples.
 * A local solver cannot move an entire arc to the other side of a wall through
 * small independent steps. These choices change only the seed, never the plan.
 */
export function selectSceneAwareSeed(
  input: CameraOptimizerInput,
  plan: CompiledLossPlan,
  times: readonly number[],
  initialFov: number,
  minimumCameraY: number | undefined,
  evaluator: ObjectiveEvaluator,
  projectMotion?: (states: CameraStateSample[]) => void,
): SceneAwareSeedResult {
  const minimumDistance = input.options?.minimumMovementDistance
    ?? DEFAULT_OPTIONS.minimumMovementDistance;
  const baseline = initializeCameraStates(input, plan, times, initialFov, minimumCameraY);
  const movements = new Map<string, number[]>();
  // Each searched move at its "not done" value (0 m, 0 rad, zoom factor 1): see the stillness candidate below.
  const stillAmounts = new Map<string, number>();
  for (const primitive of plan.primitives) {
    const p = primitive.parameters;
    const key = seedMotionKey(primitive);
    if (primitive.type === "angularProgress" || primitive.type === "rollProgress") {
      if (typeof (p.fullTargetDelta ?? p.targetDelta) === "number") continue;
      const minimumAngle = minimumAngularProgress(input, primitive);
      const angles = [...new Set([minimumAngle * 1.1,
        ...(p.mode === "orbit" ? [Math.PI / 4, Math.PI / 2, Math.PI * 3 / 4, Math.PI]
          : [Math.PI / 12, Math.PI / 6, Math.PI / 4]),
      ])].filter((angle) => angle >= minimumAngle);
      movements.set(key, typeof p.sign === "number" ? angles : [...angles, ...angles.map((angle) => -angle)]);
      stillAmounts.set(key, 0);
    } else if (primitive.type === "totalProgressTarget" || primitive.type === "radiusSchedule") {
      if (typeof (p.fullTargetDistance ?? p.targetDistance ?? p.deltaRadius) === "number") continue;
      const startTime = typeof p.motionStartTime === "number" ? p.motionStartTime : primitive.startTime;
      const state = baseline.reduce((nearest, candidate) => Math.abs(candidate.time - startTime)
        < Math.abs(nearest.time - startTime) ? candidate : nearest);
      const target = samplePrimitiveSubject(input, primitive, startTime);
      const minimum = primitive.type === "totalProgressTarget"
        ? minimumTranslationProgress(input, primitive, state.position, target?.center) : minimumDistance;
      movements.set(key, [...new Set([minimum * 1.1, minimum * 1.5, minimum * 2,
        0.5, 1, 2, 4, 8, 16])].filter((distance) => distance >= minimum));
      stillAmounts.set(key, 0);
    } else if (primitive.type === "intrinsicsProgress") {
      if (typeof (p.fullFactor ?? p.factor) === "number") continue;
      // A driver/face close-up can require several times the starting focal
      // length. Restricting the coherent seeds to tiny zooms trapped the local
      // search in a wide composition even with an explicit close-up endpoint.
      movements.set(key, [1.1, 1.25, 1.5, 2, 3, 4, 6, 8]);
      stillAmounts.set(key, 1);
    }
  }

  let bestChoices: SeedChoices = {};
  let bestStates: CameraStateSample[] = [];
  let bestLoss = Infinity;
  let bestSafety = Infinity;
  let baselineLoss: number | null = null;
  let evaluatedCandidateCount = 0;
  // Debugging the search only: costs a little bookkeeping per candidate, changes no choice.
  const dumping = Boolean(process.env.TFC_SEED_DUMP);
  const dumped: SeedDumpEntry[] = [];
  const dumpedStates = new Map<SeedDumpEntry, CameraStateSample[]>();
  let baselineEntry: SeedDumpEntry | null = null;
  let chosenEntry: SeedDumpEntry | null = null;
  const consider = (choices: SeedChoices, initializedStates?: CameraStateSample[]): void => {
    let states: CameraStateSample[];
    try {
      states = initializedStates
        ?? initializeCameraStates(input, plan, times, initialFov, minimumCameraY, choices);
    } catch (error) {
      if (error instanceof FramingCoverageError) return;
      throw error;
    }
    projectMotion?.(states);
    const safety = evaluator.safetyViolation(states);
    const loss = evaluator.evaluate(states, false).total;
    evaluatedCandidateCount += 1;
    if (initializedStates === baseline) baselineLoss = Number.isFinite(loss) ? loss : null;
    const entry = dumping ? dumpEntry(choices, states, loss, safety) : null;
    if (entry) {
      dumped.push(entry);
      dumpedStates.set(entry, states);
      if (initializedStates === baseline) baselineEntry = entry;
    }
    if (!Number.isFinite(loss) || !Number.isFinite(safety)) return;
    const safe = safety <= 1e-6;
    const bestSafe = bestSafety <= 1e-6;
    // Once a feasible path exists, composition cannot buy a wall intersection.
    // While infeasible, retain semantic cost so search does not choose a wildly
    // different shot merely to reduce an unavoidable hard-keyframe collision.
    if ((safe && !bestSafe) || (safe === bestSafe
      && loss + 1e5 * safety < bestLoss + 1e5 * bestSafety - 1e-9)) {
      bestChoices = choices;
      bestStates = states;
      bestLoss = loss;
      bestSafety = safety;
      chosenEntry = entry;
    }
  };
  consider({}, baseline);
  const compactAmounts = new Map([...movements].map(([key, values]) => [key, values[0]!]));
  // Search both ordinary and compact motion, since a large arbitrary sweep
  // can block every starting bearing in a confined room.
  for (const movementAmounts of [undefined, compactAmounts]) {
    if (movementAmounts && movementAmounts.size === 0) continue;
    for (const fovYDegrees of [initialFov, 35, 70]) {
      for (let direction = 0; direction < 12; direction += 1) {
        consider({ azimuth: direction * Math.PI / 6, fovYDegrees, movementAmounts });
      }
    }
  }
  // Stillness, only as an escape from an avoidable collision: every move without a stated amount left undone,
  // offered only when no moving candidate so far is safe (e.g. every push-in runs into a character walking toward
  // the camera) and the collision is not one the pinned start already forces.
  // Without it the safety ranking picked a 16 m flight past the character over a 2.6 m push on millimetres of
  // penetration (2011_Vn3IRHhPXMo_00044_00001 in E.T.). When a safe moving candidate exists it is not offered,
  // so those shots plan exactly as before.
  // A violation already present at a hard-pinned sample (e.g. a start inside the character) cannot be escaped by
  // any path, so stillness would only trade the shot for nothing there; it is offered only when the best moving
  // candidate is less safe than the pins themselves force.
  const pinnedTimes = [...new Set((input.userKeyframes ?? [])
    .filter((keyframe) => (keyframe.mode ?? "hard") === "hard" && keyframe.position !== undefined)
    .map((keyframe) => times.reduce((nearest, time) =>
      Math.abs(time - keyframe.time) < Math.abs(nearest - keyframe.time) ? time : nearest, times[0]!)))];
  const pinnedSafety = pinnedTimes.length > 0 ? evaluator.safetyViolation(baseline, pinnedTimes) : 0;
  if (stillAmounts.size > 0 && bestSafety > pinnedSafety + 1e-6) consider({ movementAmounts: stillAmounts });
  // Coordinate refinement retains the best combination after every proposal.
  for (let pass = 0; pass < 2; pass += 1) {
    for (const [key, amounts] of movements) {
      for (const amount of amounts) {
        const movementAmounts = new Map(bestChoices.movementAmounts);
        movementAmounts.set(key, amount);
        consider({ ...bestChoices, movementAmounts });
      }
    }
    for (const distanceScale of [0.4, 0.65, 1, 1.5, 2.5]) {
      for (let direction = 0; direction < 12; direction += 1) {
        consider({ ...bestChoices, distanceScale, azimuth: direction * Math.PI / 6 });
      }
    }
    for (const elevation of [0, 0.1, 0.3, 0.6]) consider({ ...bestChoices, elevation });
    for (const fovYDegrees of [25, 35, initialFov, 70, 90]) consider({ ...bestChoices, fovYDegrees });
  }
  if (bestStates.length === 0) throw new Error("No finite camera seed could satisfy the scene's initialization constraints");
  if (!dumping) return { states: bestStates, baselineLoss, evaluatedCandidateCount };
  const finite = dumped.filter((item) => Number.isFinite(item.loss) && Number.isFinite(item.safety));
  const rank = (item: SeedDumpEntry): [number, number] => [item.safety <= 1e-6 ? 0 : 1, item.loss + 1e5 * item.safety];
  const best = [...finite].sort((a, b) => rank(a)[0] - rank(b)[0] || rank(a)[1] - rank(b)[1]).slice(0, SEED_DUMP_SIZE);
  const shortest = [...finite].sort((a, b) => a.pathMeters - b.pathMeters).slice(0, SEED_DUMP_SIZE);
  for (const entry of new Set([...best, ...shortest, baselineEntry, chosenEntry])) {
    const seedStates = entry ? dumpedStates.get(entry) : undefined;
    if (entry && seedStates) entry.topTerms = topTerms(evaluator, seedStates);
  }
  return {
    states: bestStates, baselineLoss, evaluatedCandidateCount,
    seedDump: { baseline: baselineEntry, chosen: chosenEntry, best, shortest },
  };
}
