import type { EnvironmentV1 } from "../types/environment";
import type { CameraDirectionDraft } from "../types/dsl";
import type { SubjectResolver } from "../types/subject-binding";
import { bindCameraDirectionDraft } from "../grounding";
import { solveTimeline } from "../timeline/solver";
import { UnresolvedTimingError } from "../timeline/timing";
import { flattenTimeline } from "../timeline/flattener";
import {
  optimizeCameraTrajectory,
  type CameraOptimizerInput,
  type CameraOptimizerResult,
  type OptimizerOptions,
  type UserCameraKeyframe,
} from "../optimizer";
import {
  generateCameraDirectionDraft,
  repairDraftTiming,
  type DirectorGenerationOptions,
  type DirectorGenerationResult,
  type TimingFailure,
} from "./director";
import {
  createPipelineGroundingResolver,
  type PipelineGroundingOptions,
  type PipelineGroundingResolver,
} from "./grounding-resolver";
import type {
  PipelineStage,
  PipelineStageArtifact,
  PipelineStageStatus,
  PipelineStageTimings,
  PromptPipelineResult,
} from "./types";

export class PipelineAbortError extends Error {
  constructor() {
    super("The pipeline run was cancelled.");
    this.name = "PipelineAbortError";
  }
}

export interface PipelineProgressUpdate {
  stage: PipelineStage;
  status: PipelineStageStatus;
  elapsedMilliseconds?: number;
  artifact?: PipelineStageArtifact;
}

export type PipelineProgressHandler = (
  update: PipelineProgressUpdate,
) => void | Promise<void>;

export type DraftGenerator = (
  prompt: string,
  durationSeconds: number,
  options: DirectorGenerationOptions,
) => Promise<DirectorGenerationResult>;

/** One director repair of a draft whose event timing never resolves (director.ts repairDraftTiming). */
export type TimingRepairer = (
  prompt: string,
  durationSeconds: number,
  draft: CameraDirectionDraft,
  failure: TimingFailure,
  options: DirectorGenerationOptions,
) => Promise<DirectorGenerationResult>;

export type GroundingResolverFactory = (
  environment: EnvironmentV1,
  options: PipelineGroundingOptions,
) => PipelineGroundingResolver;

export interface TrajectoryOptimizerContext {
  abortSignal?: AbortSignal;
}

/**
 * Injectable optimization boundary. The library default remains the synchronous
 * TypeScript optimizer; interactive servers can provide a worker-backed runner.
 */
export type TrajectoryOptimizer = (
  input: CameraOptimizerInput,
  context: TrajectoryOptimizerContext,
) => CameraOptimizerResult | Promise<CameraOptimizerResult>;

export interface RunPromptPipelineOptions {
  director?: DirectorGenerationOptions;
  grounding?: PipelineGroundingOptions;
  optimizer?: OptimizerOptions;
  abortSignal?: AbortSignal;
  onProgress?: PipelineProgressHandler;
  /** Test/custom-provider injection. Production uses the AI SDK implementation. */
  draftGenerator?: DraftGenerator;
  /** Test/production-4D-module injection. Skips the built-in grounding LLM. */
  subjectResolver?: SubjectResolver;
  groundingResolverFactory?: GroundingResolverFactory;
  injectedGroundingModelId?: string;
  trajectoryOptimizer?: TrajectoryOptimizer;
  /**
   * Length of the shot the director should plan, when shorter than the whole
   * environment clock (e.g. a 5 s generative-video window over a 9 s source
   * clip). Defaults to the environment's full duration.
   */
  shotDurationSeconds?: number;
  /**
   * Scene time at which the shot window starts (default 0). Environment events are then searched from here, and
   * the authored scene events are given to the director in shot time (minus this; those outside the window
   * dropped, overlapping ones clamped), matching a plan written from 0. The caller moves the plan itself into the
   * window (scripts/video-shot-lib.ts shiftToWindow).
   */
  windowStart?: number;
  /** Hard/soft camera pins forwarded unchanged to the optimizer. */
  userKeyframes?: UserCameraKeyframe[];
  /**
   * When the timeline cannot start an action (an event that never happens in the scene), the director gets one
   * repair with the timeline's explanation, then grounding and the timeline run again. Default: the director's
   * own repair call. false, or PIPELINE_TIMING_REPAIR=0, turns it off (the shot then fails as before).
   */
  timingRepair?: TimingRepairer | false;
}

