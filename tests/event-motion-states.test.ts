/**
 * Velocity triggers that mean "stops" / "starts moving", scoped events (`after`), and the
 * explained timing failure. Run: npx tsx --test tests/event-motion-states.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  DEFAULT_STOP_SPEED,
  resolveEventSceneTime,
  velocityTriggerMeaning,
} from "../src/environment/trigger-events";
import { resolveActionTimings } from "../src/timeline/timing";
import { ComparisonOperator } from "../src/types/enums";
import type { EnvironmentV1 } from "../src/types/environment";
import type { EventTrigger, Section } from "../src/types/dsl";

const FPS = 25;
const SUBJECT = { id: "subject_1", description: "the character" };

/** Seeded jitter, so the "noisy" tracks are the same on every run. */
function jitter(seed: number): () => number {
  let state = seed;
  return () => {
    state = (state * 1664525 + 1013904223) % 4294967296;
    return state / 4294967296 - 0.5;
  };
}

/**
 * A subject with one linear position key per frame. `speedAt(t)` is the walking speed
 * along x; `noise` is the frame-to-frame wobble in metres (a tracked person standing).
 */
let VISUAL: unknown = { type: "primitive", shape: "box" };

function environment(duration: number, speedAt: (t: number) => number, noise = 0): EnvironmentV1 {
  const random = jitter(7);
  const keys: Array<{ t: number; value: number[] }> = [];
  let x = 0;
  for (let frame = 0; frame <= Math.round(duration * FPS); frame += 1) {
    const t = frame / FPS;
    if (frame > 0) x += speedAt(t - 0.5 / FPS) / FPS;
    keys.push({ t, value: [x + noise * random(), 0.875 + noise * random(), noise * random()] });
  }
  return {
    schemaVersion: "1.0", kind: "environment", id: "test", promptExampleId: "test", prompt: "",
    clock: { durationSeconds: duration, timeDomain: "playback", fpsHint: FPS },
    semanticAnchors: [],
    entities: [{
      id: SUBJECT.id, label: "character", layout: { role: "subject" }, visual: VISUAL,
      transform: {
        space: "world",
        position: { interpolation: "linear", extrapolation: "hold", keyframes: keys },
        rotation: [0, 0, 0, 1],
        scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.5, 1.75, 0.3] }] },
      },
    }],
  } as unknown as EnvironmentV1;
}

const speed = (operator: ComparisonOperator, value: number, after?: string): EventTrigger =>
  ({ type: "velocity", subject: SUBJECT, operator, speed: value, ...(after ? { after } : {}) }) as EventTrigger;

const walkThenStand = (stop: number) => (t: number) => (t < stop ? 1.3 : 0);

test("meaning: only direction-less speeds below the stop speed are motion states", () => {
  const env = environment(1, () => 0);
  assert.equal(velocityTriggerMeaning(speed(ComparisonOperator.Equal, 0), env), "stopped");
  assert.equal(velocityTriggerMeaning(speed(ComparisonOperator.LessThanOrEqual, 0.1), env), "stopped");
  assert.equal(velocityTriggerMeaning(speed(ComparisonOperator.GreaterThan, 0), env), "moving");
  assert.equal(velocityTriggerMeaning(speed(ComparisonOperator.LessThan, 1.0), env), "literal");
  assert.equal(velocityTriggerMeaning(
    { ...speed(ComparisonOperator.LessThan, 0.1), direction: { x: 1, y: 0, z: 0 } } as EventTrigger, env), "literal");
});

