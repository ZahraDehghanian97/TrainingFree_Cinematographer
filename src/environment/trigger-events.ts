import type { CameraTargetDescriptor } from "../types/camera";
import type { EventTrigger } from "../types/dsl";
import type { EnvironmentV1, Vec3 } from "../types/environment";
import { ComparisonOperator } from "../types/enums";
import {
  distanceBetweenAabbs,
  distanceBetweenCenters,
  environmentSubjectKeyframeTimes,
  resolveEnvironmentSubject,
  sampleEnvironmentSubject,
} from "./sampler";
import { createEnvironmentSubjectVelocitySampler, subjectVelocitySampleRadius } from "./subject-velocity";

const DEFAULT_VALUE_TOLERANCE = 1e-7;
const MAX_SCAN_INTERVALS = 100_000;

/**
 * Measured subjects (tracked people, reconstructed footage) are never exactly still:
 * body sway and tracking noise keep the instantaneous speed above zero, so a literal
 * "speed = 0" never happens and "speed > 0" is true from the first frame. Velocity
 * triggers that mean "stops" or "starts moving" are therefore read as motion states:
 * the net speed over a short centred window (distance actually covered / time)
 * against a stop speed. 0.3 m/s sits
 * between standing sway (a few cm/s) and slow walking (about 0.5 m/s and up).
 */
export const DEFAULT_STOP_SPEED = 0.3;   // net speed: see createNetSpeed
export const DEFAULT_STOP_WINDOW_SECONDS = 0.5;

/** How a velocity trigger is evaluated; see velocityTriggerMeaning. */
export type EventMeaning = "stopped" | "moving" | "literal";

interface EventPredicate {
  valueAt: (timeSeconds: number) => number;
  matches: (value: number) => boolean;
  threshold: number;
  /** The comparison actually applied (a motion state compares against the stop speed). */
  operator: ComparisonOperator;
  meaning: EventMeaning;
  subjectIds: string[];
}

function stopSettings(environment: EnvironmentV1): { stopSpeed: number; window: number } {
  const stopSpeed = environment.evaluation?.stopSpeed ?? DEFAULT_STOP_SPEED;
  const window = environment.evaluation?.stopWindowSeconds ?? DEFAULT_STOP_WINDOW_SECONDS;
  if (!Number.isFinite(stopSpeed) || stopSpeed <= 0) throw new Error("evaluation.stopSpeed must be a positive finite number");
  if (!Number.isFinite(window) || window < 0) throw new Error("evaluation.stopWindowSeconds must be a finite non-negative number");
  return { stopSpeed, window };
}

/**
 * A velocity trigger with no direction whose threshold lies below the stop speed asks
 * about a motion state, not an exact speed: =, <, <= mean "stopped"; >, >=, != mean
 * "moving". Every other trigger (a direction, a threshold at or above the stop speed,
 * any distance trigger) is evaluated literally.
 */
export function velocityTriggerMeaning(trigger: EventTrigger, environment: EnvironmentV1): EventMeaning {
  if (trigger.type !== "velocity" || trigger.direction !== undefined) return "literal";
  if (!(trigger.speed < stopSettings(environment).stopSpeed)) return "literal";
  switch (trigger.operator) {
    case ComparisonOperator.Equal:
    case ComparisonOperator.LessThan:
    case ComparisonOperator.LessThanOrEqual:
      return "stopped";
    case ComparisonOperator.GreaterThan:
    case ComparisonOperator.GreaterThanOrEqual:
    case ComparisonOperator.NotEqual:
      return "moving";
    default:
      return "literal";
  }
}

/**
 * Net speed over a centred window: how far the subject actually got between the
 * window's ends, divided by its length. Frame-to-frame jitter and body sway go back
 * and forth and cancel out, where an average of instantaneous speeds would keep
 * every wobble as motion (its noise floor grows with the jitter, so a noisy track
 * would never "stop"). Positions are tabulated once on a fine grid and read back by
 * linear interpolation (the event scan evaluates this thousands of times).
 *
 * The window always keeps its full length; at the clip ends it is moved inside the
 * clip instead of being cut short. A shortened window measures little more than
 * frame-to-frame jitter, and a jump there reads as a change of state: a track that
 * looks "moving" over its first few frames and "stopped" once the window is full made
 * "once the character stops" (onset) fire 0.04 s into the shot and hold the camera
 * still for the rest of it. A subject still from the first frame is still stopped at
 * 0; a clip shorter than the window uses its whole length.
 */
