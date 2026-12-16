/**
 * Dolly and crane horizontal travel run along the ground (groundForward), not up or down the
 * tilted lens axis. Run: npx ts-node --transpile-only tests/ground-forward.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { cameraForward, groundForward, lookAtQuaternion } from "../src/optimizer/shared/math";

const close = (a: readonly number[], b: readonly number[], tolerance = 1e-6) =>
  a.every((value, index) => Math.abs(value - b[index]!) < tolerance);

test("a level camera: the ground heading is its forward direction", () => {
  const rotation = lookAtQuaternion([0, 1.5, 5], [0, 1.5, 0]);
  assert.ok(close(groundForward(rotation), cameraForward(rotation)));
});

test("a camera high up looking down at the subject still heads level along the ground", () => {
  const rotation = lookAtQuaternion([0, 5, 5], [0, 0, 0]);   // 45 degrees down
  assert.ok(cameraForward(rotation)[1] < -0.6, "the lens points down");
  assert.ok(close(groundForward(rotation), [0, 0, -1]), `ground heading ${groundForward(rotation)}`);
});

test("looking straight down, the image's up direction gives the heading", () => {
  const rotation = lookAtQuaternion([0, 5, 0], [0, 0, 0], [0, 0, -1]);
  const heading = groundForward(rotation);
  assert.ok(Math.abs(heading[1]) < 1e-9 && Math.abs(Math.hypot(...heading) - 1) < 1e-9);
  assert.ok(close(heading, [0, 0, -1], 1e-3), `heading ${heading}`);
});
