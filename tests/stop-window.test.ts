/**
 * "Stops" / "starts moving" read the net speed over a 0.5 s window (trigger-events.ts). At the clip ends the
 * window keeps its full length and moves inside the clip; cut short, it measured mostly jitter, and a jitter at
 * the first frames made "once the character stops" (onset) fire a few hundredths of a second into the shot.
 * Run: npx ts-node --transpile-only tests/stop-window.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { resolveEventSceneTime } from "../src/environment/trigger-events";
import { ComparisonOperator } from "../src/types/enums";
import type { EnvironmentV1, Vec3 } from "../src/types/environment";

const scene = (duration: number, keys: Array<{ t: number; value: Vec3 }>): EnvironmentV1 => ({
  schemaVersion: "1.0", kind: "environment", id: "stop", promptExampleId: "stop", prompt: "",
  clock: { durationSeconds: duration, timeDomain: "playback", fpsHint: 25 },
  world: { ground: { y: 0 }, overviewCamera: { position: [4, 3, 6], target: [0, 1, 0] } },
  entities: [{ id: "subject_1", label: "character", layout: { role: "subject" },
    visual: { type: "primitive", shape: "box", params: {} },
    bounds: { type: "box", min: [-0.5, -0.5, -0.5], max: [0.5, 0.5, 0.5] },
    transform: { space: "world",
      position: { interpolation: "linear", extrapolation: "hold", keyframes: keys },
      rotation: [0, 0, 0, 1],
      scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.5, 1.75, 0.3] }] } } }],
  semanticAnchors: [],
  coordinates: { handedness: "right", upAxis: "+Y", cameraForwardAxis: "-Z", lengthUnit: "meter", rotationOrder: "quaternion-xyzw" },
} as unknown as EnvironmentV1);

const stops = (onset: boolean) => ({
  type: "velocity", subject: { id: "subject_1" }, operator: ComparisonOperator.LessThanOrEqual, speed: 0,
  ...(onset ? { onset: true } : {}),
}) as never;
const moves = { type: "velocity", subject: { id: "subject_1" }, operator: ComparisonOperator.GreaterThan, speed: 0 } as never;

test("a jitter in the first frames is not a stop: a slow walker never 'comes to a stop'", () => {
  // 10 cm jump in the first frame, then a steady 0.2 m/s walk (below the 0.3 m/s stop speed) for 2 s.
  const env = scene(2, [
    { t: 0, value: [0, 0.9, 0] }, { t: 0.04, value: [0.1, 0.9, 0] }, { t: 2, value: [0.1, 0.9, 0.392] },
  ]);
  // Never moving by the net-speed rule, so a change to "stopped" never happens.
  assert.equal(resolveEventSceneTime(stops(true), env, 0, true), null);
  // The state "stopped" holds from the start.
  assert.equal(resolveEventSceneTime(stops(false), env, 0, true), 0);
});

test("a real stop still fires where it happens", () => {
  // Walks 1 m/s for 1 s, then stands still for 1.5 s.
  const env = scene(2.5, [{ t: 0, value: [0, 0.9, 0] }, { t: 1, value: [0, 0.9, 1] }, { t: 2.5, value: [0, 0.9, 1] }]);
  const time = resolveEventSceneTime(stops(true), env, 0, true)!;
  assert.ok(time > 0.95 && time < 1.25, `stops near 1 s, got ${time}`);
  assert.equal(resolveEventSceneTime(moves, env, 0, true), 0, "moving from the first frame");
});

test("a subject still from the first frame is stopped at 0; a clip shorter than the window still works", () => {
  const still = scene(2, [{ t: 0, value: [0, 0.9, 0] }]);
  assert.equal(resolveEventSceneTime(stops(false), still, 0, true), 0);
  assert.equal(resolveEventSceneTime(moves, still, 0, true), null);
  const short = scene(0.3, [{ t: 0, value: [0, 0.9, 0] }, { t: 0.3, value: [0, 0.9, 0.3] }]);   // 1 m/s, 0.3 s clip
  assert.equal(resolveEventSceneTime(moves, short, 0, true), 0);
  assert.equal(resolveEventSceneTime(stops(true), short, 0, true), null);
});
