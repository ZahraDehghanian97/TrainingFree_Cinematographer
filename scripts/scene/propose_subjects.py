#!/usr/bin/env python3
"""Stage "subjects": a VLM reads the user's request and the clip and names what SAM 3 should search for.

v2 (SAM 3): the model no longer draws boxes. SAM 3 is a *concept* segmenter - give it a short noun phrase and it finds
and tracks every matching instance - so the only thing the VLM has to produce is words:

  1. ffmpeg cuts `--frames` evenly spaced frames from the clip.
  2. The model (default `openai/gpt-6.1-sol`, reasoning effort `high`, via the Vercel AI Gateway Responses API) sees
     them plus the user's prompt and answers JSON: for each subject that matters for the requested camera move a
     `phrase` (what it looks like, <= 5 words), a plainer `fallback_phrase`, `instances` ("one" = a single object, "all" = every instance of the
     phrase forms the subject), a readable label, kind, ground_contact - plus a scene description and `subject_ref`.
  3. We validate (non-empty short phrase, unique ids, 1..MAX_SUBJECTS subjects, allowed enum values) and write
     `subjects.json`: the file both our segment stage (segment_sam3.py) and the supervisor's `build_environment.py`
     read. build only uses id/label/name/kind/ground_contact/color from it, so it needs no boxes.
  4. `subjects.proposal.json` keeps the raw answer, the model, the effort and the scene description / subject_ref
     (register_video_environment / make_ttm_prompt use them later).

No selection step exists on purpose: with `instances: "one"` segment_sam3.py takes the most confident track of the
phrase, so the phrase has to be discriminating ("man in tan jacket", not "man"), but short: SAM 3 grounds simple noun
phrases best and an over-described one (five attributes) finds nothing. If the phrase finds nothing, segment_sam3.py
tries `fallback_phrase` (just the category, "man") and records that it did.

Resumable: `subjects.json` + `subjects.proposal.json` with the same `inputsDigest` (video hash, frames, user prompt,
model, effort) are skipped; `--force` redoes it. `--review` stops (exit 3) after writing so a person can read it.

Usage
  python scripts/scene/propose_subjects.py --video clip.mp4 --out work/subjects --slug the-pianist \
      --prompt "the camera moves around the man" [--model openai/gpt-6.1-sol] [--effort high] [--frames 3]
Env: AI_GATEWAY_API_KEY (from .env or the environment), HTTPS_PROXY honoured (urllib).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_MODEL = "openai/gpt-6.1-sol"
DEFAULT_EFFORT = "high"
GATEWAY = "https://ai-gateway.vercel.sh/v1"
COLORS = ["#48bbff", "#ff8a48", "#7be07b", "#ff5fa2", "#c58bff", "#ffd84a"]
MAX_SUBJECTS = 4
MAX_PHRASE_WORDS = 5
MAX_FALLBACK_WORDS = 3

INSTRUCTIONS = """You prepare text prompts for SAM 3, a segmenter that finds and tracks objects in a video from a short
noun phrase. You get {n} frames of the clip, each preceded by its frame number. The user wants this camera move:
"{prompt}".

List the subjects that matter for that request: every person or object the camera should keep in view or move around
(usually 1-3, at most {max_subjects}; never the background, the room, the ground or the sky).

For each subject give:
- "phrase": what SAM 3 should search for - a SHORT noun phrase of at most {max_words} words: the category plus at most
  ONE visible attribute (clothing colour or garment, e.g. "man in tan jacket", "red car"). More attributes make SAM 3
  find nothing. Add the attribute only if several similar subjects are in view, otherwise use just the category. Never
  use names, film titles, professions or roles that cannot be seen.
- "fallback_phrase": the plain category only, at most {max_fallback} words ("man", "woman", "car"); used when the
  main phrase finds nothing.
- "instances": "one" when the subject is a single person/object, "all" only when every instance matching the phrase
  together forms the subject (a crowd, a row of chairs).
- "label": a short readable name, "kind": "human" or "object", "ground_contact": true if it stands or rests on the floor.

Also describe the scene in 1-2 plain sentences (who, where, what they do, lighting) as "scene_description", and decide
how to refer to the main subject ("him", "her", "it", "the man", ...) as "subject_ref".

