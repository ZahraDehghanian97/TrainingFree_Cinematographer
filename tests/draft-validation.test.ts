/**
 * Director draft validation: an unconditional start is required, and an event's `after` is
 * checked like relativeTime. Run: npx ts-node --transpile-only tests/draft-validation.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { parseCameraDirectionDraft } from "../src/pipeline/validation";

const character = { ref: "character", description: "the character" };
const draft = (actions: unknown[]) => ({ sections: [{ actions }], totalDuration: 4 });
const stopped = (extra: Record<string, unknown> = {}) =>
  ({ type: "velocity", subject: character, operator: "lessThanOrEqual", speed: 0, ...extra });

test("a plan whose every action waits on an event is rejected with a repairable message", () => {
  // As 2017_UjOJ-AMtAzY: "truck left while the character moves", then "hold when they stop".
  const value = draft([
    { id: "truck_left_while_moving", trigger: { type: "velocity", subject: character, operator: "greaterThan", speed: 0 },
      movement: { act: "truckLeft" } },
    { id: "hold_when_stops", trigger: stopped({ after: "truck_left_while_moving", onset: true }), movement: { act: "static" } },
  ]);
  assert.throws(() => parseCameraDirectionDraft(value, 4), /No action starts unconditionally/);
});

test("one absolute start is enough, also inside an OR", () => {
  assert.doesNotThrow(() => parseCameraDirectionDraft(draft([
    { id: "pull_out", trigger: { type: "absoluteTime", time: 0 }, movement: { act: "dollyOut", targets: [character] } },
    { id: "hold_when_stops", trigger: stopped({ after: "pull_out", onset: true }), movement: { act: "static" } },
  ]), 4));
  assert.doesNotThrow(() => parseCameraDirectionDraft(draft([
    { id: "hold", trigger: { operator: "or", triggers: [{ type: "absoluteTime", time: 1 }, stopped()] }, movement: { act: "static" } },
  ]), 4));
});

test("an AND with an event is not unconditional", () => {
  assert.throws(() => parseCameraDirectionDraft(draft([
    { id: "hold", trigger: { operator: "and", triggers: [{ type: "absoluteTime", time: 1 }, stopped()] }, movement: { act: "static" } },
  ]), 4), /No action starts unconditionally/);
});

test("an event's after must name an action, and must not form a cycle", () => {
  assert.throws(() => parseCameraDirectionDraft(draft([
    { id: "open", trigger: { type: "absoluteTime", time: 0 }, movement: { act: "static" } },
    { id: "hold", trigger: stopped({ after: "no_such_action" }), movement: { act: "static" } },
  ]), 4), /after on action "hold" references unknown action "no_such_action"/);
  assert.throws(() => parseCameraDirectionDraft(draft([
    { id: "open", trigger: { type: "absoluteTime", time: 0 }, movement: { act: "static" } },
    { id: "a", trigger: stopped({ after: "b" }), movement: { act: "static" } },
    { id: "b", trigger: stopped({ after: "a" }), movement: { act: "static" } },
  ]), 4), /cycle/);
});
