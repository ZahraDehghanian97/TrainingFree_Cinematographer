/**
 * Plan E.T. samples with our prompt pipeline, one scene per sample (from scripts/et/et_to_scene.py).
 *
 * Each sample goes through `generateShot` (scripts/video-prompt.ts), the same path as `npm run video:prompt`:
 * director -> grounding -> timeline -> optimizer, the start pinned to E.T.'s first camera (unless --free-start),
 * the lens held at the sample's own field of view (--auto-lens), output sampled at 25 fps like E.T.
 *
 * The director's draft is cached per sample, caption, director model and director instructions version
 * (video/<scene>/director-cache-<caption>-<model>-<version>.json), so the free-start variant reuses exactly the
 * same plan and differs only in the optimizer's start pose, and new director instructions get fresh drafts.
 *
 *   npx ts-node scripts/et-batch.ts --root /media/external20/arian_fathi/work/et/scenes \
 *       --list /media/external20/arian_fathi/work/et/scenes/lists/pure_n200_s0.txt \
 *       --caption caption --shot ours-pinned-caption [--free-start] [--shard 0/4] [--limit 5]
 *
 * --draft-tag <name> writes and reads an independent set of drafts under the same instructions (noise runs).
 * Models come from LLM_MODEL / LLM_CSL_MODEL / LLM_GROUNDING_MODEL / LLM_REPAIR_MODEL (shell, then .env), resolved
 * exactly as the pipeline does (src/pipeline/model-provider.ts): the director is LLM_CSL_MODEL, else LLM_MODEL.
 * The network must already be open (net2 login in your shell); this script never calls net2.
 * TFC_OPTIMIZER_WEIGHTS='{"globalMinPath":0.25}' (JSON) overrides optimizer weights for an experiment; use a
 * shot name of its own, since finished samples are skipped. The value is printed and kept in the summary.
 * A shot whose event never happens gets one director timing repair (pipeline/orchestrator.ts), cached as
 * director-cache-...-timing-repair.json next to the draft; --no-timing-repair turns it off.
 * Finished samples (trajectory.json present) are skipped; failures are written to <shot>/error.txt and the
 * batch continues. A summary goes to <root>/runs/<shot>-<list>[-shard].json.
 */
import * as fs from "node:fs";
import * as path from "node:path";

import {
  DIRECTOR_PROMPT_VERSION, generateCameraDirectionDraft, repairDraftTiming, type DirectorGenerationResult,
} from "../src/pipeline/director";
import { getDirectorModelId, getGroundingModelId } from "../src/pipeline/model-provider";
import { experimentWeightOverrides } from "../src/optimizer/compiler";
import type { DraftGenerator, TimingRepairer } from "../src/pipeline/orchestrator";
import { generateShot } from "./video-prompt";

const KNOWN = new Set(["--root", "--list", "--caption", "--shot", "--free-start", "--shard", "--limit", "--iterations", "--draft-tag"]);
const FLAGS = new Set(["--free-start"]);
const ET_FPS = 25;

function parseArgs(argv: readonly string[]): Map<string, string> {
  const values = new Map<string, string>();
  for (let index = 0; index < argv.length; index += 1) {
    const [name, inline] = argv[index]!.split("=", 2);
    if (!KNOWN.has(name!)) throw new Error(`Unknown option: ${argv[index]}`);
    values.set(name!, FLAGS.has(name!) ? "1" : inline ?? argv[++index] ?? "");
  }
  return values;
}

