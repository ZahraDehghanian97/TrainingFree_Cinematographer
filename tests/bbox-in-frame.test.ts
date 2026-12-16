/**
 * bboxInFrame measures "out of frame" as an angle (scene/projection.ts angularFrameOverflow): finite, growing from
 * too big in front through beside to behind, and close to the old screen overflow for small misses.
 * Run: npx ts-node --transpile-only tests/bbox-in-frame.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { angularFrameOverflow, projectWorldBox } from "../src/optimizer/scene/projection";
import { lookAtQuaternion } from "../src/optimizer/shared/math";
import type { Quat, Vec3 } from "../src/types/environment";

const FOV = 38.5;
const ASPECT = 16 / 9;
// A 0.5 x 1.75 x 0.3 m person standing at the origin.
const person = { min: [-0.25, 0, -0.15] as Vec3, max: [0.25, 1.75, 0.15] as Vec3 };
const eye = 0.875;

/** Camera on the z axis at `z`, looking along -z (toward the origin when z > 0). */
const cameraAt = (z: number): [Vec3, Quat] => [[0, eye, z], lookAtQuaternion([0, eye, z], [0, eye, z - 10]) as Quat];
const overflow = (z: number) => angularFrameOverflow(person as never, ...cameraAt(z), FOV, ASPECT);

test("a person that fits costs nothing; closer in front costs more, but stays finite", () => {
  assert.equal(overflow(4), 0);
  const steps = [1.0, 0.5, 0.2, 0.16];
  const values = steps.map(overflow);
  for (let i = 1; i < values.length; i += 1) assert.ok(values[i]! > values[i - 1]!, `closer costs more: ${values}`);
  assert.ok(values.every(Number.isFinite));
});

test("flying past is never cheaper than stopping close in front (the Vn3I case)", () => {
  const closeInFront = overflow(0.16);  // camera just in front of the box face (0.15 m)
  const justPast = overflow(-0.5);      // camera passed the person; they are now behind it
  const farPast = overflow(-10);
  assert.ok(justPast > closeInFront, `behind (${justPast}) must cost more than close in front (${closeInFront})`);
  assert.ok(farPast > closeInFront, `far behind (${farPast}) must cost more than close in front (${closeInFront})`);
});

test("turning away from the person costs more and more, all the way to behind", () => {
  const position: Vec3 = [0, eye, 4];
  let previous = -1;
  for (let degrees = 0; degrees <= 180; degrees += 15) {
    const a = degrees * Math.PI / 180;
    const target: Vec3 = [Math.sin(a) * 10, eye, 4 - Math.cos(a) * 10];
    const value = angularFrameOverflow(person as never, position, lookAtQuaternion(position, target) as Quat, FOV, ASPECT);
    assert.ok(value >= previous - 1e-12, `non-decreasing at ${degrees} deg: ${value} < ${previous}`);
    previous = value;
  }
});

test("for a small miss it agrees with the old screen overflow", () => {
  // Camera 4 m away, aimed so the person sits just past the right edge of the frame.
  const position: Vec3 = [0, eye, 4];
  const rotation = lookAtQuaternion(position, [-2.6, eye, 0]) as Quat;
  const bounds = projectWorldBox(person as never, position, rotation, FOV, ASPECT, 0.05);
  const screen = Math.max(0, -bounds.minX, bounds.maxX - 1, -bounds.minY, bounds.maxY - 1);
  const angular = angularFrameOverflow(person as never, position, rotation, FOV, ASPECT);
  assert.ok(screen > 0.01 && screen < 0.3, `set-up gives a small miss: ${screen}`);
  assert.ok(Math.abs(angular - screen) / screen < 0.25, `angular ${angular} vs screen ${screen}`);
});