const firstLine = (error: unknown): string => (error instanceof Error ? error.message : String(error)).split("\n")[0]!;

/**
 * Authored scene events as the director should see them for a shot window [start, start + length]: times in shot
 * time (scene time minus start), events wholly outside the window dropped, events overlapping its edges clamped.
 * With start 0 and the full length this is the events unchanged.
 */
export function windowEvents(environment: EnvironmentV1, start: number, length: number):
  DirectorGenerationOptions["sceneEvents"] {
  if (!environment.events) return undefined;
  const end = start + length;
  const label = (id: string) => environment.entities.find(entity => entity.id === id)?.label
    ?? environment.semanticAnchors.find(anchor => anchor.id === id)?.label ?? "scene participant";
  return environment.events
    .filter(event => (event.endTime ?? event.time) >= start - 1e-9 && event.time <= end + 1e-9)
    .map(event => {
      const time = Math.max(0, event.time - start);
      const shifted = { label: event.label, time, participants: event.subjects.map(label) };
      return event.endTime === undefined ? shifted : { ...shifted, endTime: Math.min(length, event.endTime - start) };
    });
}

function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) throw new PipelineAbortError();
}

async function report(
  handler: PipelineProgressHandler | undefined,
  update: PipelineProgressUpdate,
): Promise<void> {
  await handler?.(update);
}

