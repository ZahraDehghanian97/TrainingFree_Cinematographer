import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";

import type { CameraDirectionDraft } from "../src/types/dsl";
import type { ResolveSubjectsRequest, SubjectResolver } from "../src/types/subject-binding";
import { fixedDraftGenerator } from "../src/pipeline/orchestrator";
import { EnvironmentRepository } from "../src/pipeline/environment-repository";
import { buildStartPin } from "../scripts/pin-start-from-tracking";
import { generateShot } from "../scripts/video-prompt";

// A Blender-authored scene (scripts/blender/spec_to_environment.py) must work with the optimizer exactly like a
// reconstructed one, with the start pose pinned or free. Offline: fake director and grounding, small budget.
const python = process.env.PYTHON ?? "python3";
const hasPython = (() => {
  try { execFileSync(python, ["--version"]); return true; } catch { return false; }
})();

const draft = (): CameraDirectionDraft => ({
  totalDuration: 2,
  sections: [{
    actions: [{
      id: "pedestal_down",
      trigger: { type: "absoluteTime", time: 0 },
      movement: { act: "pedestalDown" as never, duration: 2, parameters: { distance: 0.4 } },
      constraints: [{ config: { type: "subjectAware", keepInFrame: true } as never, allFrames: true,
        targets: [{ ref: "main", description: "the walking person" }] } as never],
    }],
  }],
});

function exportScene(): string {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "blender-scene-"));
  const glb = path.join(root, "static.glb");
  fs.writeFileSync(glb, "glTF");          // content is not read by the optimizer; the exporter only copies it
  execFileSync(python, [path.join(process.cwd(), "scripts", "blender", "spec_to_environment.py"),
    "--spec", path.join(process.cwd(), "tests", "fixtures", "blender-mini.spec.json"), "--glb", glb, "--repo", root]);
  return root;
}

test("exported Blender scene loads and pins the source camera", { skip: !hasPython }, async () => {
  const root = exportScene();
  const environment = await new EnvironmentRepository(path.join(root, "video", "blender-mini", "environment")).load("blender-mini");
  assert.equal(environment.clock.durationSeconds, 4);
  assert.deepEqual(environment.entities.map((e) => e.id), ["static_backdrop", "static_floor", "subject_1"]);
  const pin = buildStartPin("blender-mini", 1.0, root);
  assert.deepEqual(pin.keyframes[0]!.position, [0, 1.5, 0]);
  assert.equal(pin.metersPerTrackerUnit, 1);
  // fovY from fy=2000 px and 535 px image height
  assert.ok(Math.abs(pin.fovYDegrees - (2 * Math.atan(535 / 2 / 2000) * 180) / Math.PI) < 1e-9);
});

test("generateShot on a Blender scene: pinned start vs --free-start", { skip: !hasPython }, async () => {
  const root = exportScene();
  const resolver: SubjectResolver = {
    resolveSubjects: async (request: ResolveSubjectsRequest) => ({
      scene: request.scene,
      bindings: request.references.map((reference) => ({ ref: reference.ref, status: "resolved", subjectIds: ["subject_1"] })),
    }),
  };
  const base = {
    scene: "blender-mini", prompt: "pedestal down, keep the person in frame", root, iterations: 60, shotSeconds: 2, start: 1,
    draftGenerator: fixedDraftGenerator(draft(), "fake-director"), subjectResolver: resolver,
  };

  const pinned = await generateShot({ ...base, shot: "pinned" });
  assert.ok((pinned.metadata.startPinErrorMeters ?? 1) < 1e-3, "pinned: first sample on the source camera");
  assert.equal(pinned.metadata.options.pinStart, true);
  assert.equal(JSON.parse(fs.readFileSync(pinned.shot.keyframes, "utf8")).keyframes.length, 1);

  const free = await generateShot({ ...base, shot: "free", pinStart: false });
  const keyframes = JSON.parse(fs.readFileSync(free.shot.keyframes, "utf8"));
  assert.deepEqual(keyframes.keyframes, [], "free start: no user keyframe");
  assert.match(keyframes.note, /not pinned/);
  assert.equal(free.metadata.startPinErrorMeters, null);
  assert.equal(free.metadata.sourceCamera, null, "no lens hold and no pin: the source camera is not read");
  assert.equal(free.metadata.options.pinStart, false);
  assert.ok(free.trajectory.samples.length > 2);
});
