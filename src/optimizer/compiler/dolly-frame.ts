import { LossFunctionType } from "../../types/solver";
import { subjectIdsFromParameters } from "../shared/parameter-values";

/**
 * What a dolly's travel is measured against.
 *
 * "world": the camera's own motion along its heading, as a dolly is defined (CameraBench: forward or
 *          backward relative to the ground). A subject on the dolly still sets the framing fallback
 *          (subject-quality.ts) and the distance floor (shared/movement-preferences.ts), but it does not
 *          move the reference: a push-in next to a character walking toward the camera is a forward move,
 *          not a retreat that happens to close the gap.
 * "subject": the travel is measured against a moving subject. Only while a follow or track of that same
 *          subject runs at the same time: then the rig rides with the subject, and "follow the runner and
 *          push in" means gaining on the runner. The reference audit (reference/audit.ts) uses the same
 *          convention for its relative frame.
 *
 * Returns undefined for anything that is not a dolly with a subject (nothing to decide).
 */
export type DollyProgressFrame = "world" | "subject";

const DOLLY_TYPES = new Set<string>([LossFunctionType.DollyInMovement, LossFunctionType.DollyOutMovement]);
const RIDING_TYPES = new Set<string>([LossFunctionType.FollowMovement, LossFunctionType.TrackMovement]);

export function dollyProgressFrame(
  loss: { type: string; parameters?: Record<string, unknown> },
  concurrent: ReadonlyArray<{ type: string; parameters?: Record<string, unknown> }>,
): DollyProgressFrame | undefined {
  if (!DOLLY_TYPES.has(loss.type)) return undefined;
  const subjects = subjectIdsFromParameters(loss.parameters ?? {});
  if (subjects.length === 0) return undefined;
  const ridden = new Set(concurrent
    .filter((other) => RIDING_TYPES.has(other.type))
    .flatMap((other) => subjectIdsFromParameters(other.parameters ?? {})));
  return subjects.some((id) => ridden.has(id)) ? "subject" : "world";
}
