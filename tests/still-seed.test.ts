/**
 * The starting-path search also tries "stillness" (every move without a stated amount left undone) when no moving
 * candidate is safe, so when every push-in runs into a character walking toward the camera it can find a safe path
 * instead of flying through; when a safe push exists, or the collision is already in the pinned start (which no
 * path can escape), stillness is not offered and nothing changes.
 * Run: npx ts-node --transpile-only tests/still-seed.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { optimizeCameraTrajectory } from "../src/optimizer";
import { lookAtQuaternion } from "../src/optimizer/shared/math";
import { flattenTimeline } from "../src/timeline/flattener";
import type { CameraOptimizerInput } from "../src/optimizer/types";
import type { EnvironmentV1, Quat, Vec3 } from "../src/types/environment";

const DURATION = 2;
const START: Vec3 = [0, 1.5, 5];
const environment = {
  schemaVersion: "1.0", kind: "environment", id: "walk_in", promptExampleId: "walk_in", prompt: "",
  clock: { durationSeconds: DURATION, timeDomain: "playback", fpsHint: 25 },
  world: { ground: { y: 0 }, overviewCamera: { position: [4, 3, 6], target: [0, 1, 0] } },
  entities: [{ id: "subject_1", label: "character", layout: { role: "subject" },
    visual: { type: "primitive", shape: "box", params: {} },
    bounds: { type: "box", min: [-0.5, -0.5, -0.5], max: [0.5, 0.5, 0.5] },
    transform: { space: "world",
      // The character walks 3.5 m straight toward the camera, ending 1.5 m in front of it.
      position: { interpolation: "linear", extrapolation: "hold",
        keyframes: [{ t: 0, value: [0, 0.875, 0] }, { t: DURATION, value: [0, 0.875, 3.5] }] },
      rotation: [0, 0, 0, 1],
      scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.5, 1.75, 0.3] }] } } }],
  semanticAnchors: [],
  coordinates: { handedness: "right", upAxis: "+Y", cameraForwardAxis: "-Z", lengthUnit: "meter", rotationOrder: "quaternion-xyzw" },
} as unknown as EnvironmentV1;

const input = (env: EnvironmentV1 = environment, start: Vec3 = START): CameraOptimizerInput => ({
  environment: env,
  timeline: flattenTimeline({ sections: [{ startTime: 0, initKeyframes: [], constraints: [{
    type: "interval", startTime: 0, endTime: DURATION, weight: 1,
    lossFunction: { type: "dollyInMovement", parameters: { subjectId: "subject_1" }, sourceActionId: "push" },
  }] }], timeWarp: [] } as never),
  userKeyframes: [{ time: 0, mode: "hard", position: start, rotation: lookAtQuaternion(start, [0, 0.875, -10]) as Quat }],
  options: { iterations: 40, outputFps: 25 },
} as CameraOptimizerInput);

test("a push-in into a character walking at the camera ends safe, without flying through", async () => {
  process.env.TFC_SEED_DUMP = "1";
  try {
    const result = await optimizeCameraTrajectory(input());
    const dump = result.diagnostics.seedDump!;
    const still = [...dump.best, ...dump.shortest].find((entry) =>
      isStill(entry.choices.movementAmounts));
    assert.ok(still, "the stillness candidate was evaluated");
    assert.ok((result.diagnostics.maximumSafetyViolationMeters ?? 0) <= 1e-5,
      `the camera never enters the character: ${result.diagnostics.maximumSafetyViolationMeters}`);
    const samples = result.trajectory.samples;
    const path = samples.slice(1).reduce((sum: number, s: { position: number[] }, i: number) =>
      sum + Math.hypot(...s.position.map((v, axis) => v - samples[i]!.position[axis]!)), 0);
    assert.ok(path < 4, `no flight past the character: path ${path.toFixed(2)} m`);
  } finally {
    delete process.env.TFC_SEED_DUMP;
  }
});

test("when a safe push exists, stillness is not offered (the shot plans as before)", async () => {
  // The same character, standing still 5 m away: pushing in is safe.
  const standing = JSON.parse(JSON.stringify(environment)) as EnvironmentV1;
  (standing.entities[0] as unknown as { transform: { position: { keyframes: unknown[] } } })
    .transform.position.keyframes = [{ t: 0, value: [0, 0.875, 0] }];
  process.env.TFC_SEED_DUMP = "1";
  try {
    const result = await optimizeCameraTrajectory(input(standing));
    const dump = result.diagnostics.seedDump!;
    const still = [...dump.best, ...dump.shortest].find((entry) =>
      isStill(entry.choices.movementAmounts));
    assert.equal(still, undefined, "stillness was not evaluated");
    assert.ok((result.diagnostics.maximumSafetyViolationMeters ?? 0) <= 1e-5);
  } finally {
    delete process.env.TFC_SEED_DUMP;
  }
});

function standingInput(start: Vec3, lookAt: Vec3): CameraOptimizerInput {
  const standing = JSON.parse(JSON.stringify(environment)) as EnvironmentV1;
  (standing.entities[0] as unknown as { transform: { position: { keyframes: unknown[] } } })
    .transform.position.keyframes = [{ t: 0, value: [0, 0.875, 0] }];
  const base = input(standing, start);
  base.userKeyframes = [{ time: 0, mode: "hard", position: start, rotation: lookAtQuaternion(start, lookAt) as Quat }];
  return base;
}

/** Stillness sets every movement amount to 0; a seed with no amounts at all is another family, not stillness. */
function isStill(movementAmounts: unknown): boolean {
  const amounts = Object.values((movementAmounts ?? {}) as Record<string, number>);
  return amounts.length > 0 && amounts.every((amount) => amount === 0);
}

function stillEvaluated(result: Awaited<ReturnType<typeof optimizeCameraTrajectory>>): boolean {
  const dump = result.diagnostics.seedDump!;
  return [...dump.best, ...dump.shortest].some((entry) => isStill(entry.choices.movementAmounts));
}

test("a pinned start inside the character, with the push leading out: only the pin collides, no stillness", async () => {
  // The camera starts inside the box but faces away, so pushing in (along its heading) leaves the box: every
  // remaining violation is the pinned frame's, which no path can change.
  process.env.TFC_SEED_DUMP = "1";
  try {
    const result = await optimizeCameraTrajectory(standingInput([0, 1.2, 0.05], [0, 1.2, 10]));
    assert.ok(result.diagnostics.seedDump!.chosen!.safety > 1e-3, "the pinned start is inside the box");
    assert.equal(stillEvaluated(result), false, "stillness is not offered when only the pin collides");
  } finally {
    delete process.env.TFC_SEED_DUMP;
  }
});

test("a pinned start inside the character, with the push leading deeper: stillness is offered", async () => {
  // Facing the character's centre, every push goes deeper into the box: that part of the collision is avoidable.
  process.env.TFC_SEED_DUMP = "1";
  try {
    const result = await optimizeCameraTrajectory(standingInput([0, 1.2, 0.12], [0, 1.2, -10]));
    assert.equal(stillEvaluated(result), true, "stillness is offered when moving makes the collision worse");
  } finally {
    delete process.env.TFC_SEED_DUMP;
  }
});
