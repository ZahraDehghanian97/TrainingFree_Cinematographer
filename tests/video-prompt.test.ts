import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";

import type { CameraDirectionDraft } from "../src/types/dsl";
import type { ResolveSubjectsRequest, SubjectResolver } from "../src/types/subject-binding";
import { fixedDraftGenerator } from "../src/pipeline/orchestrator";
import { generateShot } from "../scripts/video-prompt";
import { injectLensConstraint, lensRange, shiftToWindow, waitForReachable } from "../scripts/video-shot-lib";

const draft = (): CameraDirectionDraft => ({
  totalDuration: 4,
  sections: [{
    actions: [{
      id: "arc_right",
      trigger: { type: "absoluteTime", time: 0 },
      movement: {
        act: "arcRight" as never,
        duration: 4,
        targets: [{ ref: "main", description: "the main person" }],
        parameters: { arcAngle: 20 },
      },
    }],
  }],
});

test("injectLensConstraint adds one fov hold per action and does not mutate its input", () => {
  const original = draft();
  const { draft: injected, actionIds } = injectLensConstraint(original, 15.7);
  assert.deepEqual(actionIds, ["arc_right"]);
  assert.equal(original.sections[0]!.actions[0]!.constraints, undefined);
  assert.deepEqual(injected.sections[0]!.actions[0]!.constraints, [
    { config: { type: "nonSubjectAware", intrinsics: { fov: 15.7 } }, allFrames: true },
  ]);
});

test("injectLensConstraint leaves an action that already fixes the fov alone", () => {
  const first = injectLensConstraint(draft(), 15.7).draft;
  const second = injectLensConstraint(first, 30);
  assert.deepEqual(second.actionIds, []);
  assert.equal(second.draft.sections[0]!.actions[0]!.constraints!.length, 1);
});

test("shiftToWindow moves the plan into the shot window and leaves its input alone", () => {
  const original = draft();
  original.sections[0]!.actions.push({
    id: "dolly_after", trigger: { type: "relativeTime", actionId: "arc_right", reference: "end" as never, offset: 0 },
    movement: { act: "dollyIn" as never, targets: [{ ref: "main", description: "the main person" }] },
  } as never);
  original.sections[0]!.actions.push({
    id: "on_event",
    trigger: { operator: "or", triggers: [{ type: "absoluteTime", time: 1 },
      { type: "velocity", subject: { ref: "main", description: "x" }, operator: "lt" as never, speed: 0.1 }] },
    movement: { act: "static" as never },
  } as never);
  const { draft: shifted, eventTriggeredActionIds } = shiftToWindow(original, 1.7);
  assert.equal(shifted.totalDuration, 5.7);
  assert.deepEqual(shifted.sections[0]!.actions[0]!.trigger, { type: "absoluteTime", time: 1.7 });
  assert.equal((shifted.sections[0]!.actions[1]!.trigger as { offset: number }).offset, 0);   // follows its reference
  assert.equal((shifted.sections[0]!.actions[2]!.trigger as { triggers: { time?: number }[] }).triggers[0]!.time, 2.7);
  assert.deepEqual(eventTriggeredActionIds, ["on_event"]);
  assert.equal(original.totalDuration, 4);
  assert.deepEqual(original.sections[0]!.actions[0]!.trigger, { type: "absoluteTime", time: 0 });
  assert.equal(shiftToWindow(draft(), 0).draft.totalDuration, 4);                             // start 0: unchanged
  assert.throws(() => shiftToWindow(draft(), -1));
});

test("injectLensConstraint rejects impossible fields of view", () => {
  assert.throws(() => injectLensConstraint(draft(), 0));
  assert.throws(() => injectLensConstraint(draft(), 180));
});

test("waitForReachable retries until the host answers, and accepts any HTTP status", async () => {
  let calls = 0;
  const fetchImpl = (async () => {
    calls += 1;
    if (calls < 3) throw new Error("connect timeout");
    return { status: 308 } as Response;
  }) as unknown as typeof fetch;
  const status = await waitForReachable("https://example.test", 60_000, { fetchImpl, sleep: async () => undefined });
  assert.equal(status, 308);
  assert.equal(calls, 3);
});

test("waitForReachable gives up with a clear message", async () => {
  const fetchImpl = (async () => { throw new Error("connect timeout"); }) as unknown as typeof fetch;
  await assert.rejects(
    waitForReachable("https://example.test", 5, { fetchImpl, intervalMs: 10, sleep: async () => undefined }),
    /did not become reachable.*net2 login/s);
});