function createNetSpeed(
  environment: EnvironmentV1,
  positionAt: (timeSeconds: number) => Vec3,
  window: number,
): (timeSeconds: number) => number {
  const duration = environment.clock.durationSeconds;
  const rate = 2 * Math.max(environment.clock.fpsHint ?? 24, 60);
  const intervals = Math.min(MAX_SCAN_INTERVALS, Math.max(1, Math.ceil(duration * rate)));
  const step = duration / intervals;
  if (duration <= 0 || window === 0) return () => 0;
  const positions = Array.from({ length: intervals + 1 }, (_, index) => positionAt(index * step));
  const half = Math.max(1, Math.round(window / 2 / step));
  const span = Math.min(intervals, 2 * half);
  const net = new Float64Array(intervals + 1);
  for (let index = 0; index <= intervals; index += 1) {
    const low = Math.min(Math.max(0, index - half), intervals - span);
    const high = low + span;
    const [a, b] = [positions[low]!, positions[high]!];
    net[index] = Math.hypot(b[0] - a[0], b[1] - a[1], b[2] - a[2]) / ((high - low) * step);
  }
  return (timeSeconds) => {
    const position = Math.min(intervals, Math.max(0, timeSeconds / step));
    const left = Math.floor(position);
    const right = Math.min(intervals, left + 1);
    const fraction = position - left;
    return net[left]! * (1 - fraction) + net[right]! * fraction;
  };
}

function resolvedTargetId(target: CameraTargetDescriptor): string {
  if (typeof target.id === "string") return target.id;
  throw new Error("Environment event triggers require resolved subject IDs");
}

function assertFinite(value: number, name: string, nonNegative = false): void {
  if (!Number.isFinite(value) || (nonNegative && value < 0)) {
    throw new Error(`${name} must be a finite ${nonNegative ? "non-negative " : ""}number`);
  }
}

/**
 * Values within epsilon of the threshold compare equal. Inclusive comparisons
 * include that band; strict comparisons and notEqual exclude it. Epsilon is in
 * meters for distance and meters/second for velocity, and defaults to 1e-7.
 */
function comparisonPredicate(
  operator: ComparisonOperator,
  threshold: number,
  epsilon: number,
): (value: number) => boolean {
  switch (operator) {
    case ComparisonOperator.LessThan: return (value) => value < threshold - epsilon;
    case ComparisonOperator.LessThanOrEqual: return (value) => value <= threshold + epsilon;
    case ComparisonOperator.Equal: return (value) => Math.abs(value - threshold) <= epsilon;
    case ComparisonOperator.GreaterThanOrEqual: return (value) => value >= threshold - epsilon;
    case ComparisonOperator.GreaterThan: return (value) => value > threshold + epsilon;
    case ComparisonOperator.NotEqual: return (value) => Math.abs(value - threshold) > epsilon;
    default: throw new Error(`Unsupported environment event comparator ${String(operator)}`);
  }
}