// E.T. scenes use the humanoid preset, whose positions follow a smooth locomotion curve
// through the keys instead of straight lines: every case runs on both samplers.
for (const [name, visual] of [
  ["box", { type: "primitive", shape: "box" }],
  ["humanoid", { type: "preset", name: "humanoid", params: { motion: "walk" } }],
] as const) {
  const t = (title: string, fn: () => void) => test(`${name}: ${title}`, () => { VISUAL = visual; fn(); });
t("authored scene: a held key is stopped at the exact frame, as before", () => {
  const env = environment(4, walkThenStand(2));
  const literal = resolveEventSceneTime(speed(ComparisonOperator.Equal, 0), env);
  const states = resolveEventSceneTime(speed(ComparisonOperator.Equal, 0), env, 0, true);
  assert.ok(literal !== null && Math.abs(literal - 2) < 0.05, `literal ${literal}`);
  assert.ok(states !== null && Math.abs(states - literal!) < 1e-6, `motion states ${states}`);
});

t("tracked person standing: 'speed = 0' never happens literally, but they are stopped", () => {
  const env = environment(3, () => 0, 0.02);
  assert.equal(resolveEventSceneTime(speed(ComparisonOperator.Equal, 0), env), null);
  assert.equal(resolveEventSceneTime(speed(ComparisonOperator.Equal, 0), env, 0, true), 0);
});

t("tracked person standing: 'speed > 0' is true at frame 0 literally, but they never move", () => {
  const env = environment(3, () => 0, 0.02);
  assert.equal(resolveEventSceneTime(speed(ComparisonOperator.GreaterThan, 0), env), 0);
  assert.equal(resolveEventSceneTime(speed(ComparisonOperator.GreaterThan, 0), env, 0, true), null);
});

t("noisy walker who stops at 2 s is stopped shortly after 2 s", () => {
  const env = environment(4, walkThenStand(2), 0.01);
  const time = resolveEventSceneTime(speed(ComparisonOperator.LessThanOrEqual, 0), env, 0, true);
  assert.ok(time !== null && time >= 1.9 && time <= 2.3, `stopped at ${time}`);
});

t("noisy person who starts walking at 1.5 s is moving around 1.5 s", () => {
  const env = environment(3, (t) => (t < 1.5 ? 0 : 1.3), 0.01);
  const time = resolveEventSceneTime(speed(ComparisonOperator.GreaterThan, 0), env, 0, true);
  assert.ok(time !== null && time >= 1.2 && time <= 1.7, `moving at ${time}`);
});

t("explicit thresholds at or above the stop speed stay literal", () => {
  const env = environment(4, walkThenStand(2), 0.01);
  assert.ok(DEFAULT_STOP_SPEED < 1.0);
  assert.equal(
    resolveEventSceneTime(speed(ComparisonOperator.LessThan, 1.0), env, 0, true),
    resolveEventSceneTime(speed(ComparisonOperator.LessThan, 1.0), env),
  );
});

/** Stand 0-2 s, walk 2-4 s, stand 4-6 s: "pull out while still, push in when moving, settle when halted". */
function standWalkStand(settleAfter?: string): { env: EnvironmentV1; sections: Section[] } {
  const env = environment(6, (t) => (t >= 2 && t < 4 ? 1.3 : 0), 0.01);
  const action = (id: string, trigger: unknown) => ({ id, trigger, movement: { act: "static" } });
  return {
    env,
    sections: [{
      actions: [
        action("open", { type: "absoluteTime", time: 0 }),
        action("pull_out_while_still", speed(ComparisonOperator.Equal, 0)),
        action("push_in_while_moving", speed(ComparisonOperator.GreaterThan, 0)),
        action("settle_when_halted", speed(ComparisonOperator.Equal, 0, settleAfter)),
      ],
    }] as unknown as Section[],
  };
}

t("without after, 'halts' is the first stop: it fires with the opening stillness", () => {
  const { env, sections } = standWalkStand();
  const timed = new Map(resolveActionTimings(sections, 6, env).map((a) => [a.id, a]));
  assert.equal(timed.get("settle_when_halted")!.startTime, timed.get("pull_out_while_still")!.startTime);
});

t("with after, 'halts' is the next stop after the push-in starts", () => {
  const { env, sections } = standWalkStand("push_in_while_moving");
  const timed = new Map(resolveActionTimings(sections, 6, env).map((a) => [a.id, a]));
  const push = timed.get("push_in_while_moving")!.startTime!;
  const settle = timed.get("settle_when_halted")!.startTime!;
  assert.ok(push >= 1.7 && push <= 2.2, `push-in at ${push}`);
  assert.ok(settle >= 3.9 && settle <= 4.4, `settle at ${settle}`);
});

t("an after naming an unknown action is rejected", () => {
  const { env, sections } = standWalkStand("no_such_action");
  assert.throws(() => resolveActionTimings(sections, 6, env), /unknown action "no_such_action"/);
});

t("an event that never happens still fails, and the message says why", () => {
  const env = environment(3, () => 1.3, 0.01);     // walks the whole clip
  const sections = [{ actions: [
    { id: "open", trigger: { type: "absoluteTime", time: 0 }, movement: { act: "static" } },
    { id: "hold_when_stopped", trigger: speed(ComparisonOperator.Equal, 0), movement: { act: "static" } },
  ] }] as unknown as Section[];
  assert.throws(() => resolveActionTimings(sections, 3, env), (error: Error) => {
    assert.match(error.message, /trigger was never reached/);              // kept: analysis scripts match it
    assert.match(error.message, /hold_when_stopped: .*read as stopped/);
    assert.match(error.message, /never happens from scene 0\.00 s on; closest 1\.\d+/);
    return true;
  });
});
}

