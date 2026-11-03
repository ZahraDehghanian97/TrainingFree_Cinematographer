/**
 * Small, side-effect-free helpers used by `video-prompt.ts` (and unit-tested without any network):
 *   - injectLensConstraint : optional `--auto-lens`, hold the source camera's lens during the shot
 *   - trimTrajectory       : keep only the shot window of an optimizer trajectory
 *   - lensRange            : min/max vertical fov of a trajectory (recorded in metadata)
 *   - startPinError        : how far the solved path starts from the pinned source camera
 */
import type { CameraDirectionDraft } from "../src/types/dsl";
import type { UserCameraKeyframe } from "../src/optimizer/types";
import type { CameraTrajectoryV1 } from "../src/types/trajectory";

export interface LensInjection {
  draft: CameraDirectionDraft;
  /** Ids of the actions that received the lens constraint. */
  actionIds: string[];
}

/**
 * Append `{ nonSubjectAware, intrinsics.fov, allFrames: true }` to every action that does not
 * already fix a field of view. The director never writes the lens (omission means "don't care"),
 * so without this the optimizer is free to drift the lens away from the source frame's lens;
 * TTM then sees a different field of view from the first frame it must keep.
 *
 * Returns a copy; the input draft is not modified.
 */
export function injectLensConstraint(draft: CameraDirectionDraft, fovYDegrees: number): LensInjection {
  if (!Number.isFinite(fovYDegrees) || fovYDegrees <= 0 || fovYDegrees >= 180) {
    throw new Error(`fovYDegrees must be in (0, 180), got ${fovYDegrees}`);
  }
  const copy = JSON.parse(JSON.stringify(draft)) as CameraDirectionDraft;
  const actionIds: string[] = [];
  const rounded = Math.round(fovYDegrees * 100) / 100;
  for (const section of copy.sections) {
    for (const action of section.actions) {
      const constraints = action.constraints ?? [];
      const alreadyFixed = constraints.some((constraint) =>
        constraint.kind !== "general"
        && constraint.config.type === "nonSubjectAware"
        && constraint.config.intrinsics?.fov !== undefined);
      if (alreadyFixed) continue;
      constraints.push({
        config: { type: "nonSubjectAware", intrinsics: { fov: rounded } },
        allFrames: true,
      });
      action.constraints = constraints;
      actionIds.push(action.id);
    }
  }
  return { draft: copy, actionIds };
}

/** Keep samples in [start, end]; the optimizer solves over the whole environment clock. */
export function trimTrajectory(trajectory: CameraTrajectoryV1, start: number, end: number): CameraTrajectoryV1 {
  const samples = trajectory.samples.filter((sample) => sample.t >= start - 1e-9 && sample.t <= end + 1e-9);
  if (samples.length === trajectory.samples.length) return trajectory;
  return { ...trajectory, samples, clock: { ...trajectory.clock, durationSeconds: end } };
}

export function lensRange(trajectory: CameraTrajectoryV1): { min: number; max: number } | null {
  const values = trajectory.samples.flatMap((sample) => sample.fovYDegrees === undefined ? [] : [sample.fovYDegrees]);
  if (values.length === 0) return null;
  return { min: Math.min(...values), max: Math.max(...values) };
}

/** Distance (metres) between the first trajectory sample and the pinned start position. */
export function startPinError(trajectory: CameraTrajectoryV1, pin: UserCameraKeyframe): number | null {
  const first = trajectory.samples[0];
  if (!first || !pin.position) return null;
  return Math.hypot(...first.position.map((value, axis) => value - pin.position![axis]!) as [number, number, number]);
}

/**
 * Poll `url` until it answers with ANY HTTP status (a redirect or 401 still proves the route is open),
 * or throw after `timeoutMs`. `net2 login` returns before outbound traffic actually flows, so the first
 * LLM request used to hit the client's 10 s connect timeout. `fetchImpl` is injectable for tests.
 */
export async function waitForReachable(
  url: string,
  timeoutMs = 90_000,
  options: { intervalMs?: number; attemptTimeoutMs?: number; fetchImpl?: typeof fetch; sleep?: (ms: number) => Promise<void> } = {},
): Promise<number> {
  const { intervalMs = 3000, attemptTimeoutMs = 5000, fetchImpl = fetch } = options;
  const sleep = options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  const deadline = Date.now() + timeoutMs;
  let lastError: unknown;
  for (;;) {
    try {
      const response = await fetchImpl(url, { method: "HEAD", redirect: "manual", signal: AbortSignal.timeout(attemptTimeoutMs) });
      return response.status;
    } catch (error) {
      lastError = error;
    }
    if (Date.now() + intervalMs > deadline) break;
    await sleep(intervalMs);
  }
  throw new Error(`${url} did not become reachable within ${Math.round(timeoutMs / 1000)} s `
    + `(${lastError instanceof Error ? lastError.message : String(lastError)}). Is the network open (net2 login)?`);
}
