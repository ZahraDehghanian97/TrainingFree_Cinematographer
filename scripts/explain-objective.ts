/**
 * Why did the optimizer choose this path? Score the planned path and modified versions of it with the
 * optimizer's own objective, term by term, using the shot's saved timeline, keyframes and options.
 *
 * Variants (positions changed; the camera is turned by exactly the change in direction to the subject, so the
 * planned framing offsets and the pinned start orientation are kept):
 *   planned           the path as saved (re-aimed only when --reaim all)
 *   rise x<k>         height change from the start scaled by k (e.g. 0.05 keeps 5% of the climb)
 *   still             the camera stays at its start position, aimed at the subject
 *   path x<k>         (--scales) the whole displacement from the start scaled by k: same direction, k of the
 *                     distance (e.g. path x0.05 travels 5% as far). Shows which terms prefer a long flight.
 * If a variant scores LOWER in total than the planned path, the solver stopped in a worse place than an
 * obvious alternative (a search / starting-path problem). If it scores HIGHER, the per-term table shows which
 * terms prefer the planned path, i.e. what pushed the camera there.
 *
 * --effort 0.1,1,10 adds a what-if, without changing the optimizer: an effort term (kinetic energy,
 * weight x sum over samples of |camera velocity|^2 x dt, in world terms and relative to the subject) and the
 * totals each variant would have with it. It shows whether the planned path would still be the cheapest of the
 * variants, and how much such a term would cost an ordinary shot. A real effect needs re-optimization.
 *
 *   npx ts-node --transpile-only scripts/explain-objective.ts \
 *     --scene <root>/video/<scene> --shot <shot> [--factors 0.02,0.1,0.3] [--scales 0.5,0.2,0.05]
 *     [--reaim all|variants|none] [--effort 0.1,1]
 *
 * It also prints the shot's cut times (smoothness terms are skipped across a cut, so a jump right after the
 * pinned start shows up as a cut near t = 0), the first steps of the planned path, and whatever the saved
 * diagnostics record about the starting-path search.
 */
import * as fs from "node:fs";
import * as path from "node:path";

import { sampleEnvironmentSubject } from "../src/environment/sampler";
import { compileLossPlan } from "../src/optimizer/compiler";
import { resolveOptimizerOptions } from "../src/optimizer/config/options";
import { lookAtQuaternion, multiplyQuat } from "../src/optimizer/shared/math";
import { withKeyframeCuts } from "../src/optimizer/shared/keyframes";
import { buildOptimizationTimes } from "../src/optimizer/shared/time";
import { ObjectiveEvaluator } from "../src/optimizer/solver/objective";
import type { CameraOptimizerInput, CameraStateSample, UserCameraKeyframe } from "../src/optimizer/types";
import { flattenTimeline } from "../src/timeline/flattener";
import type { EnvironmentV1 } from "../src/types/environment";

type Vec3 = [number, number, number];
type Quat = [number, number, number, number];

function arg(name: string, fallback?: string): string {
  const index = process.argv.indexOf(name);
  const value = index >= 0 ? process.argv[index + 1] : fallback;
  if (value === undefined) throw new Error(`missing ${name}`);
  return value;
}

const readJson = (file: string): any => JSON.parse(fs.readFileSync(file, "utf8"));

function nlerp(a: Quat, b: Quat, t: number): Quat {
  const sign = a[0] * b[0] + a[1] * b[1] + a[2] * b[2] + a[3] * b[3] < 0 ? -1 : 1;
  const q = a.map((v, i) => v * (1 - t) + sign * b[i]! * t) as Quat;
  const n = Math.hypot(...q);
  return q.map((v) => v / n) as Quat;
}

/** The saved output path, resampled at the optimizer's own sample times. */
function resample(samples: any[], times: readonly number[]): CameraStateSample[] {
  return times.map((time) => {
    let i = samples.findIndex((s) => s.t >= time);
    if (i <= 0) i = i === 0 ? 0 : samples.length - 1;
    const b = samples[i], a = samples[Math.max(0, i - 1)];
    const span = b.t - a.t, f = span > 1e-12 ? Math.min(1, Math.max(0, (time - a.t) / span)) : 0;
    return {
      time,
      position: a.position.map((v: number, k: number) => v * (1 - f) + b.position[k] * f) as Vec3,
      rotation: nlerp(a.rotation, b.rotation, f),
      fovYDegrees: a.fovYDegrees * (1 - f) + b.fovYDegrees * f,
    };
  });
}

