import { assertMovementSubjectReferences } from "../grounding/validation";
import { validatePointConstraintEasing } from "../timeline/easing";
import { validateMotionProfile } from "../optimizer/shared/motion-profiles";
import type { SubjectReference } from "../types/camera";
import type {
  Action,
  CameraDirectionDraft,
  TriggerSpec,
} from "../types/dsl";
import {
  ComparisonOperator,
  RelativeTimeReference,
} from "../types/enums";
import { cameraDirectionDraftSchema } from "./dsl-schema";

const TIME_EPSILON_SECONDS = 1e-9;
const COMPARISON_OPERATORS = new Set<string>(Object.values(ComparisonOperator));

interface IndexedAction {
  action: Action<SubjectReference>;
  path: string;
}

interface RelativeReference {
  actionId: string;
  path: string;
}

interface PartiallyResolvedTiming {
  startTime?: number;
  endTime?: number;
}

function visitTrigger(
  trigger: TriggerSpec<SubjectReference>,
  path: string,
  visitor: (
    trigger: Exclude<TriggerSpec<SubjectReference>, { triggers: unknown }>,
    path: string,
  ) => void,
): void {
  if ("triggers" in trigger) {
    trigger.triggers.forEach((child, index) => {
      visitTrigger(child, `${path}.triggers[${index}]`, visitor);
    });
    return;
  }
  visitor(trigger, path);
}

function indexActions(draft: CameraDirectionDraft): Map<string, IndexedAction> {
  const actions = new Map<string, IndexedAction>();
  draft.sections.forEach((section, sectionIndex) => {
    section.actions.forEach((action, actionIndex) => {
      const path = `sections[${sectionIndex}].actions[${actionIndex}]`;
      const existing = actions.get(action.id);
      if (existing) {
        throw new Error(
          `Duplicate action ID ${JSON.stringify(action.id)} at ${path}; `
          + `first declared at ${existing.path}`,
        );
      }
      actions.set(action.id, { action, path });
    });
  });
  return actions;
}

function validateTriggerSemantics(
  indexed: IndexedAction,
  totalDuration: number,
): RelativeReference[] {
  const relativeReferences: RelativeReference[] = [];
  visitTrigger(indexed.action.trigger, `${indexed.path}.trigger`, (trigger, path) => {
    switch (trigger.type) {
      case "absoluteTime":
        if (trigger.time > totalDuration + TIME_EPSILON_SECONDS) {
          throw new Error(
            `${path}.time=${trigger.time} exceeds totalDuration=${totalDuration}`,
          );
        }
        break;
      case "relativeTime":
        if (Math.abs(trigger.offset) > totalDuration + TIME_EPSILON_SECONDS) {
          throw new Error(
            `${path}.offset must lie within -totalDuration..totalDuration`,
          );
        }
        relativeReferences.push({
          actionId: trigger.actionId,
          path: `${path}.actionId`,
        });
        break;
      case "distance":
        if (!COMPARISON_OPERATORS.has(trigger.operator)) {
          throw new Error(`${path}.operator is not a supported comparison operator`);
        }
        if (!Number.isFinite(trigger.distance) || trigger.distance < 0) {
          throw new Error(`${path}.distance must be nonnegative and finite`);
        }
        if (trigger.after !== undefined) relativeReferences.push({ actionId: trigger.after, path: `${path}.after` });
        break;
      case "velocity":
        if (!COMPARISON_OPERATORS.has(trigger.operator)) {
          throw new Error(`${path}.operator is not a supported comparison operator`);
        }
        if (!Number.isFinite(trigger.speed)) {
          throw new Error(`${path}.speed must be finite`);
        }
        if (trigger.direction === undefined && trigger.speed < 0) {
          throw new Error(`${path}.speed must be nonnegative when direction is omitted`);
        }
        if (trigger.direction !== undefined) {
          const { x, y, z } = trigger.direction;
          if (![x, y, z].every(Number.isFinite) || (x === 0 && y === 0 && z === 0)) {
            throw new Error(`${path}.direction must be a nonzero finite world-space vector`);
          }
        }
        // An event's `after` scope is a dependency like relativeTime: unknown names and
        // cycles are rejected here, where the director's repair step can still fix them.
        if (trigger.after !== undefined) relativeReferences.push({ actionId: trigger.after, path: `${path}.after` });
        break;
    }
  });
  return relativeReferences;
}

