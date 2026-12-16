/**
 * v15: a dolly's travel is measured in the world (the camera's own motion), unless a follow or track of
 * its subject runs at the same time; the subject stays for framing and the distance floor.
 * Run: npx ts-node --transpile-only tests/dolly-world-frame.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { compileLossPlan } from "../src/optimizer/compiler";
import { dollyProgressFrame } from "../src/optimizer/compiler/dolly-frame";
import { resolveOptimizerOptions } from "../src/optimizer/config/options";
import { lookAtQuaternion } from "../src/optimizer/shared/math";
import { buildOptimizationTimes } from "../src/optimizer/shared/time";
import { ObjectiveEvaluator } from "../src/optimizer/solver/objective";
import type { CameraOptimizerInput, CameraStateSample } from "../src/optimizer/types";
import { flattenTimeline } from "../src/timeline/flattener";
import type { EnvironmentV1 } from "../src/types/environment";

type Vec3 = [number, number, number];
const DURATION = 2;
/** The dolly's own travel terms (translationRecipe); the subject's visibility/scale terms are separate. */
const TRAVEL = (p: { sourceType?: unknown; type: string }) => p.sourceType === "dollyInMovement"
  && p.type !== "subjectVisibility" && p.type !== "subjectScaleFloor";

/** A character walking 2 m toward a camera that stands 5 m away, looking at it along -z. */
function environment(): EnvironmentV1 {
  return {
    schemaVersion: "1.0", kind: "environment", id: "walk_toward_camera", promptExampleId: "walk_toward_camera",
    prompt: "The camera pushes in.", clock: { durationSeconds: DURATION, timeDomain: "playback", fpsHint: 25 },
    world: { ground: { y: 0 }, overviewCamera: { position: [4, 3, 6], target: [0, 1, 0] } },
    entities: [
      { id: "static_floor", layout: { role: "floor" }, visual: { type: "primitive", shape: "plane", params: {} },
        transform: { position: { keyframes: [{ t: 0, value: [0, 0, 0] }] } } },
      {
        id: "subject_1", label: "Main character", layout: { role: "subject" },
        visual: { type: "primitive", shape: "box", params: {} },
        transform: {
          space: "world",
          position: { interpolation: "linear", extrapolation: "hold", keyframes: [
            { t: 0, value: [0, 0.875, 0] }, { t: DURATION, value: [0, 0.875, 2] }] },
          rotation: [0, 0, 0, 1],
          scale: { interpolation: "step", extrapolation: "hold", keyframes: [{ t: 0, value: [0.5, 1.75, 0.3] }] },
        },
      },
    ],
    semanticAnchors: [{ id: "subject_1_center", entityId: "subject_1", label: "Main character" }],
  } as unknown as EnvironmentV1;
}

function input(withFollow: boolean): CameraOptimizerInput {
  const constraint = (type: string) => ({
    type: "interval", startTime: 0, endTime: DURATION, weight: 1,
    lossFunction: { type, parameters: { subjectId: "subject_1" }, sourceActionId: type },
  });
  const timeline = { sections: [{ startTime: 0, initKeyframes: [], constraints: [
    constraint("dollyInMovement"), ...(withFollow ? [constraint("followMovement")] : []),
  ] }], timeWarp: [] };
  return { environment: environment(), timeline: flattenTimeline(timeline as never), userKeyframes: [] };
}

/** Sum of the weighted losses that come from the dolly, for a camera moving `dz` metres along z. */
function dollyLoss(withFollow: boolean, dz: number): number {
  const raw = input(withFollow);
  const options = resolveOptimizerOptions(raw);
  const effective = { ...raw, options: { ...raw.options, ...options } };
  const plan = compileLossPlan(effective);
  const times = buildOptimizationTimes(effective.environment, effective.timeline, [], options.optimizationFps,
    plan.motionTransitions);
  const evaluator = new ObjectiveEvaluator(effective, plan, times, {
    aspectRatio: options.aspectRatio, cameraRadius: options.cameraRadius,
    collisionMargin: options.collisionMargin, nearPlane: options.nearPlane,
  });
  const start: Vec3 = [0, 1.5, 5];
  const states: CameraStateSample[] = times.map((t) => {
    const position: Vec3 = [start[0], start[1], start[2] + dz * (t / DURATION)];
    return { time: t, position, rotation: lookAtQuaternion(position, [0, 1.5, -10]) as never, fovYDegrees: 40 };
  });
  const dollyIds = new Set(plan.primitives.filter(TRAVEL).map((p) => p.id));
  return evaluator.evaluate(states, true).breakdown
    .filter((entry: { id: string }) => dollyIds.has(entry.id))
    .reduce((sum: number, entry: { weightedLoss: number }) => sum + entry.weightedLoss, 0);
}

test("the frame decision: world alone, subject only with a follow/track of the same subject", () => {
  const dolly = { type: "dollyInMovement", parameters: { subjectId: "subject_1" } };
  assert.equal(dollyProgressFrame(dolly, [dolly]), "world");
  assert.equal(dollyProgressFrame(dolly, [dolly, { type: "followMovement", parameters: { subjectId: "subject_1" } }]), "subject");
  assert.equal(dollyProgressFrame(dolly, [dolly, { type: "trackMovement", parameters: { subjectIds: ["subject_1"] } }]), "subject");
  assert.equal(dollyProgressFrame(dolly, [dolly, { type: "followMovement", parameters: { subjectId: "subject_2" } }]), "world");
  assert.equal(dollyProgressFrame({ type: "dollyInMovement", parameters: {} }, []), undefined);
  assert.equal(dollyProgressFrame({ type: "truckLeftMovement", parameters: { subjectId: "subject_1" } }, []), undefined);
});

test("the compiled dolly carries its frame and keeps its subject", () => {
  for (const [withFollow, frame] of [[false, "world"], [true, "subject"]] as const) {
    const raw = input(withFollow);
    const plan = compileLossPlan({ ...raw, options: { ...raw.options, ...resolveOptimizerOptions(raw) } });
    const dolly = plan.primitives.filter(TRAVEL);
    assert.ok(dolly.length > 0);
    for (const p of dolly) {
      assert.equal(p.parameters.progressFrame, frame, `${p.type} with follow=${withFollow}`);
    }
    // The subject is still there for the floor and the framing fallback.
    assert.ok(dolly.some((p) => p.parameters.subjectId === "subject_1" || (p.parameters.subjectIds as unknown[] | undefined)?.includes("subject_1")));
  }
});

test("world frame: backing away from a character who walks in is not a push-in", () => {
  // Floor: 30% of the ~5 m distance = ~1.5 m. A 1.7 m forward move meets it in the world. A 0.3 m retreat
  // while the character walks 2 m in is +1.7 m relative to them: a push-in in the old frame, a retreat now.
  const forward = dollyLoss(false, -1.7);
  const back = dollyLoss(false, 0.3);
  assert.ok(forward < 1e-6, `a real 1.7 m push-in should cost nothing, got ${forward}`);
  assert.ok(back > 1, `a 0.3 m retreat should be penalised in the world frame, got ${back}`);
});

test("subject frame (follow): the push is measured against the character, as before", () => {
  // With a follow of the same character the rig rides along: gaining 1.7 m on them is the push-in asked for.
  const back = dollyLoss(true, 0.3);
  assert.ok(back < 1e-6, `relative to the walking character this gains 1.7 m, so it should cost nothing, got ${back}`);
});