function createEventPredicate(
  trigger: EventTrigger,
  environment: EnvironmentV1,
  interpretMotionStates = false,
): EventPredicate {
  const epsilon = environment.evaluation?.epsilon ?? DEFAULT_VALUE_TOLERANCE;
  assertFinite(epsilon, "Environment evaluation epsilon", true);
  assertFinite(environment.clock.durationSeconds, "Environment duration", true);

  let valueAt: EventPredicate["valueAt"];
  let threshold: number;
  let subjectIds: string[];
  let velocitySubjectId: string | undefined;
  if (trigger.type === "distance") {
    threshold = trigger.distance;
    assertFinite(threshold, "Distance threshold", true);
    const firstId = resolvedTargetId(trigger.object1);
    const secondId = resolvedTargetId(trigger.object2);
    subjectIds = [firstId, secondId];
    valueAt = (timeSeconds) => {
      const first = sampleEnvironmentSubject(environment, firstId, timeSeconds);
      const second = sampleEnvironmentSubject(environment, secondId, timeSeconds);
      if (environment.evaluation?.distanceMetric === "boundsSurface") {
        if (!first.box || !second.box) {
          throw new Error("boundsSurface distance requires bounds for both environment subjects");
        }
        return distanceBetweenAabbs(first.box, second.box);
      }
      return distanceBetweenCenters(first.center, second.center);
    };
  } else {
    threshold = trigger.speed;
    assertFinite(threshold, "Velocity threshold", trigger.direction === undefined);
    const subjectId = resolvedTargetId(trigger.subject);
    subjectIds = [subjectId];
    velocitySubjectId = subjectId;
    const sampleVelocity = createEnvironmentSubjectVelocitySampler(environment, subjectId);
    let direction: Vec3 | undefined;
    if (trigger.direction !== undefined) {
      const { x, y, z } = trigger.direction;
      const length = Math.hypot(x, y, z);
      if (!Number.isFinite(length) || length === 0) {
        throw new Error("Velocity direction must be a finite non-zero world-space vector");
      }
      direction = [x / length, y / length, z / length];
    }
    valueAt = (timeSeconds) => {
      const sampled = sampleVelocity(timeSeconds);
      // A position step has no finite instantaneous speed. NaN makes every
      // comparator, including notEqual, false; a teleport is not a speed event.
      if (sampled.kind === "positionJump") return NaN;
      const velocity = sampled.velocity;
      // A direction selects the signed projection onto a normalized world axis,
      // so movement opposite that axis has a negative velocity.
      return direction
        ? velocity[0] * direction[0] + velocity[1] * direction[1] + velocity[2] * direction[2]
        : Math.hypot(...velocity);
    };
  }
  subjectIds.forEach((id) => resolveEnvironmentSubject(environment, id));
  const literal = comparisonPredicate(trigger.operator, threshold, epsilon);
  const meaning = interpretMotionStates ? velocityTriggerMeaning(trigger, environment) : "literal";
  if (meaning === "literal") {
    return { valueAt, threshold, subjectIds, operator: trigger.operator, meaning, matches: literal };
  }
  const { stopSpeed, window } = stopSettings(environment);
  const smoothed = createNetSpeed(
    environment, (time) => sampleEnvironmentSubject(environment, velocitySubjectId!, time).center, window);
  if (meaning === "stopped") {
    // A speed that literally meets the rule (an authored key held still) is stopped at
    // that exact moment; otherwise the averaged speed decides. Reported as 0 so it matches.
    return {
      valueAt: (time) => (literal(valueAt(time)) ? 0 : smoothed(time)),
      threshold: stopSpeed, subjectIds, meaning,
      operator: ComparisonOperator.LessThanOrEqual,
      matches: comparisonPredicate(ComparisonOperator.LessThanOrEqual, stopSpeed, epsilon),
    };
  }
  // "Moving" never uses the literal rule: "speed > 0" holds on every noisy frame.
  return {
    valueAt: smoothed, threshold: stopSpeed, subjectIds, meaning,
    operator: ComparisonOperator.GreaterThan,
    matches: comparisonPredicate(ComparisonOperator.GreaterThan, stopSpeed, epsilon),
  };
}

function eventSampleTimes(
  trigger: EventTrigger,
  environment: EnvironmentV1,
  subjectIds: string[],
): number[] {
  const duration = environment.clock.durationSeconds;
  const rate = Math.max(environment.clock.fpsHint ?? 24, 60);
  assertFinite(rate, "Environment event sample rate", true);
  const sampleCount = Math.ceil(duration * rate);
  if (sampleCount > MAX_SCAN_INTERVALS) {
    throw new Error("Environment event scan would create more than 100000 samples");
  }
  const times = [0, duration];
  for (let index = 1; index < sampleCount; index += 1) times.push(index / rate);
  for (const subjectId of subjectIds) {
    for (const time of environmentSubjectKeyframeTimes(environment, subjectId)) {
      times.push(time);
      if (trigger.type === "velocity") {
        // Probe both sides of derivative corners and of the finite-difference
        // window retained for unsupported animated-anchor/locomotion geometry.
        const radius = subjectVelocitySampleRadius(environment);
        times.push(time - radius, time + radius);
      }
    }
  }
  return [...new Set(times.filter((time) => time >= 0 && time <= duration))].sort((a, b) => a - b);
}

/** Locate a continuous extremum, including contacts between adjacent frames. */
function findExtremum(
  valueAt: EventPredicate["valueAt"],
  leftTime: number,
  rightTime: number,
  sign: 1 | -1,
): number {
  const ratio = (Math.sqrt(5) - 1) / 2;
  let left = leftTime;
  let right = rightTime;
  let leftProbe = right - ratio * (right - left);
  let rightProbe = left + ratio * (right - left);
  let leftValue = sign * valueAt(leftProbe);
  let rightValue = sign * valueAt(rightProbe);
  for (let iteration = 0; iteration < 80; iteration += 1) {
    if (leftProbe === rightProbe || leftProbe === left || rightProbe === right) break;
    if (leftValue <= rightValue) {
      right = rightProbe;
      rightProbe = leftProbe;
      rightValue = leftValue;
      leftProbe = right - ratio * (right - left);
      leftValue = sign * valueAt(leftProbe);
    } else {
      left = leftProbe;
      leftProbe = rightProbe;
      leftValue = rightValue;
      rightProbe = left + ratio * (right - left);
      rightValue = sign * valueAt(rightProbe);
    }
  }
  return leftValue <= rightValue ? leftProbe : rightProbe;
}

