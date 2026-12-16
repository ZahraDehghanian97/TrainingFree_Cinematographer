// Event triggers inside a shot window that does not start at 0 (a Vista4D window, a TTM --start):
//  1. resolveEventSceneTime(…, notBefore) finds the first occurrence at or after the window start;
//  2. resolveActionTimings(…, { eventsNotBefore }) starts event-triggered actions there;
//  3. windowEvents gives the director the authored scene events in shot time.
// With a window from 0 everything is as before.
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { test } from "node:test";

import { resolveEventSceneTime } from "../src/environment/trigger-events";
import { windowEvents } from "../src/pipeline/orchestrator";
import { resolveActionTimings } from "../src/timeline/timing";
import { ComparisonOperator } from "../src/types/enums";
import type { EnvironmentV1 } from "../src/types/environment";

/** The pianist scene with its subject made to stand, dash 2 m around t = 1 s, stand, dash again around t = 3 s, stand. */
function twoDashes(): EnvironmentV1 {
  const file = path.join(__dirname, "..", "video", "the-pianist", "environment", "the-pianist.json");
  const environment = JSON.parse(fs.readFileSync(file, "utf8"));
  const subject = environment.entities.find((entity: { id: string }) => entity.id === "subject_1");
  subject.transform.position.keyframes = [[0, 0], [0.9, 0], [1.1, 2], [2.9, 2], [3.1, 4], [9, 4]]
    .map(([t, z]) => ({ t, value: [0, 1.1, z] }));
  return environment as EnvironmentV1;
}

const dashing = {
  type: "velocity", subject: { id: "subject_1", description: "him" },
  operator: ComparisonOperator.GreaterThan, speed: 5,
} as never;

const near = (value: number | null, low: number, high: number, what: string) =>
  assert.ok(value !== null && value >= low && value <= high, `${what}: ${value} not in [${low}, ${high}]`);

test("an event is searched from the window start", () => {
  const environment = twoDashes();
  near(resolveEventSceneTime(dashing, environment), 0.85, 1.15, "from 0: the first dash");
  near(resolveEventSceneTime(dashing, environment, 2), 2.85, 3.15, "window from 2 s: the dash inside it");
  near(resolveEventSceneTime(dashing, environment, 1.0), 1.0, 1.0, "already true at the window start: fires there");
  assert.equal(resolveEventSceneTime(dashing, environment, 3.5), null, "no dash after 3.5 s");
  assert.equal(resolveEventSceneTime(dashing, environment, 20), null, "window after the clip");
  assert.throws(() => resolveEventSceneTime(dashing, environment, -1));
});

test("an event-triggered action starts at the event inside the window", () => {
  const environment = twoDashes();
  const sections = [{
    actions: [{
      id: "push_in", trigger: dashing,
      movement: { act: "dollyIn", targets: [{ id: "subject_1", description: "him" }], duration: 0.5 },
    }],
  }] as never;
  const [whole] = resolveActionTimings(sections, 9, environment);
  near(whole!.startTime!, 0.85, 1.25, "no window");
  const [windowed] = resolveActionTimings(sections, 9, environment, { eventsNotBefore: 2 });
  near(windowed!.startTime!, 2.85, 3.25, "window from 2 s");
});

test("the director sees the authored scene events in shot time", () => {
  const environment = {
    ...twoDashes(),
    events: [
      { label: "before", time: 0.5, subjects: ["subject_1"] },
      { label: "door opens", time: 2.3, endTime: 4.5, subjects: ["subject_1"] },
      { label: "starts before, ends inside", time: 1.5, endTime: 2.5, subjects: ["subject_1"] },
      { label: "after", time: 6, subjects: ["subject_1"] },
    ],
  } as unknown as EnvironmentV1;
  const shot = windowEvents(environment, 2, 2)!;
  assert.deepEqual(shot.map((event) => [event.label, event.time, event.endTime]), [
    ["door opens", 2.3 - 2, 2],                       // end clamped to the window's length
    ["starts before, ends inside", 0, 0.5],           // start clamped to the window start
  ]);
  assert.deepEqual(shot[0]!.participants, ["Main man in brown coat"]);
  const whole = windowEvents(environment, 0, 9.046191821)!;
  assert.deepEqual(whole.map((event) => [event.label, event.time, event.endTime]), [
    ["before", 0.5, undefined], ["door opens", 2.3, 4.5], ["starts before, ends inside", 1.5, 2.5], ["after", 6, undefined],
  ]);
  assert.equal(windowEvents(twoDashes(), 2, 2), undefined);       // a scene without authored events
});
