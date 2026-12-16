/**
 * v14/v15: a dolly may name a subject but need not; arc/orbit/follow/track still must; truck/pedestal must not.
 * Also the optimizer's experiment weight hook. Run: npx ts-node --transpile-only tests/subject-optional-dolly.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { assertMovementSubjectReferences } from "../src/grounding/validation";
import { parseCameraDirectionDraft } from "../src/pipeline/validation";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { experimentWeightOverrides } from "../src/optimizer/compiler";

const character = { ref: "character", description: "the character" };
const start = { type: "absoluteTime", time: 0 };
const draft = (actions: unknown[]) => ({ sections: [{ actions }], totalDuration: 4 });

test("a camera-only push-in without targets is a valid draft", () => {
  // As the E.T. camera captions: "The camera pushes in." names nobody.
  assert.doesNotThrow(() => parseCameraDirectionDraft(draft([
    { id: "push_in", trigger: start, movement: { act: "dollyIn" } },
  ]), 4));
  assert.doesNotThrow(() => parseCameraDirectionDraft(draft([
    { id: "pull_out", trigger: start, movement: { act: "dollyOut", targets: [] } },
  ]), 4));
});

test("a dolly that names a subject is still valid", () => {
  assert.doesNotThrow(() => parseCameraDirectionDraft(draft([
    { id: "push_in_on_character", trigger: start, movement: { act: "dollyIn", targets: [character] } },
  ]), 4));
});

test("moves defined around a subject still require one, and truck/pedestal still refuse one", () => {
  for (const act of ["arcLeft", "arcRight", "orbit", "follow", "track"]) {
    assert.throws(() => assertMovementSubjectReferences(draft([
      { id: "move", trigger: start, movement: { act } },
    ]) as never), /movement.targets is empty/, act);
  }
  for (const act of ["truckLeft", "truckRight", "pedestalUp", "pedestalDown"]) {
    assert.throws(() => assertMovementSubjectReferences(draft([
      { id: "move", trigger: start, movement: { act, targets: [character] } },
    ]) as never), /subjectless/, act);
  }
});

test("the director instructions are v17: real subjects kept, none invented, follow and static only when asked", () => {
  // Read as text: importing director.ts loads the AI SDK, which a unit test does not need.
  const source = readFileSync(join(__dirname, "..", "src", "pipeline", "director.ts"), "utf8");
  assert.match(source, /DIRECTOR_PROMPT_VERSION = "camera-director-csl-v17-/);
  assert.match(source, /Use a static action only when the prompt asks the camera to stay still/);
  assert.match(source, /never add a static to wait for it/);
  assert.match(source, /Use follow or track only when the prompt asks the camera to follow, track or keep pace/);
  assert.doesNotMatch(source, /pair the dolly with a concurrent follow or track/);
  assert.match(source, /as context \("the camera pushes in as the character walks"\)/);
  assert.match(source, /the dolly itself always travels in the world/);
  assert.doesNotMatch(source, /dollyIn, dollyOut, arcLeft, arcRight, orbit, follow, and track require movement\.targets/);
  assert.match(source, /Never invent a subject to fill targets/);
  assert.match(source, /Set shotSize only when the prompt names a shot size/);
});

test("experiment weight overrides: unset is empty, valid JSON is applied, typos fail loudly", () => {
  assert.deepEqual(experimentWeightOverrides(undefined), {});
  assert.deepEqual(experimentWeightOverrides("  "), {});
  assert.deepEqual(experimentWeightOverrides('{"globalMinPath":0.25}'), { globalMinPath: 0.25 });
  assert.throws(() => experimentWeightOverrides('{"globalMinPth":0.25}'), /unknown weight "globalMinPth"/);
  assert.throws(() => experimentWeightOverrides('{"globalMinPath":-1}'), /finite number >= 0/);
  assert.throws(() => experimentWeightOverrides("0.25"), /JSON object/);
  assert.throws(() => experimentWeightOverrides("{bad"), /not JSON/);
});
