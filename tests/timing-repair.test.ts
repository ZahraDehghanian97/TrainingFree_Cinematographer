/**
 * One director repair when an event never happens in the scene (pipeline/orchestrator.ts), the typed timing error
 * it relies on (timeline/timing.ts) and the guard that a repair may change only the failing actions
 * (pipeline/director.ts). Run: npx ts-node --transpile-only tests/timing-repair.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { resolveActionTimings, UnresolvedTimingError } from "../src/timeline/timing";
import { assertOnlyListedActionsChanged } from "../src/pipeline/director";
import { fixedDraftGenerator, runPromptPipeline, type TimingRepairer } from "../src/pipeline/orchestrator";
import type { EnvironmentV1 } from "../src/types/environment";
import type { CameraDirectionDraft, Section } from "../src/types/dsl";

const FPS = 25;
const DURATION = 3;

/** A character walking right at 1.3 m/s from the very first frame ("in sync with the character's movement"). */
function environment(): EnvironmentV1 {
  const keys = Array.from({ length: DURATION * FPS + 1 }, (_, frame) => ({ t: frame / FPS, value: [1.3 * frame / FPS, 0.875, 0] }));
  return {
    schemaVersion: "1.0", kind: "environment", id: "walker", promptExampleId: "walker", prompt: "",
    clock: { durationSeconds: DURATION, timeDomain: "playback", fpsHint: FPS },
    world: { ground: { y: 0 }, overviewCamera: { position: [4, 3, 6], target: [0, 1, 0] } },
    semanticAnchors: [],
    entities: [{
      id: "subject_1", label: "character", layout: { role: "subject" },
      visual: { type: "primitive", shape: "box", params: {} },
      bounds: { type: "box", min: [-0.5, -0.5, -0.5], max: [0.5, 0.5, 0.5] },
      transform: {
        space: "world",
        position: { interpolation: "linear", extrapolation: "hold", keyframes: keys },
        rotation: [0, 0, 0, 1],
        scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.5, 1.75, 0.3] }] },
      },
    }],
  } as unknown as EnvironmentV1;
}

const character = { ref: "character", description: "the character" };
const hold = { id: "hold_framing", trigger: { type: "absoluteTime", time: 0 }, movement: { act: "static" } };
/** The misreading: "when the character starts moving right" as an onset, but they already move at 0 s. */
const onsetTruck = {
  id: "truck_with_character",
  trigger: { type: "velocity", subject: character, operator: "greaterThan", speed: 0, onset: true },
  movement: { act: "truckRight" },
};
const draft = (actions: unknown[]): CameraDirectionDraft =>
  ({ sections: [{ actions }], totalDuration: DURATION }) as unknown as CameraDirectionDraft;
const misread = draft([hold, onsetTruck]);
const repairedDraft = draft([hold, { ...onsetTruck, trigger: { type: "absoluteTime", time: 0 } }]);

const resolver = {
  async resolveSubjects() {
    return { scene: { id: "walker" }, bindings: [{ ref: "character", status: "resolved", subjectIds: ["subject_1"] }] };
  },
};
const noOptimizer = async () => ({ trajectory: {}, diagnostics: {}, compiledPlan: {} }) as never;

function run(timingRepair?: TimingRepairer | false) {
  return runPromptPipeline(environment(), "The camera trucks right in sync with the character's movement to the right.", {
    draftGenerator: fixedDraftGenerator(misread),
    subjectResolver: resolver,
    trajectoryOptimizer: noOptimizer,
    ...(timingRepair === undefined ? {} : { timingRepair }),
  });
}

test("the timeline throws a typed error with the action ids and the same message as before", () => {
  const sections = [{ actions: [
    { ...hold, trigger: { type: "absoluteTime", time: 0 } },
    { ...onsetTruck, trigger: { ...onsetTruck.trigger, subject: { id: "subject_1", description: "the character" } } },
  ] }] as unknown as Section[];
  assert.throws(() => resolveActionTimings(sections, DURATION, environment()), (error: unknown) => {
    assert.ok(error instanceof UnresolvedTimingError);
    assert.deepEqual(error.actionIds, ["truck_with_character"]);
    assert.equal(error.explanations.length, 1);
    assert.match(error.message.split("\n")[0]!, /^Could not resolve timing for action\(s\): truck_with_character; trigger was never reached/);
    return true;
  });
});

