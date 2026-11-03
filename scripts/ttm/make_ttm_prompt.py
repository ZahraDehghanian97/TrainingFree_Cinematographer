#!/usr/bin/env python3
"""Write the TTM text prompt for a shot from data the pipeline already has (no extra LLM call).

TTM's text prompt should say what is in the scene and how the camera moves. Both are known exactly:
  - scene : `description` in video/<scene>/scene.json, or - if absent - the labels of the subject
            entities in video/<scene>/environment/<scene>.json ("Main man in brown coat", ...);
  - camera: the resolved CSL of the shot (video/<scene>/shots/<shot>/csl.json): each action becomes one short
            qualitative clause ("the camera gently moves around the subject to the right, revealing a different
            perspective of the same scene"); `--style numeric` restores angles and metres.
Layout follows the pianist prompts that worked: rich scene description, "preserve appearance...", camera, quality.
Optional scene.json keys: `description` (rich, 1-2 sentences), `subjectRef` ("him", "the man"; default "the subject").
A template keeps the wording reproducible between runs; the LLM already did the creative step (the CSL).

Usage
  python scripts/ttm/make_ttm_prompt.py --scene-dir video/the-pianist --shot arc-a
    -> video/the-pianist/shots/arc-a/ttm_prompt.txt  (also printed); pass it to the converter with --prompt-file.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

# movement type -> (verb phrase, takes a target?)
MOVEMENTS = {
    "static": ("holds still", False),
    "follow": ("follows", True),
    "track": ("tracks alongside", True),
    "dollyIn": ("dollies in toward", True),
    "dollyOut": ("pulls back from", True),
    "panLeft": ("pans to the left", False),
    "panRight": ("pans to the right", False),
    "tiltUp": ("tilts up", False),
    "tiltDown": ("tilts down", False),
    "truckLeft": ("trucks to the left", False),
    "truckRight": ("trucks to the right", False),
    "pedestalUp": ("rises vertically", False),
    "pedestalDown": ("lowers vertically", False),
    "arcLeft": ("arcs to the left around", True),
    "arcRight": ("arcs to the right around", True),
    "craneUp": ("cranes up above", True),
    "craneDown": ("cranes down toward", True),
    "dutchLeft": ("rolls into a dutch angle to the left", False),
    "dutchRight": ("rolls into a dutch angle to the right", False),
    "zoomIn": ("zooms in on", True),
    "zoomOut": ("zooms out from", True),
    "orbit": ("orbits around", True),
}


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def subject_labels(environment: dict) -> dict:
    return {e["id"]: e.get("label") or e["id"] for e in environment.get("entities", [])}


def scene_description(registry: dict, environment: dict) -> str:
    if registry.get("description"):
        return registry["description"].strip().rstrip(".")
    labels = [e.get("label") for e in environment.get("entities", [])
              if e["id"].startswith("subject") and e.get("label")]
    if not labels:
        return "A cinematic film shot"
    return "A cinematic live-action shot of " + " and ".join(label[0].lower() + label[1:] for label in labels)


def target_text(movement: dict, labels: dict, subject_ref: str) -> str:
    """Numeric style only: name the target. The qualitative style uses `subject_ref` instead."""
    names = []
    for target in movement.get("targets") or []:
        text = target.get("description") or labels.get(target.get("id", ""), "")
        if text:
            names.append(text[0].lower() + text[1:])
    return " and ".join(names) if names else subject_ref


def clause(action: dict, labels: dict) -> str:
    """Numeric clause (style 'numeric'): the old wording with angles and distances."""
    movement = action["movement"]
    verb, takes_target = MOVEMENTS.get(movement["act"], (movement["act"], False))
    parameters = movement.get("parameters") or {}
    text = f"the camera {verb}"
    if takes_target:
        text += f" {target_text(movement, labels, 'the subject')}"
    angle = parameters.get("arcAngle")
    if angle is not None and movement["act"] in ("arcLeft", "arcRight", "orbit"):
        text += " in a full circle" if abs(angle) >= 359 else f" by about {angle:g} degrees"
    distance = parameters.get("distance")
    if distance is not None and movement["act"] in ("dollyIn", "dollyOut", "truckLeft", "truckRight"):
        text += f" for about {distance:g} metres"
    return text


def degree_word(angle) -> str:
    """Magnitude word instead of a number: video models follow 'gently' better than '25 degrees'."""
    if angle is None:
        return "smoothly"
    a = abs(angle)
    if a >= 359:
        return "all the way"
    if a < 12:
        return "slightly"
    if a < 40:
        return "gently"
    if a < 100:
        return "steadily"
    return "widely"


def soft_clause(action: dict, subject_ref: str) -> str:
    """Qualitative clause: direction and magnitude word, no numbers."""
    movement = action["movement"]
    act = movement["act"]
    parameters = movement.get("parameters") or {}
    verb, takes_target = MOVEMENTS.get(act, (act, False))
    if act in ("arcLeft", "arcRight", "orbit"):
        side = {"arcLeft": " to the left", "arcRight": " to the right", "orbit": ""}[act]
        word = degree_word(parameters.get("arcAngle"))
        if word == "all the way":
            return f"the camera moves all the way around {subject_ref}"
        return f"the camera {word} moves around {subject_ref}{side}"
    text = f"the camera {verb}"
    if takes_target:
        text += f" {subject_ref}"
    return text


def camera_sentence(csl: dict, labels: dict, subject_ref: str, style: str) -> str:
    actions = [a for section in csl["sections"] for a in section["actions"]]
    if style == "none":
        return ""
    if not actions:
        return "The camera stays steady."
    if style == "numeric":
        clauses = [clause(a, labels) for a in actions]
        return "Smooth, continuous cinematic camera movement: " + clauses[0] + "".join(
            f", then {c}" for c in clauses[1:]) + "."
    clauses = [soft_clause(a, subject_ref) for a in actions]
    text = clauses[0] + "".join(f", then {c}" for c in clauses[1:])
    text = text[0].upper() + text[1:]
    arcs = any(a["movement"]["act"] in ("arcLeft", "arcRight", "orbit") for a in actions)
    return text + (", revealing a different perspective of the same scene." if arcs else ".")


# Wording copied from the prompts that worked for the pianist (pianist_orbit25 / right15).
PRESERVE = "Preserve the {subject}'s appearance, clothing, expression and continuous movement."
QUALITY = "Realistic film texture, consistent surroundings and natural lighting."


def build_prompt(registry: dict, environment: dict, csl: dict, extra: str = "", style: str = "soft") -> str:
    """style: 'soft' (default; description, preserve, qualitative camera, quality), 'numeric' (old wording with
    angles), 'none' (no camera sentence at all: the motion signal alone carries the movement)."""
    labels = subject_labels(environment)
    subject_ref = registry.get("subjectRef") or "the subject"
    description = scene_description(registry, environment).strip().rstrip(".") + "."
    parts = [description]
    if style != "numeric":
        parts.append(PRESERVE.format(subject=subject_ref.replace("the ", "", 1) if subject_ref != "him" else "man"))
    camera = camera_sentence(csl, labels, subject_ref, style)
    if camera:
        parts.append(camera)
    parts.append(QUALITY if style != "numeric" else
                 "The people and objects keep their appearance, clothing and natural motion; the lighting stays "
                 "consistent; no cuts, no scene changes.")
    if extra:
        parts.append(extra.strip())
    return " ".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scene-dir", type=Path, required=True, help="video/<scene>")
    parser.add_argument("--shot", required=True)
    parser.add_argument("--output", type=Path, help="default: <shot dir>/ttm_prompt.txt")
    parser.add_argument("--style", choices=["soft", "numeric", "none"], default="soft",
                        help="soft: qualitative camera words (default); numeric: angles and metres; none: no camera sentence")
    parser.add_argument("--extra", default="", help="extra sentence appended to the prompt")
    args = parser.parse_args()

    scene = args.scene_dir
    shot = scene / "shots" / args.shot
    registry = read_json(scene / "scene.json")
    environment = read_json(scene / "environment" / f"{registry['sceneId']}.json")
    prompt = build_prompt(registry, environment, read_json(shot / "csl.json"), args.extra, args.style)
    words = len(scene_description(registry, environment).split())
    if not registry.get("description") or words < 15:
        print("WARNING: scene.json has no rich description (or it is short); TTM follows the text, so add one: "
              "subject appearance, clothing, setting, lighting.", file=__import__("sys").stderr)
    output = args.output or shot / "ttm_prompt.txt"
    output.write_text(prompt + "\n", encoding="utf-8")
    print(prompt)


if __name__ == "__main__":
    main()