test("an action ending at the clip end never overshoots it in floating point", () => {
  // 0.28 + (3.48 - 0.28) = 3.4800000000000004 > 3.48: the optimizer rejected such a timeline.
  const sections = [{ actions: [
    { id: "late_start", trigger: { type: "absoluteTime", time: 0.28 }, movement: { act: "static" } },
  ] }] as unknown as Section[];
  const [action] = resolveActionTimings(sections, 3.48);
  assert.ok(action!.endTime! <= 3.48, `end ${action!.endTime}`);
  assert.equal(action!.endTime, 3.48);
});

// ─── onset: "stops" as a change, not a state ────────────────────────────────

const onset = (trigger: EventTrigger): EventTrigger => ({ ...trigger, onset: true }) as EventTrigger;

for (const [name, visual] of [
  ["box", { type: "primitive", shape: "box" }],
  ["humanoid", { type: "preset", name: "humanoid", params: { motion: "walk" } }],
] as const) {
  const t = (title: string, fn: () => void) => test(`${name}: onset: ${title}`, () => { VISUAL = visual; fn(); });

  t("a slow first moment is 'still' as a state, but 'stops' is the real stop later", () => {
    // stands 0-0.6 s, walks 0.6-2.5 s, stands again: "when the character stops" means about 2.5 s.
    const env = environment(4.5, (s) => (s >= 0.6 && s < 2.5 ? 1.3 : 0), 0.01);
    const stopped = speed(ComparisonOperator.LessThanOrEqual, 0);
    assert.equal(resolveEventSceneTime(stopped, env, 0, true), 0);
    const time = resolveEventSceneTime(onset(stopped), env, 0, true);
    assert.ok(time !== null && time >= 2.4 && time <= 2.8, `stops at ${time}`);
  });

  t("someone still the whole clip never 'stops' (and never 'starts moving')", () => {
    const env = environment(3, () => 0, 0.02);
    assert.equal(resolveEventSceneTime(onset(speed(ComparisonOperator.LessThanOrEqual, 0)), env, 0, true), null);
    assert.equal(resolveEventSceneTime(onset(speed(ComparisonOperator.GreaterThan, 0)), env, 0, true), null);
  });

  t("'starts moving' fires when the walk begins, not at frame 0", () => {
    const env = environment(3, (s) => (s < 1.5 ? 0 : 1.3), 0.01);
    const time = resolveEventSceneTime(onset(speed(ComparisonOperator.GreaterThan, 0)), env, 0, true);
    assert.ok(time !== null && time >= 1.2 && time <= 1.7, `starts at ${time}`);
  });

  t("a walker from the first frame never 'starts moving'", () => {
    const env = environment(3, () => 1.3, 0.01);
    assert.equal(resolveEventSceneTime(onset(speed(ComparisonOperator.GreaterThan, 0)), env, 0, true), null);
  });

  // Box only: the humanoid curve eases in from rest at the first key, so its literal
  // instantaneous speed crosses 1 m/s back and forth in the first hundredth of a second,
  // which is exactly the frame-level jitter that literal thresholds are sensitive to.
  if (name === "box") t("onset works on literal thresholds too", () => {
    const env = environment(4, walkThenStand(2));
    const time = resolveEventSceneTime(onset(speed(ComparisonOperator.LessThan, 1.0)), env, 0, true);
    assert.ok(time !== null && Math.abs(time - 2) < 0.05, `below 1 m/s at ${time}`);
  });

  t("a failed onset says so in the timing error", () => {
    const env = environment(3, () => 0, 0.02);
    const sections = [{ actions: [
      { id: "open", trigger: { type: "absoluteTime", time: 0 }, movement: { act: "static" } },
      { id: "hold_when_stops", trigger: onset(speed(ComparisonOperator.LessThanOrEqual, 0)), movement: { act: "static" } },
    ] }] as unknown as Section[];
    assert.throws(() => resolveActionTimings(sections, 3, env), /hold_when_stops: .*onset \(must become true after being false\)/);
  });
}