function main(): void {
  const sceneDir = path.resolve(arg("--scene"));
  const shotDir = path.join(sceneDir, "shots", arg("--shot"));
  const factors = arg("--factors", "0.02,0.1,0.3").split(",").map(Number);
  // --reaim variants (default): turn moved variants toward the subject; all: also the planned path;
  // none: keep the planned orientation everywhere (use when re-aiming adds roll near a straight-down view).
  const reaimMode = arg("--reaim", "variants");
  const reaimAll = reaimMode === "all";

  const envFile = fs.readdirSync(path.join(sceneDir, "environment")).find((f) => f.endsWith(".json") && f !== "manifest.json")!;
  const environment = readJson(path.join(sceneDir, "environment", envFile)) as EnvironmentV1;
  const keyframesRaw = fs.existsSync(path.join(shotDir, "keyframes.json")) ? readJson(path.join(shotDir, "keyframes.json")) : [];
  const userKeyframes = (Array.isArray(keyframesRaw) ? keyframesRaw : keyframesRaw.keyframes ?? []) as UserCameraKeyframe[];
  const metadata = readJson(path.join(shotDir, "metadata.json"));
  const saved = readJson(path.join(shotDir, "diagnostics.json")).diagnostics;
  const input: CameraOptimizerInput = {
    environment,
    timeline: flattenTimeline(readJson(path.join(shotDir, "timeline.json"))),
    userKeyframes,
    options: { iterations: metadata.options?.iterations, outputFps: metadata.options?.outputFps },
  };
  const options = resolveOptimizerOptions(input);
  const effective = withKeyframeCuts({ ...input, options: { ...input.options, ...options } });
  const plan = compileLossPlan(effective);
  const times = buildOptimizationTimes(effective.environment, effective.timeline, userKeyframes,
    options.optimizationFps, plan.motionTransitions);
  const evaluator = new ObjectiveEvaluator(effective, plan, times, {
    aspectRatio: options.aspectRatio, cameraRadius: options.cameraRadius,
    collisionMargin: options.collisionMargin, nearPlane: options.nearPlane,
  });

  const subjectId = environment.entities.find((e: any) => e.layout?.role === "subject")?.id;
  const planned = resample(readJson(path.join(shotDir, "trajectory.json")).samples, times);
  const conjugate = (q: Quat): Quat => [-q[0], -q[1], -q[2], q[3]];
  // New rotation = (look-at from the new position) * (look-at from the planned position)^-1 * planned rotation.
  const aim = (states: CameraStateSample[]): CameraStateSample[] => subjectId && reaimMode !== "none"
    ? states.map((s, i) => {
      const centre = sampleEnvironmentSubject(environment, subjectId, s.time).center;
      const turn = multiplyQuat(lookAtQuaternion(s.position, centre) as Quat,
        conjugate(lookAtQuaternion(planned[i]!.position, centre) as Quat)) as Quat;
      return { ...s, rotation: multiplyQuat(turn, planned[i]!.rotation) as Quat };
    })
    : states;
  const start = planned[0]!.position;
  const variants: Array<[string, CameraStateSample[]]> = [["planned", reaimAll ? aim(planned) : planned]];
  for (const k of factors) {
    variants.push([`rise x${k}`, aim(planned.map((s) => ({ ...s, position: [s.position[0], start[1] + k * (s.position[1] - start[1]), s.position[2]] as Vec3 })))]);
  }
  variants.push(["still", aim(planned.map((s) => ({ ...s, position: [...start] as Vec3 })))]);
  const scales = process.argv.includes("--scales") ? arg("--scales").split(",").map(Number) : [];
  for (const k of scales) {
    variants.push([`path x${k}`, aim(planned.map((s) => ({
      ...s, position: s.position.map((v, axis) => start[axis]! + k * (v - start[axis]!)) as Vec3,
    })))]);
  }

  // Where the smoothness terms are switched off, and how the planned path leaves its start.
  const cuts = [...new Set([...(effective.timeline.cutTimes ?? []),
    ...userKeyframes.filter((keyframe) => keyframe.cutBefore).map((keyframe) => keyframe.time)])].sort((a, b) => a - b);
  console.log(`cut times (no smoothness across them): ${cuts.length ? cuts.map((t) => t.toFixed(3)).join(", ") : "none"}`);
  const steps = planned.slice(1, 6).map((s, i) => {
    const a = planned[i]!, d = Math.hypot(...s.position.map((v, axis) => v - a.position[axis]!));
    return `${a.time.toFixed(2)}-${s.time.toFixed(2)} s ${d.toFixed(3)} m (${(d / Math.max(1e-9, s.time - a.time)).toFixed(1)} m/s)`;
  });
  console.log(`first steps of the planned path: ${steps.join(" | ")}`);
  const pathLength = planned.slice(1).reduce((sum, s, i) =>
    sum + Math.hypot(...s.position.map((v, axis) => v - planned[i]!.position[axis]!)), 0);
  console.log(`planned path length ${pathLength.toFixed(2)} m over ${(planned.at(-1)!.time - planned[0]!.time).toFixed(2)} s`);
  const searchNotes = Object.entries(saved ?? {}).filter(([key]) => /seed|initial|search|candidate|movement|choice/i.test(key));
  if (searchNotes.length) {
    console.log("starting-path search (saved diagnostics): " + searchNotes.map(([key, value]) =>
      `${key}=${JSON.stringify(value).slice(0, 300)}`).join("; "));
  }

  const results = variants.map(([name, states]) => ({ name, states, ...evaluator.evaluate(states, true) }));
  console.log(`saved diagnostics: seed ${saved.initialLoss?.toFixed?.(2)}, final ${saved.finalLoss?.toFixed?.(2)}`
    + ` (re-scored planned: ${results[0]!.total.toFixed(2)}; close to final = the reconstruction is faithful)`);
  console.log(`rise of the planned path: ${(planned.at(-1)!.position[1] - start[1]).toFixed(2)} m over ${times.at(-1)!.toFixed(2)} s`);
  const types = new Map<string, string>();
  for (const r of results) for (const e of r.breakdown) types.set(e.id, e.type);
  const value = (r: typeof results[number], id: string) => r.breakdown.find((e) => e.id === id)?.weightedLoss ?? 0;
  const ids = [...types.keys()].sort((a, b) => Math.max(...results.map((r) => value(r, b))) - Math.max(...results.map((r) => value(r, a))));
  const pad = (s: string, n: number) => s.length >= n ? s.slice(0, n) : s + " ".repeat(n - s.length);
  console.log("\n" + pad("term", 36) + results.map((r) => pad(r.name, 13)).join(""));
  console.log(pad("TOTAL", 36) + results.map((r) => pad(Number.isFinite(r.total) ? r.total.toFixed(2) : String(r.total), 13)).join(""));
  for (const id of ids) {
    const row = results.map((r) => value(r, id));
    if (Math.max(...row) < 0.01) continue;
    console.log(pad(`${types.get(id)} ${id}`, 36) + row.map((v) => pad(v.toFixed(2), 13)).join(""));
  }
  const effortWeights = process.argv.includes("--effort") ? arg("--effort").split(",").map(Number) : [];
  if (effortWeights.length) {
    // Kinetic energy per unit weight: sum |dp/dt|^2 dt, world velocity and velocity relative to the subject.
    const energy = (states: CameraStateSample[], relative: boolean): number => states.slice(1).reduce((sum, s, i) => {
      const a = states[i]!, dt = s.time - a.time;
      if (dt <= 1e-9) return sum;
      const ds = relative && subjectId
        ? sampleEnvironmentSubject(environment, subjectId, s.time).center.map((v, k) =>
          v - sampleEnvironmentSubject(environment, subjectId, a.time).center[k]!)
        : [0, 0, 0];
      const v = s.position.map((p, k) => (p - a.position[k]! - ds[k]!) / dt);
      return sum + (v[0]! ** 2 + v[1]! ** 2 + v[2]! ** 2) * dt;
    }, 0);
    for (const relative of [false, true]) {
      const e = results.map((r) => energy(r.states, relative));
      console.log(`\neffort what-if (${relative ? "relative to the subject" : "world velocity"}): sum |v|^2 dt = `
        + results.map((r, i) => `${r.name} ${e[i]!.toFixed(2)}`).join(", "));
      for (const w of effortWeights) {
        const totals = results.map((r, i) => r.total + w * e[i]!);
        const best = totals.indexOf(Math.min(...totals));
        console.log(`  weight ${w}: totals ` + results.map((r, i) => `${r.name} ${totals[i]!.toFixed(2)}`).join(", ")
          + `  -> cheapest: ${results[best]!.name}`);
      }
    }
  }
  console.log("\nsafety violation (m): " + results.map((r) => `${r.name} ${evaluator.safetyViolation(r.states).toFixed(3)}`).join(", "));
}

main();