/** Return a matching point, never an unchecked threshold boundary. */
function firstMatchInBracket(predicate: EventPredicate, leftTime: number, rightTime: number): number {
  let left = leftTime;
  let right = rightTime;
  for (let iteration = 0; iteration < 80; iteration += 1) {
    const middle = (left + right) / 2;
    if (middle === left || middle === right) break;
    if (predicate.matches(predicate.valueAt(middle))) right = middle;
    else left = middle;
  }
  return right;
}

function equalityMatchInBracket(
  predicate: EventPredicate,
  leftTime: number,
  rightTime: number,
  leftValue: number,
): number | null {
  let left = leftTime;
  let right = rightTime;
  const startsBelow = leftValue < predicate.threshold;
  for (let iteration = 0; iteration < 80; iteration += 1) {
    const middle = (left + right) / 2;
    if (middle === left || middle === right) break;
    const value = predicate.valueAt(middle);
    if (predicate.matches(value)) return firstMatchInBracket(predicate, leftTime, middle);
    if ((value < predicate.threshold) === startsBelow) left = middle;
    else right = middle;
  }
  // A step can jump across equality without ever matching it.
  return null;
}

/** Evaluate a DSL event at environment scene time (before playback retiming). */
export function eventTriggerMatchesAtSceneTime(
  trigger: EventTrigger,
  environment: EnvironmentV1,
  timeSeconds: number,
): boolean {
  assertFinite(timeSeconds, "Event sample time", true);
  if (timeSeconds > environment.clock.durationSeconds) {
    throw new Error("Event sample time is outside the environment duration");
  }
  const predicate = createEventPredicate(trigger, environment);
  return predicate.matches(predicate.valueAt(timeSeconds));
}

/**
 * Find the first matching scene time. Scan intervals include animation knots;
 * interior minima and maxima are refined so narrow and tangent contacts do not
 * require a matching frame sample. A strict result always satisfies its actual
 * predicate instead of advancing an inclusive result by an arbitrary frame.
 */
/**
 * First scene time at or after `notBefore` at which the event condition holds (null: never).
 * `notBefore` is the start of the shot window: an event of a window that does not start at 0 must be the first one
 * inside the window, not an earlier occurrence (a condition already true at `notBefore` fires there, exactly as one
 * true at 0 fires at 0).
 */
export function resolveEventSceneTime(
  trigger: EventTrigger,
  environment: EnvironmentV1,
  notBefore = 0,
  interpretMotionStates = false,
): number | null {
  const predicate = createEventPredicate(trigger, environment, interpretMotionStates);
  if (!Number.isFinite(notBefore) || notBefore < 0) throw new Error(`notBefore must be a finite time >= 0, got ${notBefore}`);
  if (notBefore > environment.clock.durationSeconds) return null;
  if (!trigger.onset) return firstMatchingTime(trigger, environment, predicate, notBefore);
  // Onset: the first moment the condition holds after it has NOT held. Find where it
  // is first false, then where it is next true.
  const becameFalse = firstMatchingTime(trigger, environment, negated(predicate), notBefore);
  return becameFalse === null ? null : firstMatchingTime(trigger, environment, predicate, becameFalse);
}

function negated(predicate: EventPredicate): EventPredicate {
  const operator = predicate.operator === ComparisonOperator.Equal ? ComparisonOperator.NotEqual
    : predicate.operator === ComparisonOperator.NotEqual ? ComparisonOperator.Equal
      : predicate.operator;   // only = / != use the equality-crossing search below
  return { ...predicate, operator, matches: (value) => !predicate.matches(value) };
}