/** Same rule as video-prompt.ts: .env fills only variables the shell has not set. */
function loadDotEnv(file = path.resolve(process.cwd(), ".env")): void {
  if (!fs.existsSync(file)) return;
  for (const line of fs.readFileSync(file, "utf8").split(/\r?\n/)) {
    const match = /^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$/.exec(line);
    if (!match || line.trim().startsWith("#")) continue;
    if (process.env[match[1]!] === undefined) process.env[match[1]!] = match[2]!.replace(/^(['"])(.*)\1$/, "$2");
  }
}

/** Model id -> a file-name-safe tag, e.g. openai/gpt-6-astra -> openai_gpt-6-astra. */
function modelTag(model: string): string {
  return model.replace(/[^A-Za-z0-9._-]+/g, "_");
}

/** The version's short form for file names: "camera-director-csl-v11-motion-states" -> "v11". */
function versionTag(version: string): string {
  return /-(v\d+)(?:-|$)/.exec(version)?.[1] ?? modelTag(version);
}

/** The instructions version the first benchmark drafts were written under (their files carry no version). */
const UNVERSIONED_CACHE_VERSION = "camera-director-csl-v10-shared-scene-events";

/**
 * The cache is per director model AND director instructions version: a plan written by one model, or under
 * other instructions, must never be reused (an Astra run would replay Luna's drafts; new rules would replay
 * old drafts). Caches written before versioning are read only for the version they were written under.
 */
function draftCacheFiles(
  sceneDir: string, caption: string, model: string, version: string, draftTag?: string,
): { write: string; read: string[] } {
  // --draft-tag keeps a second, independent set of drafts under the same instructions (e.g. "r2"): fresh
  // director calls, so two runs differ only by the director's own randomness (the noise level of a check).
  const suffix = draftTag ? `-${modelTag(draftTag)}` : "";
  const write = path.join(sceneDir, `director-cache-${caption}-${modelTag(model)}-${versionTag(version)}${suffix}.json`);
  const read = [write];
  if (version === UNVERSIONED_CACHE_VERSION && !draftTag) {
    read.push(path.join(sceneDir, `director-cache-${caption}-${modelTag(model)}.json`));
    if (model === "openai/gpt-6-luna") read.push(path.join(sceneDir, `director-cache-${caption}.json`));
  }
  return { write, read };
}

/** Director draft from the cache file, or from the LLM (then saved with the model and version that wrote it). */
function cachedDraft(cache: { write: string; read: string[] }, model: string, version: string): DraftGenerator {
  return async (text, duration, options) => {
    for (const candidate of cache.read) {
      if (!fs.existsSync(candidate)) continue;
      const cached = JSON.parse(fs.readFileSync(candidate, "utf8")) as {
        prompt: string; model?: string; promptVersion?: string; result: DirectorGenerationResult;
      };
      if (cached.prompt === text && (cached.model === undefined || cached.model === model)
        && (cached.promptVersion === undefined || cached.promptVersion === version)) return cached.result;
    }
    const result = await generateCameraDirectionDraft(text, duration, options);
    fs.writeFileSync(cache.write, `${JSON.stringify({ prompt: text, duration, model, promptVersion: version, result }, null, 2)}\n`, "utf8");
    return result;
  };
}

/**
 * The director's timing repair, cached next to the draft cache (same name + "-timing-repair"): a rerun reuses the
 * same repair, so comparisons between runs stay reproducible. It is reused only for the same prompt, the same
 * draft and the same failing actions.
 */
function cachedTimingRepair(draftCache: string, model: string, version: string): TimingRepairer {
  const file = draftCache.replace(/\.json$/, "-timing-repair.json");
  return async (text, duration, draft, failure, options) => {
    // "guard" names the repair rules: a repair cached under older rules (which allowed redefining the event) is
    // ignored and redone.
    const key = JSON.stringify({ guard: "anchor-only-v2", text, draft, actionIds: failure.actionIds });
    if (fs.existsSync(file)) {
      const cached = JSON.parse(fs.readFileSync(file, "utf8")) as { key: string; result: DirectorGenerationResult };
      if (cached.key === key) return cached.result;
    }
    const result = await repairDraftTiming(text, duration, draft, failure, options);
    fs.writeFileSync(file, `${JSON.stringify({
      prompt: text, model, promptVersion: version, failure, key, result,
    }, null, 2)}\n`, "utf8");
    return result;
  };
}

async function main(): Promise<void> {
  loadDotEnv();
  const args = parseArgs(process.argv.slice(2));
  const root = path.resolve(args.get("--root") ?? "");
  const listFile = args.get("--list");
  const caption = args.get("--caption") ?? "caption";
  const shot = args.get("--shot");
  if (!args.get("--root") || !listFile || !shot) throw new Error("--root, --list and --shot are required");
  if (caption !== "caption" && caption !== "caption_cam") throw new Error("--caption must be caption or caption_cam");
  if (!process.env.AI_GATEWAY_API_KEY && !process.env.VERCEL_OIDC_TOKEN) throw new Error("AI_GATEWAY_API_KEY is not set");

  let ids = fs.readFileSync(listFile, "utf8").split(/\s+/).filter(Boolean);
  const shard = args.get("--shard");
  if (shard) {
    const [k, n] = shard.split("/").map(Number);
    if (!Number.isInteger(k) || !Number.isInteger(n) || n! < 1 || k! < 0 || k! >= n!) throw new Error("--shard is k/n with 0 <= k < n");
    ids = ids.filter((_, index) => index % n! === k);
  }
  if (args.has("--limit")) ids = ids.slice(0, Number(args.get("--limit")));
  const iterations = args.has("--iterations") ? Number(args.get("--iterations")) : undefined;
  // The model the director call will really use (LLM_CSL_MODEL wins over LLM_MODEL), not just LLM_MODEL:
  // a cache named after LLM_MODEL while LLM_CSL_MODEL pointed elsewhere would mislabel every draft.
  const directorModel = getDirectorModelId();
  console.log(`director ${directorModel} (instructions ${DIRECTOR_PROMPT_VERSION}), grounding ${getGroundingModelId()}`);
  // Experiment weights (src/optimizer/compiler/index.ts experimentWeightOverrides): parsed here once so a
  // typo fails before any sample runs, printed so every log says which optimizer it used.
  const weightOverrides = experimentWeightOverrides();
  if (Object.keys(weightOverrides).length) console.log(`optimizer weight overrides ${JSON.stringify(weightOverrides)}`);

  const summary: Array<Record<string, unknown>> = [];
  let index = 0;
  for (const id of ids) {
    index += 1;
    const scene = `et_${id}`;
    const sceneDir = path.join(root, "video", scene);
    const shotDir = path.join(sceneDir, "shots", shot);
    if (fs.existsSync(path.join(shotDir, "trajectory.json"))) {
      summary.push({ id, status: "skipped (done)" });
      continue;
    }
    const startedAt = Date.now();
    try {
      const prompt = fs.readFileSync(path.join(sceneDir, `${caption}.txt`), "utf8").trim();
      const registry = JSON.parse(fs.readFileSync(path.join(sceneDir, "scene.json"), "utf8")) as { et: { frames: number } };
      const cacheFiles = draftCacheFiles(sceneDir, caption, directorModel, DIRECTOR_PROMPT_VERSION, args.get("--draft-tag"));
      const { result } = await generateShot({
        scene, shot, prompt, root,
        shotSeconds: (registry.et.frames - 1) / ET_FPS,
        autoLens: true,
        pinStart: !args.has("--free-start"),
        outputFps: ET_FPS,
        ...(iterations === undefined ? {} : { iterations }),
        draftGenerator: cachedDraft(cacheFiles, directorModel, DIRECTOR_PROMPT_VERSION),
        timingRepair: args.has("--no-timing-repair") ? false
          : cachedTimingRepair(cacheFiles.write, directorModel, DIRECTOR_PROMPT_VERSION),
      });
      const seconds = (Date.now() - startedAt) / 1000;
      summary.push({ id, status: "ok", seconds, finalLoss: result.diagnostics.finalLoss });
      console.log(`[${index}/${ids.length}] ${id}: ok (${seconds.toFixed(1)} s)`);
    } catch (error) {
      const message = error instanceof Error ? `${error.message}\n${error.stack ?? ""}` : String(error);
      fs.mkdirSync(shotDir, { recursive: true });
      fs.writeFileSync(path.join(shotDir, "error.txt"), message, "utf8");
      summary.push({ id, status: "failed", error: message.split("\n")[0] });
      console.log(`[${index}/${ids.length}] ${id}: FAILED ${message.split("\n")[0]}`);
    }
  }
  const runs = path.join(root, "runs");
  fs.mkdirSync(runs, { recursive: true });
  const name = `${shot}-${path.basename(listFile, ".txt")}${shard ? `-shard${shard.replace("/", "of")}` : ""}.json`;
  fs.writeFileSync(path.join(runs, name), `${JSON.stringify({
    shot, caption, freeStart: args.has("--free-start"), list: listFile,
    models: { director: directorModel, grounding: getGroundingModelId() },
    directorInstructions: DIRECTOR_PROMPT_VERSION,
    draftTag: args.get("--draft-tag") ?? null,
    timingRepair: !args.has("--no-timing-repair"),
    optimizerWeightOverrides: Object.keys(weightOverrides).length ? weightOverrides : null,
    samples: summary,
  }, null, 2)}\n`, "utf8");
  const ok = summary.filter((s) => s.status === "ok").length;
  const failed = summary.filter((s) => s.status === "failed").length;
  console.log(`\n${ok} ok, ${failed} failed, ${summary.length - ok - failed} skipped -> ${path.join(runs, name)}`);
}

if (require.main === module) {
  main().catch((error) => {
    console.error(error instanceof Error ? error.message : error);
    process.exit(1);
  });
}
