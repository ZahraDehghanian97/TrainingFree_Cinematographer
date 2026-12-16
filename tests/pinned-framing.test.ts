/**
 * With a pinned start, fallback framing (subjectVisibility, subjectScaleFloor) accepts the pinned frame:
 *  - the objective charges only for framing worse than the pinned pose (solver/objective.ts pinnedFramingAllowance);
 *  - seeds keep the pinned aim relative to the subject instead of snapping to its center
 *    (initialization/motion-step.ts). The snap put a jump of tens of degrees into every seed after a pin aimed off
 *    the subject, and its angular cost decided how far the moves went (E.T. LVbk: a 4 m truck in under a second).
 * Free starts get neither.
 * Run: npx ts-node --transpile-only tests/pinned-framing.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { optimizeCameraTrajectory } from "../src/optimizer";
import { compileLossPlan } from "../src/optimizer/compiler";
import { ObjectiveEvaluator } from "../src/optimizer/solver/objective";
import { lookAtQuaternion } from "../src/optimizer/shared/math";
import { flattenTimeline } from "../src/timeline/flattener";
import type { CameraOptimizerInput, CameraStateSample } from "../src/optimizer/types";
import type { EnvironmentV1, Quat, Vec3 } from "../src/types/environment";

const DURATION = 1;
const FOV = 40;
// A 0.5 x 1.75 x 0.3 m person standing still at the origin.
const environment = {
  schemaVersion: "1.0", kind: "environment", id: "close_up", promptExampleId: "close_up", prompt: "",
  clock: { durationSeconds: DURATION, timeDomain: "playback", fpsHint: 25 },
  world: { ground: { y: 0 }, overviewCamera: { position: [4, 3, 6], target: [0, 1, 0] } },
  entities: [{ id: "subject_1", label: "character", layout: { role: "subject" },
    visual: { type: "primitive", shape: "box", params: {} },
    bounds: { type: "box", min: [-0.5, -0.5, -0.5], max: [0.5, 0.5, 0.5] },
    transform: { space: "world",
      position: { interpolation: "linear", extrapolation: "hold", keyframes: [{ t: 0, value: [0, 0.875, 0] }] },
      rotation: [0, 0, 0, 1],
      scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.5, 1.75, 0.3] }] } } }],
  semanticAnchors: [],
  coordinates: { handedness: "right", upAxis: "+Y", cameraForwardAxis: "-Z", lengthUnit: "meter", rotationOrder: "quaternion-xyzw" },
} as unknown as EnvironmentV1;

const head: Vec3 = [0, 1.6, 0];
const CLOSE: Vec3 = [0, 1.6, 1.1];   // 1.1 m from the person, aimed at the head: the body is cropped
const WIDE: Vec3 = [0, 1.2, 6];      // 6 m away: the whole person is in frame

// "The camera trucks right and pushes in on the character" (LVbk), 1 s.
const timeline = flattenTimeline({ sections: [{ startTime: 0, initKeyframes: [], constraints: [
  { type: "interval", startTime: 0, endTime: DURATION, weight: 1,
    lossFunction: { type: "truckRightMovement", parameters: {}, sourceActionId: "truck" } },
  { type: "interval", startTime: 0, endTime: DURATION, weight: 1,
    lossFunction: { type: "dollyInMovement", parameters: { subjectId: "subject_1" }, sourceActionId: "push" } },
] }], timeWarp: [] } as never);

const input = (start?: Vec3, aim: Vec3 = head): CameraOptimizerInput => ({
  environment, timeline,
  userKeyframes: start
    ? [{ time: 0, mode: "hard", position: start, rotation: lookAtQuaternion(start, aim) as Quat, fovYDegrees: FOV }]
    : [],
  options: { iterations: 40, outputFps: 25, initialFovYDegrees: FOV },
} as CameraOptimizerInput);

/** The same scene with the subject box fitted to the head (as scenes-fit does for close-up E.T. starts). */
const headOnly = (base: CameraOptimizerInput): CameraOptimizerInput => {
  const env = JSON.parse(JSON.stringify(base.environment));
  env.entities[0].transform.position.keyframes = [{ t: 0, value: [0, 1.6, 0] }];
  env.entities[0].transform.scale.keyframes = [{ t: 0, value: [0.3, 0.3, 0.3] }];
  return { ...base, environment: env };
};

const pathLength = (result: ReturnType<typeof optimizeCameraTrajectory>): number => {
  const samples = result.trajectory.samples as Array<{ position: number[] }>;
  return samples.slice(1).reduce((sum, s, i) => sum + Math.hypot(...s.position.map((v, axis) => v - samples[i]!.position[axis]!)), 0);
};

test("a pin aimed off the character: the moves keep their size, no extra travel or turning", () => {
  // The head (a 0.3 m box at 1.6 m) sits ~45 deg left of where the pinned camera looks: off screen.
  const offAim = headOnly(input(CLOSE, [1.2, 1.6, 0]));
  const result = optimizeCameraTrajectory(offAim);
  const allowances = result.diagnostics.pinnedFramingAllowances ?? [];
  assert.ok(allowances.some((entry) => entry.type === "subjectVisibility" && entry.center > 0), "the pinned miss is allowed");
  const path = pathLength(result);
  // Before: the seeds snapped to the head and a large push or truck seed won on angular cost (1-8 m paths).
  assert.ok(path < 0.7, `the truck and push stay near their minimums: path ${path.toFixed(2)} m`);
  const turning = result.diagnostics.lossBreakdown.filter((entry) => entry.type === "angularAccelerationSmoothness")
    .reduce((sum, entry) => sum + entry.weightedLoss, 0);
  // Before: a ~45 deg swing to the head right after the pin (angular cost ~13) and an 8 m flight on the
  // server code; with A the camera keeps the pinned aim and only small corrections remain.
  assert.ok(turning < 1, `no swing toward the head: angular cost ${turning.toFixed(3)}`);
});

test("a pin that already frames the person, and a free start, get no allowance", () => {
  assert.equal(optimizeCameraTrajectory(input(WIDE)).diagnostics.pinnedFramingAllowances, undefined);
  assert.equal(optimizeCameraTrajectory(input()).diagnostics.pinnedFramingAllowances, undefined);
});

test("framing worse than the pinned frame is still charged; framing like it costs nothing", () => {
  const pinned = input(CLOSE);
  const plan = compileLossPlan(pinned);
  const times = Array.from({ length: 26 }, (_, i) => i / 25);
  const evaluator = new ObjectiveEvaluator(pinned, plan, times, { aspectRatio: 16 / 9, cameraRadius: 0.15, collisionMargin: 0.05, nearPlane: 0.05 });
  const framing = (position: Vec3, aim: Vec3) => {
    const states = times.map((time) => ({ time, position, rotation: lookAtQuaternion(position, aim) as Quat, fovYDegrees: FOV })) as CameraStateSample[];
    return evaluator.evaluate(states).breakdown
      .filter((entry) => entry.type === "subjectVisibility" || entry.type === "subjectScaleFloor")
      .reduce((sum, entry) => sum + entry.weightedLoss, 0);
  };
  const asPinned = framing(CLOSE, head);
  const closer = framing([0, 1.6, 0.6], head);         // crops the body more than the pinned frame
  const lookingAway = framing(CLOSE, [3, 1.6, 1.1]);   // turns the person out of frame
  assert.ok(asPinned < 1e-9, `the pinned framing itself costs nothing: ${asPinned}`);
  assert.ok(closer > 1e-6, `cropping more than the pin is charged: ${closer}`);
  assert.ok(lookingAway > 1e-6, `turning the person out of frame is charged: ${lookingAway}`);
});