Answer with JSON only, exactly this shape:
{{"scene_description": str, "subject_ref": str,
  "subjects": [{{"id": int starting at 1, "name": snake_case_str, "label": str, "kind": "human"|"object",
                 "ground_contact": bool, "phrase": str, "fallback_phrase": str, "instances": "one"|"all"}}]}}"""


class ProposalError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def probe(video: Path, ffprobe: str) -> dict:
    out = subprocess.run([ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height,nb_read_frames", "-of", "json", str(video)],
                         capture_output=True, text=True, check=True).stdout
    s = json.loads(out)["streams"][0]
    return {"width": int(s["width"]), "height": int(s["height"]), "frames": int(s["nb_read_frames"])}


def pick_frames(total: int, count: int) -> list[int]:
    if total < 1:
        raise ProposalError("video has no frames")
    count = max(1, min(count, total))
    if count == 1:
        return [0]
    return sorted({round(i * (total - 1) / (count - 1)) for i in range(count)})


def extract_frame(video: Path, index: int, dest: Path, ffmpeg: str) -> None:
    subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(video), "-vf", f"select=eq(n\\,{index})",
                    "-frames:v", "1", "-vsync", "0", str(dest)], check=True)
    if not dest.is_file() or dest.stat().st_size == 0:
        raise ProposalError(f"could not extract frame {index} from {video}")


def call_model(model: str, effort: str, prompt_text: str, images: list[tuple[int, Path]],
               api_key: str, timeout: int = 600) -> str:
    """Gateway Responses API: reasoning.effort + input_image parts. Returns the model's text."""
    content: list[dict] = [{"type": "input_text", "text": prompt_text}]
    for index, path in images:
        data = base64.b64encode(path.read_bytes()).decode()
        content.append({"type": "input_text", "text": f"Frame {index}:"})
        content.append({"type": "input_image", "image_url": f"data:image/png;base64,{data}"})
    body = {"model": model, "input": [{"role": "user", "content": content}],
            "reasoning": {"effort": effort}, "max_output_tokens": 16000}
    request = urllib.request.Request(f"{GATEWAY}/responses", data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {api_key}",
                                              "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as err:
        raise ProposalError(f"gateway HTTP {err.code}: {err.read()[:600].decode(errors='replace')}") from err
    except (urllib.error.URLError, TimeoutError) as err:
        raise ProposalError(f"gateway unreachable: {err}") from err
    text = payload.get("output_text")
    if not text:
        parts = []
        for item in payload.get("output", []):
            for part in item.get("content", []) or []:
                if part.get("type") in ("output_text", "text") and part.get("text"):
                    parts.append(part["text"])
        text = "".join(parts)
    if not text:
        raise ProposalError(f"model returned no text: {json.dumps(payload)[:600]}")
    return text


def parse_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        text = text.rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ProposalError(f"no JSON object in the model answer: {text[:300]}")
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError as err:
        raise ProposalError(f"model answer is not valid JSON ({err}): {text[:300]}") from err


def to_subjects(answer: dict, slug: str) -> dict:
    """Validate the model's concepts and build the subjects.json document (no pixel prompts)."""
    raw = answer.get("subjects")
    if not isinstance(raw, list) or not raw:
        raise ProposalError("the model proposed no subjects")
    if len(raw) > MAX_SUBJECTS:
        raise ProposalError(f"the model proposed {len(raw)} subjects (max {MAX_SUBJECTS}); narrow the request")
    subjects, seen = [], set()
    for position, item in enumerate(raw):
        try:
            sid = int(item.get("id", position + 1))
        except (TypeError, ValueError) as err:
            raise ProposalError(f"subject {position + 1}: id is not an integer") from err
        if sid < 1 or sid in seen:
            raise ProposalError(f"subject id {sid} is not a unique positive integer")
        seen.add(sid)
        phrase = " ".join(str(item.get("phrase", "")).split())
        if not phrase:
            raise ProposalError(f"subject {sid} has no phrase")
        if len(phrase.split()) > MAX_PHRASE_WORDS:
            raise ProposalError(f"subject {sid}: phrase has {len(phrase.split())} words (max {MAX_PHRASE_WORDS}): {phrase!r}")
        fallback = " ".join(str(item.get("fallback_phrase") or "").split())
        if not fallback:
            fallback = phrase                      # none given: the main phrase is its own (harmless) fallback
        elif len(fallback.split()) > MAX_FALLBACK_WORDS:
            raise ProposalError(f"subject {sid}: fallback_phrase has {len(fallback.split())} words (max {MAX_FALLBACK_WORDS}): {fallback!r}")
        instances = item.get("instances", "one")
        if instances not in ("one", "all"):
            raise ProposalError(f"subject {sid}: instances must be 'one' or 'all', got {instances!r}")
        kind = item.get("kind", "human")
        if kind not in ("human", "object"):
            raise ProposalError(f"subject {sid}: kind must be 'human' or 'object', got {kind!r}")
        subjects.append({"id": sid, "name": str(item.get("name") or f"subject_{sid}"),
                         "label": str(item.get("label") or phrase), "kind": kind,
                         "ground_contact": bool(item.get("ground_contact", False)),
                         "color": COLORS[len(subjects) % len(COLORS)], "phrase": phrase, "fallback_phrase": fallback, "instances": instances})
    return {"slug": slug, "subjects": subjects, "floor_polygons": [],
            "geometry_notes": "Concepts proposed automatically by a vision-language model for SAM 3; "
                              "see subjects.proposal.json."}


def digest(video_hash: str, frames: list[int], prompt: str, model: str, effort: str) -> str:
    blob = json.dumps([video_hash, frames, prompt, model, effort, "v3-short-phrases"], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def run(args, model_call=call_model) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    video = Path(args.video)
    info = probe(video, args.ffprobe)
    frames = pick_frames(info["frames"], args.frames)
    want = digest(sha256_file(video), frames, args.prompt, args.model, args.effort)
    subjects_path, proposal_path = out / "subjects.json", out / "subjects.proposal.json"
    if subjects_path.is_file() and proposal_path.is_file() and not args.force:
        try:
            if json.loads(proposal_path.read_text()).get("inputsDigest") == want:
                print(f"=== subjects: skipped (marker matches) -> {subjects_path}")
                return 0
        except json.JSONDecodeError:
            pass
    api_key = os.environ.get("AI_GATEWAY_API_KEY", "")
    if not api_key and not args.dry_run:
        raise ProposalError("AI_GATEWAY_API_KEY is not set (put it in .env or export it)")
    paths = []
    for index in frames:
        dest = out / f"frame_{index:05d}.png"
        if not args.dry_run:
            extract_frame(video, index, dest, args.ffmpeg)
        paths.append((index, dest))
    text = INSTRUCTIONS.format(n=len(frames), prompt=args.prompt, max_subjects=MAX_SUBJECTS, max_words=MAX_PHRASE_WORDS,
                              max_fallback=MAX_FALLBACK_WORDS)
    if args.dry_run:
        print(f"[dry-run] model={args.model} effort={args.effort} frames={frames} size={info['width']}x{info['height']}")
        print(text)
        return 0
    print(f"=== subjects: asking {args.model} (effort {args.effort}) about frames {frames}")
    answer = parse_json(model_call(args.model, args.effort, text, paths, api_key))
    doc = to_subjects(answer, args.slug)
    subjects_path.write_text(json.dumps(doc, indent=2) + "\n")
    proposal_path.write_text(json.dumps({
        "inputsDigest": want, "model": args.model, "reasoningEffort": args.effort, "frames": frames,
        "userPrompt": args.prompt, "video": info,
        "sceneDescription": answer.get("scene_description", ""), "subjectRef": answer.get("subject_ref", ""),
        "rawAnswer": answer}, indent=2) + "\n")
    print(f"=== subjects: {len(doc['subjects'])} subject(s) -> {subjects_path}")
    for s in doc["subjects"]:
        print(f"    {s['id']}: {s['phrase']!r} (fallback {s['fallback_phrase']!r}, {s['instances']}, {s['kind']})")
    if args.review:
        print("    --review: stopping here; re-run without --review to continue.")
        return 3
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--slug", required=True)
    ap.add_argument("--prompt", default="", help="the user's camera request, used as a hint for what matters")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--effort", default=DEFAULT_EFFORT,
                    choices=["none", "minimal", "low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--frames", type=int, default=3)
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--ffprobe", default="ffprobe")
    ap.add_argument("--review", action="store_true", help="stop (exit 3) after writing so a person can look")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        return run(args)
    except ProposalError as err:
        print(f"subjects FAILED: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