/** Pure in-memory composition of both LLM stages, timeline solving, and optimization. */
export async function runPromptPipeline(
  environment: EnvironmentV1,
  directorPrompt: string,
  options: RunPromptPipelineOptions = {},
): Promise<PromptPipelineResult> {
  const totalStartedAt = Date.now();
  const timings: PipelineStageTimings = {
    draft: 0,
    grounding: 0,
    timeline: 0,
    optimization: 0,
    total: 0,
  };
  const abortSignal = options.abortSignal;
  const windowStart = options.windowStart ?? 0;
  if (!Number.isFinite(windowStart) || windowStart < 0) {
    throw new Error(`windowStart must be a finite time >= 0, got ${windowStart}`);
  }
  const directorOptions: DirectorGenerationOptions = {
    ...options.director,
    sceneEvents: windowEvents(environment, windowStart,
      options.shotDurationSeconds ?? environment.clock.durationSeconds - windowStart),
    abortSignal,
  };
  const groundingOptions: PipelineGroundingOptions = {
    ...options.grounding,
    abortSignal,
  };

  throwIfAborted(abortSignal);
  await report(options.onProgress, { stage: "draft", status: "running" });
  const draftStartedAt = Date.now();
  const directorResult = await (options.draftGenerator ?? generateCameraDirectionDraft)(
    directorPrompt,
    options.shotDurationSeconds ?? environment.clock.durationSeconds,
    directorOptions,
  );
  timings.draft = Date.now() - draftStartedAt;
  throwIfAborted(abortSignal);
  await report(options.onProgress, {
    stage: "draft",
    status: "completed",
    elapsedMilliseconds: timings.draft,
    artifact: directorResult.draft,
  });

  await report(options.onProgress, { stage: "grounding", status: "running" });
  const groundingStartedAt = Date.now();
  const groundingResolver = options.subjectResolver
    ?? (options.groundingResolverFactory ?? createPipelineGroundingResolver)(
      environment,
      groundingOptions,
    );
  const grounded = await bindCameraDirectionDraft(
    directorResult.draft,
    {
      directorPrompt,
      scene: { id: environment.id },
    },
    groundingResolver,
  );
  timings.grounding = Date.now() - groundingStartedAt;
  throwIfAborted(abortSignal);
  await report(options.onProgress, {
    stage: "grounding",
    status: "completed",
    elapsedMilliseconds: timings.grounding,
    artifact: {
      resolvedCsl: grounded.csl,
      bindings: grounded.bindings,
    },
  });

  await report(options.onProgress, { stage: "timeline", status: "running" });
  const timelineStartedAt = Date.now();
  // EnvironmentV1 is intentionally always passed: event triggers are resolved
  // against tracked 4D motion rather than placeholder offsets.
  let usedDraft = directorResult;
  let usedGrounding = grounded;
  let timeline: ReturnType<typeof solveTimeline>;
  try {
    timeline = solveTimeline(grounded.csl, environment, { eventsNotBefore: windowStart });
  } catch (error) {
    const repairOff = options.timingRepair === false || process.env.PIPELINE_TIMING_REPAIR === "0";
    if (!(error instanceof UnresolvedTimingError) || repairOff) throw error;
    // One repair, never a loop. The original message stays first, so failure reports read the same.
    const repairer = options.timingRepair || repairDraftTiming;
    await report(options.onProgress, { stage: "draft", status: "running" });
    let repaired: DirectorGenerationResult;
    try {
      repaired = await repairer(
        directorPrompt,
        options.shotDurationSeconds ?? environment.clock.durationSeconds,
        directorResult.draft,
        { actionIds: error.actionIds, explanations: error.explanations },
        directorOptions,
      );
    } catch (repairError) {
      throw new Error(`${error.message}\n(timing repair failed: ${firstLine(repairError)})`, { cause: repairError });
    }
    throwIfAborted(abortSignal);
    await report(options.onProgress, { stage: "draft", status: "completed", artifact: repaired.draft });
    await report(options.onProgress, { stage: "grounding", status: "running" });
    const regrounded = await bindCameraDirectionDraft(
      repaired.draft,
      { directorPrompt, scene: { id: environment.id } },
      groundingResolver,
    );
    throwIfAborted(abortSignal);
    await report(options.onProgress, {
      stage: "grounding",
      status: "completed",
      artifact: { resolvedCsl: regrounded.csl, bindings: regrounded.bindings },
    });
    try {
      timeline = solveTimeline(regrounded.csl, environment, { eventsNotBefore: windowStart });
    } catch (secondError) {
      throw new Error(`${error.message}\n(after one timing repair: ${firstLine(secondError)})`, { cause: secondError });
    }
    usedDraft = repaired;
    usedGrounding = regrounded;
  }
  const flattenedTimeline = flattenTimeline(timeline);
  timings.timeline = Date.now() - timelineStartedAt;
  throwIfAborted(abortSignal);
  await report(options.onProgress, {
    stage: "timeline",
    status: "completed",
    elapsedMilliseconds: timings.timeline,
    artifact: { timeline, flattenedTimeline },
  });

  await report(options.onProgress, { stage: "optimization", status: "running" });
  const optimizationStartedAt = Date.now();
  const optimized = await (options.trajectoryOptimizer ?? optimizeCameraTrajectory)(
    {
      environment,
      timeline: flattenedTimeline,
      ...(options.userKeyframes === undefined ? {} : { userKeyframes: options.userKeyframes }),
      ...(options.optimizer === undefined ? {} : { options: options.optimizer }),
    },
    { abortSignal },
  );
  timings.optimization = Date.now() - optimizationStartedAt;
  throwIfAborted(abortSignal);
  await report(options.onProgress, {
    stage: "optimization",
    status: "completed",
    elapsedMilliseconds: timings.optimization,
    artifact: {
      diagnostics: optimized.diagnostics,
      compiledPlan: optimized.compiledPlan,
    },
  });

  timings.total = Date.now() - totalStartedAt;
  const groundingModelId = "modelId" in groundingResolver
    && typeof groundingResolver.modelId === "string"
    ? groundingResolver.modelId
    : options.injectedGroundingModelId ?? "injected-subject-resolver";
  const groundingRepairModelId = "repairModelId" in groundingResolver
    && typeof groundingResolver.repairModelId === "string"
    ? groundingResolver.repairModelId
    : undefined;

  return {
    schemaVersion: "1.0",
    kind: "cameraPromptPipelineResult",
    environmentId: environment.id,
    prompt: directorPrompt,
    models: {
      director: directorResult.modelId,
      grounding: groundingModelId,
      ...(usedDraft.repairModelId === undefined
        ? {}
        : { repair: usedDraft.repairModelId }),
      ...(groundingRepairModelId === undefined
        ? {}
        : { groundingRepair: groundingRepairModelId }),
    },
    draftCsl: usedDraft.draft,
    bindings: usedGrounding.bindings,
    resolvedCsl: usedGrounding.csl,
    timeline,
    flattenedTimeline,
    diagnostics: optimized.diagnostics,
    compiledPlan: optimized.compiledPlan,
    trajectory: optimized.trajectory,
    timings,
  };
}

/** Convenience helper for tests and integrations that already own draft creation. */
export function fixedDraftGenerator(
  draft: CameraDirectionDraft,
  modelId = "injected-draft-generator",
): DraftGenerator {
  return async () => ({
    draft,
    modelId,
    repairAttempts: 0,
    finishReason: "stop",
  });
}