/** First scene time at or after notBefore at which `predicate` holds (null: never). */
function firstMatchingTime(
  trigger: EventTrigger,
  environment: EnvironmentV1,
  predicate: EventPredicate,
  notBefore: number,
): number | null {
  const all = eventSampleTimes(trigger, environment, predicate.subjectIds);
  const times = notBefore > 0 ? [notBefore, ...all.filter((time) => time > notBefore)] : all;
  let previousTime = times[0]!;
  let previousValue = predicate.valueAt(previousTime);
  if (predicate.matches(previousValue)) return previousTime;

  for (const currentTime of times.slice(1)) {
    const currentValue = predicate.valueAt(currentTime);
    // Both extrema matter: distance can dip below a threshold and return, while
    // speed can rise above one and return within a single scan interval. Split
    // each interval further because one short Catmull-Rom span can contain both
    // a maximum and a minimum, with an earlier crossing before the deepest dip.
    const candidates: number[] = [];
    for (let subdivision = 0; subdivision < 4; subdivision += 1) {
      const left = previousTime + (currentTime - previousTime) * subdivision / 4;
      const right = subdivision === 3
        ? currentTime
        : previousTime + (currentTime - previousTime) * (subdivision + 1) / 4;
      candidates.push(
        findExtremum(predicate.valueAt, left, right, 1),
        findExtremum(predicate.valueAt, left, right, -1),
        right,
      );
    }
    const probes = [...new Set(candidates)].sort((a, b) => a - b);
    let leftTime = previousTime;
    let leftValue = previousValue;
    for (const rightTime of probes) {
      const rightValue = rightTime === currentTime ? currentValue : predicate.valueAt(rightTime);
      if (predicate.matches(rightValue)) return firstMatchInBracket(predicate, leftTime, rightTime);
      if (predicate.operator === ComparisonOperator.Equal
        && (leftValue < predicate.threshold) !== (rightValue < predicate.threshold)) {
        const match = equalityMatchInBracket(predicate, leftTime, rightTime, leftValue);
        if (match !== null) return match;
      }
      leftTime = rightTime;
      leftValue = rightValue;
    }
    previousTime = currentTime;
    previousValue = currentValue;
  }
  return null;
}

export interface EventTriggerDescription {
  meaning: EventMeaning;
  /** The rule as evaluated, in words, e.g. "speed of subject_1 equal 0 m/s, read as stopped (0.5 s net speed <= 0.3 m/s)". */
  rule: string;
  /** The value that came closest to satisfying the rule from notBefore on, and when (scene s). */
  closest: number | null;
  closestAt: number | null;
}

/** For error messages: what an event trigger asked and how close the scene came. */
export function describeEventTrigger(
  trigger: EventTrigger,
  environment: EnvironmentV1,
  notBefore = 0,
  interpretMotionStates = false,
): EventTriggerDescription {
  const predicate = createEventPredicate(trigger, environment, interpretMotionStates);
  const { window } = stopSettings(environment);
  const unit = trigger.type === "distance" ? "m" : "m/s";
  const what = trigger.type === "distance"
    ? `distance ${resolvedTargetId(trigger.object1)}-${resolvedTargetId(trigger.object2)}`
    : `${trigger.direction ? "velocity along a direction" : "speed"} of ${resolvedTargetId(trigger.subject)}`;
  const rule = predicate.meaning === "literal"
    ? `${what} ${trigger.operator} ${trigger.type === "distance" ? trigger.distance : trigger.speed} ${unit}`
    : `${what} ${trigger.operator} ${trigger.type === "velocity" ? trigger.speed : ""} m/s, read as ${predicate.meaning} `
      + `(${window} s net speed ${predicate.meaning === "stopped" ? "<=" : ">"} ${predicate.threshold} m/s)`;
  // Lower values help <, <=, =; higher values help >, >=; = and != compare the gap to the threshold.
  const score = (value: number): number => {
    switch (predicate.operator) {
      case ComparisonOperator.LessThan:
      case ComparisonOperator.LessThanOrEqual: return value;
      case ComparisonOperator.GreaterThan:
      case ComparisonOperator.GreaterThanOrEqual: return -value;
      case ComparisonOperator.Equal: return Math.abs(value - predicate.threshold);
      default: return -Math.abs(value - predicate.threshold);
    }
  };
  let closest: number | null = null;
  let closestAt: number | null = null;
  for (const time of eventSampleTimes(trigger, environment, predicate.subjectIds)) {
    if (time < notBefore) continue;
    const value = predicate.valueAt(time);
    if (!Number.isFinite(value)) continue;
    if (closest === null || score(value) < score(closest)) {
      closest = value;
      closestAt = time;
    }
  }
  return { meaning: predicate.meaning, rule: trigger.onset ? `${rule}, onset (must become true after being false)` : rule, closest, closestAt };
}