// Full pipeline on a real scene. Needs the supervisor's scene folder, so it is opt-in:
//   VIDEO_TEST_SCENE_DIR=/path/to/scenes/the-pianist npm run test:node
const sceneDir = process.env.VIDEO_TEST_SCENE_DIR;
test("generateShot: pinned start, shot window, optional lens hold, all artifacts", { skip: !sceneDir }, async () => {
  const repo = process.cwd();
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "video-prompt-"));
  const scene = "test-scene";
  const run = (script: string, ...args: string[]) => execFileSync(
    // Absolute path: the child runs in a temp folder, where a bare "ts-node/register" would not resolve.
    process.execPath, ["-r", require.resolve("ts-node/register"), path.join(repo, "scripts", script), ...args],
    { cwd: root, env: { ...process.env, TS_NODE_PROJECT: path.join(repo, "tsconfig.json") }, encoding: "utf8" });
  try {
    // The first call only imports the files and lists entities; for a relative-scale scene it
    // deliberately exits with status 2 ("choose a factor"), so that status is expected here.
    run("register-video-environment.ts", "--scene", scene,
      "--environment", path.join(sceneDir!, "scene.environment.json"),
      "--tracking", path.join(sceneDir!, "scene.tracking.json"));
  } catch (error) {
    if ((error as { status?: number }).status !== 2) throw error;
  }
  run("register-video-environment.ts", "--scene", scene, "--meters-per-unit", "15.2",
    "--description", "A man plays the piano.", "--video", "/data/clip.mp4");
  // metadata can be added later without recalibrating, and merges with what is already there
  run("register-video-environment.ts", "--scene", scene, "--frontend", "/data/frontend.npz");
  const registry = JSON.parse(fs.readFileSync(path.join(root, "video", scene, "scene.json"), "utf8"));
  assert.equal(registry.metersPerTrackerUnitApplied, 15.2);
  assert.equal(registry.description, "A man plays the piano.");
  assert.deepEqual(registry.sources, { video: "/data/clip.mp4", frontend: "/data/frontend.npz" });

  const resolver: SubjectResolver = {
    resolveSubjects: async (request: ResolveSubjectsRequest) => ({
      scene: request.scene,
      bindings: request.references.map((reference) => ({
        ref: reference.ref, status: "resolved", subjectIds: ["subject_1"],
      })),
    }),
  };
  const base = {
    scene, prompt: "arc around the main person", root, iterations: 60, shotSeconds: 4,
    draftGenerator: fixedDraftGenerator(draft(), "fake-director"), subjectResolver: resolver,
  };

  const held = await generateShot({ ...base, shot: "held", autoLens: true });
  const lens = lensRange(held.trajectory)!;
  assert.ok(lens.max - lens.min < 0.05, `lens should stay on the source value, got ${lens.min}-${lens.max}`);
  assert.ok(Math.abs(lens.min - held.metadata.sourceCamera!.fovYDegrees) < 0.05);
  assert.ok((held.metadata.startPinErrorMeters ?? 1) < 1e-3, "first sample sits on the pinned source camera");
  assert.ok(held.trajectory.samples.at(-1)!.t <= 4 + 1e-9, "trajectory is trimmed to the shot window");
  assert.deepEqual(held.metadata.lensInjectedActionIds, ["arc_right"]);
  for (const file of ["directorDraft", "csl", "binding", "timeline", "trajectory", "diagnostics", "llm", "metadata", "keyframes", "prompt"] as const) {
    assert.ok(fs.existsSync(held.shot[file]), `${file} was written`);
  }

  assert.equal(held.metadata.warnings.some((w: string) => w.includes("planned")), false, "director matched the requested length");
  const late = await generateShot({ ...base, shot: "late", start: 2, shotSeconds: 4, autoLens: true });
  assert.equal(late.trajectory.samples[0]!.t, 2, "the shot starts at the window start");
  assert.ok(Math.abs(late.trajectory.samples.at(-1)!.t - 6) < 1e-6, "and ends at start + length");
  assert.equal(late.metadata.options.planShiftedBySeconds, 2);
  const lateLens = lensRange(late.trajectory)!;
  assert.ok(lateLens.max - lateLens.min < 0.05, "the plan covers the whole window, so the lens is held to the end");
  const free = await generateShot({ ...base, shot: "free" });
  assert.deepEqual(free.metadata.lensInjectedActionIds, []);
});
