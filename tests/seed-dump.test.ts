/**
 * TFC_SEED_DUMP: the starting-path search reports its best, shortest and chosen seeds in the diagnostics, and
 * changes nothing else. Run: npx ts-node --transpile-only tests/seed-dump.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { optimizeCameraTrajectory } from "../src/optimizer";
import { flattenTimeline } from "../src/timeline/flattener";
import type { EnvironmentV1 } from "../src/types/environment";

const DURATION = 2;
const environment = {
  schemaVersion: "1.0", kind: "environment", id: "walk", promptExampleId: "walk", prompt: "",
  clock: { durationSeconds: DURATION, timeDomain: "playback", fpsHint: 25 },
  world: { ground: { y: 0 }, overviewCamera: { position: [4, 3, 6], target: [0, 1, 0] } },
  entities: [
    { id: "static_floor", layout: { role: "floor" }, visual: { type: "primitive", shape: "plane", params: {} },
      transform: { position: { keyframes: [{ t: 0, value: [0, 0, 0] }] } } },
    { id: "subject_1", label: "character", layout: { role: "subject" }, visual: { type: "primitive", shape: "box", params: {} },
      bounds: { type: "box", min: [-0.5, -0.5, -0.5], max: [0.5, 0.5, 0.5] },
      transform: { space: "world",
        position: { interpolation: "linear", extrapolation: "hold", keyframes: [{ t: 0, value: [0, 0.875, 0] }, { t: DURATION, value: [0, 0.875, 2] }] },
        rotation: [0, 0, 0, 1],
        scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.5, 1.75, 0.3] }] } } },
  ],
  semanticAnchors: [],
  coordinates: { handedness: "right", upAxis: "+Y", cameraForwardAxis: "-Z", lengthUnit: "meter", rotationOrder: "quaternion-xyzw" },
} as unknown as EnvironmentV1;
const timeline = flattenTimeline({ sections: [{ startTime: 0, initKeyframes: [], constraints: [{
  type: "interval", startTime: 0, endTime: DURATION, weight: 1,
  lossFunction: { type: "dollyInMovement", parameters: { subjectId: "subject_1" }, sourceActionId: "push" },
}] }], timeWarp: [] } as never);

async function run(dump: boolean) {
  if (dump) process.env.TFC_SEED_DUMP = "1"; else delete process.env.TFC_SEED_DUMP;
  try {
    return await optimizeCameraTrajectory({ environment, timeline, options: { iterations: 20, outputFps: 25 } });
  } finally {
    delete process.env.TFC_SEED_DUMP;
  }
}

test("the dump lists the baseline, the chosen seed, the best and the shortest candidates", async () => {
  const result = await run(true);
  const dump = result.diagnostics.seedDump;
  assert.ok(dump, "seedDump present");
  assert.ok(dump.best.length > 0 && dump.best.length <= 10);
  assert.ok(dump.shortest.length > 0 && dump.shortest.length <= 10);
  assert.ok(dump.chosen, "the chosen seed is recorded");
  assert.ok(dump.chosen!.topTerms && dump.chosen!.topTerms.length > 0, "the chosen seed lists its largest terms");
  assert.equal(dump.chosen!.fovYDegrees.length, 3);
  for (let i = 1; i < dump.shortest.length; i += 1) assert.ok(dump.shortest[i]!.pathMeters >= dump.shortest[i - 1]!.pathMeters);
  // Ties are possible (equal scores to the last digit); the chosen seed must score as well as the best listed.
  assert.ok(Math.abs(dump.best[0]!.loss - dump.chosen!.loss) <= 1e-9 * Math.max(1, Math.abs(dump.chosen!.loss)));
  assert.equal(dump.best[0]!.safety <= 1e-6, dump.chosen!.safety <= 1e-6);
});

test("without the variable there is no dump and the plan is identical", async () => {
  const plain = await run(false);
  const dumped = await run(true);
  assert.equal(plain.diagnostics.seedDump, undefined);
  assert.equal(plain.diagnostics.finalLoss, dumped.diagnostics.finalLoss);
  assert.deepEqual(plain.trajectory.samples.map((s: { position: number[] }) => s.position),
    dumped.trajectory.samples.map((s: { position: number[] }) => s.position));
});