/** True when the trigger fires at a fixed time whatever happens in the scene. */
function startsUnconditionally(trigger: TriggerSpec<SubjectReference>): boolean {
  if ("triggers" in trigger) {
    return trigger.operator === "or"
      ? trigger.triggers.some(startsUnconditionally)
      : trigger.triggers.every(startsUnconditionally);
  }
  return trigger.type === "absoluteTime";
}

/**
 * The instructions require at least one action to start at an absolute time. Without one,
 * every action waits on a scene event (directly or through relativeTime), so an event that
 * never happens leaves nothing to plan, and the time before the first event has no direction.
 */
function validateUnconditionalStart(actions: Map<string, IndexedAction>): void {
  if ([...actions.values()].some(({ action }) => startsUnconditionally(action.trigger))) return;
  throw new Error(
    "No action starts unconditionally: every trigger waits on a scene event. Start at least one action "
    + "with absoluteTime (the opening move, or a static hold at absoluteTime 0 when the camera should wait "
    + "for the event).",
  );
}

function validateRelativeReferenceGraph(
  actions: Map<string, IndexedAction>,
  edges: Map<string, RelativeReference[]>,
): void {
  for (const [sourceActionId, references] of edges) {
    for (const reference of references) {
      if (!actions.has(reference.actionId)) {
        throw new Error(
          `${reference.path} on action ${JSON.stringify(sourceActionId)} references `
          + `unknown action ${JSON.stringify(reference.actionId)}`,
        );
      }
    }
  }

  const state = new Map<string, "visiting" | "visited">();
  const stack: string[] = [];
  const visit = (actionId: string): void => {
    if (state.get(actionId) === "visited") return;
    if (state.get(actionId) === "visiting") {
      const cycleStart = stack.indexOf(actionId);
      const cycle = [...stack.slice(cycleStart), actionId];
      throw new Error(`Relative action cycle detected: ${cycle.join(" -> ")}`);
    }

    state.set(actionId, "visiting");
    stack.push(actionId);
    for (const reference of edges.get(actionId) ?? []) visit(reference.actionId);
    stack.pop();
    state.set(actionId, "visited");
  };

  for (const actionId of actions.keys()) visit(actionId);
}

function validateActionDurations(
  actions: Map<string, IndexedAction>,
  totalDuration: number,
): void {
  for (const { action, path } of actions.values()) {
    if (
      action.movement.duration !== undefined
      && action.movement.duration > totalDuration + TIME_EPSILON_SECONDS
    ) {
      throw new Error(
        `${path}.movement.duration=${action.movement.duration} exceeds `
        + `totalDuration=${totalDuration}`,
      );
    }

    const speedKeyframes = action.movement.speedKeyframes ?? [];
    try {
      validateMotionProfile(speedKeyframes);
    } catch (error) {
      throw new Error(`${path}.movement: ${error instanceof Error ? error.message : String(error)}`);
    }
    for (let index = 1; index < speedKeyframes.length; index += 1) {
      if (
        speedKeyframes[index]!.normalizedTime
        <= speedKeyframes[index - 1]!.normalizedTime
      ) {
        throw new Error(
          `${path}.movement.speedKeyframes must be strictly ordered by normalizedTime`,
        );
      }
    }
  }
}

function validatePointConstraintSemantics(actions: Map<string, IndexedAction>): void {
  for (const { action, path } of actions.values()) {
    action.constraints?.forEach((constraint, constraintIndex) => {
      const constraintPath = `${path}.constraints[${constraintIndex}]`;
      validatePointConstraintEasing(constraint.easing);
      if (constraint.allFrames && constraint.easing !== undefined) {
        throw new Error(
          `${constraintPath}.easing can only be used when allFrames is false`,
        );
      }
    });
  }
}