// --- Through the real objective: a push-in with an explicit keep-in-frame (Vn3I's draft) -----------------------
import { compileLossPlan } from "../src/optimizer/compiler";
import { resolveOptimizerOptions } from "../src/optimizer/config/options";
import { buildOptimizationTimes } from "../src/optimizer/shared/time";
import { ObjectiveEvaluator } from "../src/optimizer/solver/objective";
import type { CameraOptimizerInput, CameraStateSample } from "../src/optimizer/types";
import { flattenTimeline } from "../src/timeline/flattener";
import type { EnvironmentV1 } from "../src/types/environment";

const DURATION = 2;
const standingPerson = {
  schemaVersion: "1.0", kind: "environment", id: "stand", promptExampleId: "stand", prompt: "",
  clock: { durationSeconds: DURATION, timeDomain: "playback", fpsHint: 25 },
  world: { ground: { y: 0 }, overviewCamera: { position: [4, 3, 6], target: [0, 1, 0] } },
  entities: [{ id: "subject_1", label: "character", layout: { role: "subject" },
    visual: { type: "primitive", shape: "box", params: {} },
    bounds: { type: "box", min: [-0.5, -0.5, -0.5], max: [0.5, 0.5, 0.5] },
    transform: { space: "world", position: { keyframes: [{ t: 0, value: [0, 0.875, 0] }] }, rotation: [0, 0, 0, 1],
      scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.5, 1.75, 0.3] }] } } }],
  semanticAnchors: [],
  coordinates: { handedness: "right", upAxis: "+Y", cameraForwardAxis: "-Z", lengthUnit: "meter", rotationOrder: "quaternion-xyzw" },
} as unknown as EnvironmentV1;

function keepInFrameLoss(endZ: number, x = 0): number {
  const constraint = (type: string) => ({ type: "interval", startTime: 0, endTime: DURATION, weight: 1,
    lossFunction: { type, parameters: { subjectId: "subject_1" }, sourceActionId: type } });
  const raw: CameraOptimizerInput = { environment: standingPerson, userKeyframes: [],
    timeline: flattenTimeline({ sections: [{ startTime: 0, initKeyframes: [],
      constraints: [constraint("dollyInMovement"), constraint("keepInFrame")] }], timeWarp: [] } as never) };
  const options = resolveOptimizerOptions(raw);
  const effective = { ...raw, options: { ...raw.options, ...options } };
  const plan = compileLossPlan(effective);
  const times = buildOptimizationTimes(effective.environment, effective.timeline, [], options.optimizationFps, plan.motionTransitions);
  const evaluator = new ObjectiveEvaluator(effective, plan, times, { aspectRatio: options.aspectRatio,
    cameraRadius: options.cameraRadius, collisionMargin: options.collisionMargin, nearPlane: options.nearPlane });
  // The camera starts 4 m in front and travels straight along -z to endZ, always looking along -z (a dolly).
  const states: CameraStateSample[] = times.map((t) => {
    const position: Vec3 = [x, eye, 4 + (endZ - 4) * (t / DURATION)];
    return { time: t, position, rotation: lookAtQuaternion(position, [0, eye, position[2] - 10]) as never, fovYDegrees: FOV };
  });
  const ids = new Set(plan.primitives.filter((p) => p.type === "bboxInFrame").map((p) => p.id));
  assert.ok(ids.size > 0);
  return evaluator.evaluate(states, true).breakdown.filter((e: { id: string }) => ids.has(e.id))
    .reduce((sum: number, e: { weightedLoss: number }) => sum + e.weightedLoss, 0);
}

test("objective: pushing in and stopping close costs less than flying past the person", () => {
  // The camera passes 0.6 m beside the person (as in Vn3I). Old screen-overflow term: stopping 0.3 m in front
  // cost about 51,600 and flying 16 m past about 10,000, so the search chose the flight.
  const stopClose = keepInFrameLoss(0.3, 0.6);
  const flyPast = keepInFrameLoss(-12, 0.6);
  assert.ok(stopClose < flyPast, `stop close ${stopClose} should cost less than flying past ${flyPast}`);
});
