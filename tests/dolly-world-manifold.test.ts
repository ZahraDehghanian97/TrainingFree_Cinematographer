/**
 * A world-measured dolly (compiler/dolly-frame.ts) stays in the world in the solver's motion manifold too
 * (solver/motion-manifold.ts). Before, the manifold projected its rig relative to its subject, so the camera rode
 * along with a walking character on every decode: a pull-out beside a character walking right also trucked right
 * (E.T. 2quc, te36), and the objective's world-frame drift term could never pull it back.
 * Run: npx tsx --test tests/dolly-world-manifold.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { optimizeCameraTrajectory } from "../src/optimizer";
import { lookAtQuaternion } from "../src/optimizer/shared/math";
import { flattenTimeline } from "../src/timeline/flattener";
import type { CameraOptimizerInput } from "../src/optimizer/types";
import type { EnvironmentV1, Quat, Vec3 } from "../src/types/environment";

const DURATION = 1;
// A person (0.4 x 1.75 x 0.3 m) walking 1 m to the right (+x) during the shot.
const environment = {
  schemaVersion: "1.0", kind: "environment", id: "walker", promptExampleId: "walker", prompt: "",
  clock: { durationSeconds: DURATION, timeDomain: "playback", fpsHint: 25 },
  world: { ground: { y: 0 }, overviewCamera: { position: [4, 3, 6], target: [0, 1, 0] } },
  entities: [{ id: "subject_1", label: "character", layout: { role: "subject" },
    visual: { type: "primitive", shape: "box", params: {} },
    bounds: { type: "box", min: [-0.5, -0.5, -0.5], max: [0.5, 0.5, 0.5] },
    transform: { space: "world",
      position: { interpolation: "linear", extrapolation: "hold",
        keyframes: [{ t: 0, value: [0, 0.875, 0] }, { t: DURATION, value: [1, 0.875, 0] }] },
      rotation: [0, 0, 0, 1],
      scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.4, 1.75, 0.3] }] } } }],
  semanticAnchors: [],
  coordinates: { handedness: "right", upAxis: "+Y", cameraForwardAxis: "-Z", lengthUnit: "meter", rotationOrder: "quaternion-xyzw" },
} as unknown as EnvironmentV1;

const START: Vec3 = [0, 1.6, 1.2];
const input = (types: string[]): CameraOptimizerInput => ({
  environment,
  timeline: flattenTimeline({ sections: [{ startTime: 0, initKeyframes: [], constraints: types.map((type, index) => ({
    type: "interval", startTime: 0, endTime: DURATION, weight: 1,
    lossFunction: { type, parameters: { subjectId: "subject_1" }, sourceActionId: `a${index}` },
  })) }], timeWarp: [] } as never),
  userKeyframes: [{ time: 0, mode: "hard", position: START, rotation: lookAtQuaternion(START, [0, 1.6, 0]) as Quat, fovYDegrees: 35 }],
  options: { iterations: 40, outputFps: 25, initialFovYDegrees: 35 },
} as CameraOptimizerInput);

const end = (result: ReturnType<typeof optimizeCameraTrajectory>): Vec3 =>
  result.trajectory.samples.at(-1)!.position as Vec3;

test("a pull-out beside a character walking right does not truck right with them", () => {
  const position = end(optimizeCameraTrajectory(input(["dollyOutMovement"])));
  assert.ok(Math.abs(position[0] - START[0]) < 0.1, `no ride-along: sideways ${(position[0] - START[0]).toFixed(2)} m`);
  assert.ok(position[2] > START[2] + 0.2, `it pulls out: back ${(position[2] - START[2]).toFixed(2)} m`);
});

test("with a follow of the same character, the dolly still rides along (subject frame)", () => {
  const position = end(optimizeCameraTrajectory(input(["followMovement", "dollyInMovement"])));
  assert.ok(position[0] - START[0] > 0.7, `rides with the walker: sideways ${(position[0] - START[0]).toFixed(2)} m`);
});