function triggerStartTime(
  trigger: TriggerSpec<SubjectReference>,
  actions: Map<string, IndexedAction>,
  cache: Map<string, PartiallyResolvedTiming>,
): number | undefined {
  if ("triggers" in trigger) {
    const childTimes = trigger.triggers.map((child) =>
      triggerStartTime(child, actions, cache),
    );
    // Event times are unknown before environment sampling. In particular, an
    // unknown OR branch could fire before every known branch, so a known branch
    // alone cannot establish an exact start or prove the action ends too late.
    if (childTimes.some((time) => time === undefined)) return undefined;
    const resolvedTimes = childTimes as number[];
    return trigger.operator === "and"
      ? Math.max(...resolvedTimes)
      : Math.min(...resolvedTimes);
  }
  if (trigger.type === "absoluteTime") return trigger.time;
  if (trigger.type === "relativeTime") {
    const referenced = resolveActionTiming(trigger.actionId, actions, cache);
    let anchor: number | undefined;
    switch (trigger.reference) {
      case RelativeTimeReference.Start:
        anchor = referenced.startTime;
        break;
      case RelativeTimeReference.End:
        anchor = referenced.endTime;
        break;
      case RelativeTimeReference.Middle:
        anchor = referenced.startTime === undefined || referenced.endTime === undefined
          ? undefined
          : (referenced.startTime + referenced.endTime) / 2;
        break;
    }
    return anchor === undefined ? undefined : anchor + trigger.offset;
  }
  return undefined;
}

function resolveActionTiming(
  actionId: string,
  actions: Map<string, IndexedAction>,
  cache: Map<string, PartiallyResolvedTiming>,
): PartiallyResolvedTiming {
  const cached = cache.get(actionId);
  if (cached) return cached;

  const action = actions.get(actionId)!.action;
  const startTime = triggerStartTime(action.trigger, actions, cache);

  const endTime = startTime === undefined || action.movement.duration === undefined
    ? undefined
    : startTime + action.movement.duration;
  const result = {
    ...(startTime === undefined ? {} : { startTime }),
    ...(endTime === undefined ? {} : { endTime }),
  };
  cache.set(actionId, result);
  return result;
}

/**
 * Validates relationships that cannot be represented by the structural Zod
 * schema alone. The function is also exported for already-typed draft values.
 */
export function validateCameraDirectionDraftSemantics(
  draft: CameraDirectionDraft,
  expectedDurationSeconds?: number,
): void {
  if (
    expectedDurationSeconds !== undefined
    && (!Number.isFinite(expectedDurationSeconds) || expectedDurationSeconds <= 0)
  ) {
    throw new Error("expectedDurationSeconds must be positive and finite");
  }
  if (
    expectedDurationSeconds !== undefined
    && Math.abs(draft.totalDuration - expectedDurationSeconds) > TIME_EPSILON_SECONDS
  ) {
    throw new Error(
      `Draft totalDuration=${draft.totalDuration} does not match `
      + `expectedDurationSeconds=${expectedDurationSeconds}`,
    );
  }

  assertMovementSubjectReferences(draft);
  const actions = indexActions(draft);
  const relativeEdges = new Map<string, RelativeReference[]>();
  for (const [actionId, indexed] of actions) {
    relativeEdges.set(
      actionId,
      validateTriggerSemantics(indexed, draft.totalDuration),
    );
  }
  validateRelativeReferenceGraph(actions, relativeEdges);
  validateUnconditionalStart(actions);
  validateActionDurations(actions, draft.totalDuration);
  validatePointConstraintSemantics(actions);

  const timingCache = new Map<string, PartiallyResolvedTiming>();
  for (const [actionId, { path }] of actions) {
    const timing = resolveActionTiming(actionId, actions, timingCache);
    if (
      timing.startTime !== undefined
      && (
        timing.startTime < -TIME_EPSILON_SECONDS
        || timing.startTime > draft.totalDuration + TIME_EPSILON_SECONDS
      )
    ) {
      throw new Error(
        `${path} resolves to startTime=${timing.startTime}, outside `
        + `0..${draft.totalDuration}`,
      );
    }
    if (
      timing.endTime !== undefined
      && timing.endTime > draft.totalDuration + TIME_EPSILON_SECONDS
    ) {
      throw new Error(
        `${path} resolves to endTime=${timing.endTime}, beyond `
        + `totalDuration=${draft.totalDuration}`,
      );
    }
  }
}

/** Parses untrusted model output and returns only a validated semantic draft. */
export function parseCameraDirectionDraft(
  value: unknown,
  expectedDurationSeconds?: number,
): CameraDirectionDraft {
  const draft = cameraDirectionDraftSchema.parse(value) as CameraDirectionDraft;
  validateCameraDirectionDraftSemantics(draft, expectedDurationSeconds);
  return draft;
}