test("a repair may change only the listed actions", () => {
  const { onset: _onset, ...withoutOnset } = onsetTruck.trigger;
  assert.doesNotThrow(() => assertOnlyListedActionsChanged(misread, draft([hold, { ...onsetTruck, trigger: withoutOnset }]),
    ["truck_with_character"]));
  const touchedOther = draft([{ ...hold, movement: { act: "dollyIn" } }, repairedDraft.sections[0]!.actions[1]]);
  assert.throws(() => assertOnlyListedActionsChanged(misread, touchedOther, ["truck_with_character"]), /changed: hold_framing/);
  assert.throws(() => assertOnlyListedActionsChanged(misread, draft([hold]), ["truck_with_character"]), /removed: truck_with_character/);
  assert.throws(() => assertOnlyListedActionsChanged(misread, draft([hold, onsetTruck, { ...hold, id: "extra" }]),
    ["truck_with_character"]), /added: extra/);
});

test("a repair may re-anchor the failing event (onset, after) but not redefine it", () => {
  const { onset: _onset, ...withoutOnset } = onsetTruck.trigger;
  const reanchored = draft([hold, { ...onsetTruck, trigger: withoutOnset }]);
  assert.doesNotThrow(() => assertOnlyListedActionsChanged(misread, reanchored, ["truck_with_character"]));
  const after = draft([hold, { ...onsetTruck, trigger: { ...onsetTruck.trigger, after: "hold_framing" } }]);
  assert.doesNotThrow(() => assertOnlyListedActionsChanged(misread, after, ["truck_with_character"]));
  // "halts" redefined until it fires: threshold raised (GYPwh07eWok, mZmMhrrh5vs in E.T.)
  const loosened = draft([hold, { ...onsetTruck, trigger: { ...onsetTruck.trigger, speed: 0.505 } }]);
  assert.throws(() => assertOnlyListedActionsChanged(misread, loosened, ["truck_with_character"]),
    /truck_with_character \(beyond onset\/after\)/);
  // the event replaced by a time
  assert.throws(() => assertOnlyListedActionsChanged(misread, repairedDraft, ["truck_with_character"]),
    /beyond onset\/after/);
  // the movement changed
  const otherMove = draft([hold, { ...onsetTruck, movement: { act: "truckLeft" } }]);
  assert.throws(() => assertOnlyListedActionsChanged(misread, otherMove, ["truck_with_character"]), /beyond onset\/after/);
});

test("pipeline: one repair with the timeline's explanation, then the repaired plan is used", async () => {
  const calls: Array<{ actionIds: string[]; explanations: string[] }> = [];
  const result = await run(async (_prompt, _duration, given, failure) => {
    calls.push(failure);
    assert.deepEqual(given, misread, "the repair sees the draft that failed");
    return { draft: repairedDraft, modelId: "test", repairModelId: "test-repair", repairAttempts: 1, finishReason: "stop" };
  });
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0]!.actionIds, ["truck_with_character"]);
  assert.match(calls[0]!.explanations[0]!, /onset/);
  assert.deepEqual(result.draftCsl, repairedDraft, "the saved draft is the one that ran");
  assert.equal(result.models.repair, "test-repair");
});

test("pipeline: a repair that still never resolves fails with the original message first", async () => {
  await assert.rejects(run(async () => ({ draft: misread, modelId: "test", repairAttempts: 1, finishReason: "stop" })),
    (error: Error) => {
      assert.match(error.message.split("\n")[0]!, /^Could not resolve timing for action\(s\): truck_with_character;/);
      assert.match(error.message, /\(after one timing repair: Could not resolve timing/);
      return true;
    });
});

test("pipeline: a repair that errors (e.g. changed other actions) fails like before, with the reason", async () => {
  await assert.rejects(run(async () => { throw new Error("The timing repair changed actions it was not asked to change."); }),
    (error: Error) => {
      assert.match(error.message.split("\n")[0]!, /^Could not resolve timing for action\(s\)/);
      assert.match(error.message, /\(timing repair failed: The timing repair changed actions/);
      return true;
    });
});

test("pipeline: timingRepair false keeps the old behaviour exactly", async () => {
  await assert.rejects(run(false), (error: unknown) => error instanceof UnresolvedTimingError);
});

test("pipeline: a plan that resolves never calls the repair", async () => {
  let called = false;
  const result = await runPromptPipeline(environment(), "The camera trucks right.", {
    draftGenerator: fixedDraftGenerator(repairedDraft),
    subjectResolver: resolver,
    trajectoryOptimizer: noOptimizer,
    timingRepair: async () => { called = true; throw new Error("not expected"); },
  });
  assert.equal(called, false);
  assert.deepEqual(result.draftCsl, repairedDraft);
});
