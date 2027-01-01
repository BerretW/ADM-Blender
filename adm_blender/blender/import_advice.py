"""Plain-language explanations for the guided model import. No bpy dependency.

Everything shown to a user who knows neither Blender, Unreal nor ADM terms is worded here.
"""

import os
import re

READY, CHECK, BLOCKED = "READY", "CHECK", "BLOCKED"
LARGE, SMALL = 50.0, 0.02  # metres; other sizes are questioned
HUMANOID_ROLES = 12

_OTHER_PROGRAM = "Open it in the program it was made in and export it as FBX or GLB, then choose that file here."
_UNREAL = ("This is Unreal's internal format, which only Unreal can open. In Unreal Editor right-click the asset, "
           "choose Asset Actions > Export, save it as FBX and choose that FBX here.")
_ARCHIVE = "This is a packed archive. Unpack it first, then choose the unpacked folder here."
UNSUPPORTED = {
    ".uasset": _UNREAL, ".umap": _UNREAL,
    ".blend": "This is a Blender project. Open it with File > Open and export it with File > Export > ADM Model.",
    ".zip": _ARCHIVE, ".rar": _ARCHIVE, ".7z": _ARCHIVE, ".unitypackage": _ARCHIVE,
    ".max": _OTHER_PROGRAM, ".ma": _OTHER_PROGRAM, ".mb": _OTHER_PROGRAM, ".c4d": _OTHER_PROGRAM,
    ".3ds": _OTHER_PROGRAM, ".dae": _OTHER_PROGRAM, ".skp": _OTHER_PROGRAM, ".ztl": _OTHER_PROGRAM,
    ".vrm": _OTHER_PROGRAM,
}

_ERRORS = (
    (r"ASCII FBX", "This FBX is damaged, or saved as text, which Blender can't read. Export it again and choose "
                   "the \"Binary\" FBX type."),
    (r"Version \d+ unsupported", "This FBX is too old. Export it again as FBX 2014 or newer."),
    (r"no mesh and no animation|no mesh in file", "The file holds no 3D model and no animation."),
    (r"incompatible with rig", "This animation was made for a different skeleton than the model has."),
    (r"no armature animation", "The file holds no skeleton animation."),
    (r"cannot read texture", "One of its textures is damaged or in an unknown format. Choose another texture."),
    (r"texture not found", "A chosen texture file no longer exists. Choose it again."),
    (r"strict textures", "A texture is missing or unclear, and the strict texture setting stops such models."),
    (r"PermissionError|Permission denied|Access is denied",
     "The result could not be saved. Close programs that use the file, or choose another output folder."),
    (r"No space left|disk full", "The disk is full. Free some space or choose another output folder."),
    (r"MemoryError", "There was not enough memory. Close other programs and try fewer models at once."),
    (r"unsupported file type", "This file type can't be read. Export the model as FBX or GLB."),
    (r"cannot read|not a binary|struct\.error|unpack|Invalid|AssertionError|KeyError|IndexError",
     "The file is damaged, incomplete or not really of this type. Download or export it again."),
)


def explain_error(text):
    """A sentence saying what is wrong and what to do about it."""
    for pattern, message in _ERRORS:
        if re.search(pattern, text, re.IGNORECASE):
            return message
    return "Something in this file could not be converted. The report file has the technical details."


def explain_warning(text):
    """Plain wording of a conversion warning, or None when there is nothing to know or do."""
    if "have no bone weights" in text:
        return "Some parts aren't attached to the skeleton, so they won't move with it."
    if "using generic.v1" in text and "requested" not in text and "no humanoid bones" not in text:
        return ("Its skeleton isn't a complete standard human one, so shared humanoid animations won't fit. "
                "Its own animations work.")
    match = re.search(r"material '(.+?)': .*(several .+? using .+|no matching textures)", text)
    if match:
        return (f"\"{match[1]}\" has a plain colour, no texture was found." if "no matching" in match[2] else
                f"More textures fit \"{match[1]}\". Check that it looks right.")
    if "collision mesh" in text:
        return "An invisible collision helper was left out."
    return None


def length(metres):
    if metres >= 100:
        return f"{metres:.0f} m"
    if metres >= 1:
        return f"{metres:.2f} m"
    return f"{metres * 100:.1f} cm" if metres >= 0.01 else f"{metres * 1000:.1f} mm"


def count(number, singular, plural=None):
    return f"{number} {singular if number == 1 else plural or singular + 's'}"


def _names(names, limit=4):
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def unsupported(paths):
    """[(title, explanation)] for files that are certainly meant as models but can't be read."""
    groups = {}
    for path in paths:
        extension = os.path.splitext(path)[1].lower()
        if extension in UNSUPPORTED:
            groups.setdefault((UNSUPPORTED[extension], extension), []).append(os.path.basename(path))
    return [(f"{_names(names, 2)} can't be read", text) for (text, _ext), names in groups.items()]


def _issue(text, fix="", button="", material=""):
    return {"text": text, "fix": fix, "button": button, "material": material}


def is_humanoid(info):
    return any(s["mapped_roles"] >= HUMANOID_ROLES for s in info["skeletons"])


def _describe_materials(info, materials, plan, issues):
    self_contained = info["path"].lower().endswith((".glb", ".gltf", ".usd", ".usda", ".usdc", ".usdz"))
    if not materials:
        plan.append("The file has no colours or textures. The model gets a plain look.")
        return
    if not info["has_uv"]:
        plan.append("The model has no UV map (the layout that places textures on it), so it keeps plain colours.")
        return
    kept = [n for n, f in materials.items() if f.get("embedded")]
    found = [n for n, f in materials.items() if f["maps"]]
    if kept:
        plan.append("The textures stored in the file are used.")
    if found:
        plan.append("Textures were found for all materials." if len(found) == len(materials) else
                    f"Textures were found for {len(found)} of {count(len(materials), 'material')}.")
    for name, entry in materials.items():
        if entry["ambiguous"] and not entry["maps"]:
            issues.append(_issue(f"More textures fit \"{name}\" and I can't tell which one is right. Choose its "
                                 "main colour texture; the rest is filled in by itself.",
                                 "PICK_TEXTURE", "Choose Texture", name))
        elif entry["ambiguous"]:
            used = os.path.basename(next(iter(entry["maps"].values())))
            issues.append(_issue(f"More textures fit \"{name}\". I used {used}. Change it if that's wrong.",
                                 "PICK_TEXTURE", "Use Another Texture", name))
        elif not entry["maps"] and not entry.get("embedded"):
            if self_contained and info.get("had_materials", True):
                plan.append(f"\"{name}\" has a plain colour.")
            else:
                issues.append(_issue(f"No texture was found for \"{name}\", so it will have a plain colour. If it "
                                     "should have a texture, choose it.", "PICK_TEXTURE", "Choose Texture", name))
        elif entry["maps"] and "BASE" not in entry["maps"]:
            issues.append(_issue(f"The main colour texture of \"{name}\" is missing.",
                                 "PICK_TEXTURE", "Choose Texture", name))


def _describe_normals(materials, tweaks, plan):
    normals = [f["normal"] for f in materials.values() if f.get("normal")]
    if not normals:
        return
    directx = [n for n in normals if n["convention"] == "DIRECTX"]
    if any(not n["certain"] for n in normals):
        kind = "DirectX, which Unreal uses" if directx else "OpenGL, which needs no change"
        plan.append(f"The relief texture (normal map) doesn't show its type. I assume {kind}. If dents look like "
                    "bumps, press Flip Relief.")
    elif directx:
        plan.append("The relief texture (normal map) is converted from the DirectX type to the engine's type.")
    tweaks.append(("FLIP_NORMALS", "Flip Relief"))


def describe(info, *, pose="TPOSE", facing="AUTO", profile="AUTO", scale=0.0, materials=None, clips=(),
             target="", problem="", animations=True):
    """Explain one analysed file.

    Returns {"state", "title", "plan": [text], "issues": [{text, fix, button, material}],
    "tweaks": [(fix, label)]}. ``clips`` are names of animations added to a model; ``target`` is the model
    an animation file belongs to and ``problem`` why it has none.
    """
    plan, issues, tweaks = [], [], []
    if info["kind"] == "EMPTY":
        return {"state": BLOCKED, "title": "Nothing to convert", "plan": [], "tweaks": [],
                "issues": [_issue(explain_error("no mesh and no animation in file"))]}
    if info["kind"] == "ANIMATION":
        title = count(len(info.get("takes") or [1]), "animation")
        if not animations:
            return {"state": BLOCKED, "title": title, "plan": [], "tweaks": [],
                    "issues": [_issue("Animations are switched off in the settings.")]}
        if target:
            plan.append(f"It is added to \"{target}\".")
            return {"state": READY, "title": title, "plan": plan, "issues": [], "tweaks": []}
        text = ("This file holds only movement, no model. It needs the character it was made for. Add that "
                "character's file too." if "no compatible" in problem else
                "More models fit this animation. Choose the right one below.")
        return {"state": BLOCKED, "title": title, "plan": [], "tweaks": [],
                "issues": [_issue(text, "ADD_FILES", "Add the Character") if "no compatible" in problem
                           else _issue(text)]}

    materials = info["materials"] if materials is None else materials
    factor = scale or info["auto_scale"]
    size = [v * factor for v in info["size"]]
    humanoid = is_humanoid(info)
    skeleton = max(info["skeletons"], key=lambda s: s["mapped_roles"]) if info["skeletons"] else None
    if humanoid:
        title = f"Human-like character, {length(size[2])} tall"
    elif skeleton:
        title = f"Model with a skeleton ({count(skeleton['bones'], 'bone')}), {length(max(size))} large"
    else:
        title = f"Object, {' × '.join(length(v) for v in size)}"

    if factor != 1.0:
        before = length(max(info["size"]))
        plan.append(f"Its size is changed from {before} to {length(max(size))}." if scale else
                    f"Its size ({before}) is clearly a unit mistake. It is corrected to {length(max(size))}.")
    if max(size) > LARGE:
        issues.append(_issue(f"It is {length(max(size))} large. If that's too much, make it smaller.",
                             "SCALE_DOWN", "Make It 100× Smaller"))
    elif 0.0 < max(size) < SMALL:
        issues.append(_issue(f"It is only {length(max(size))} large. If that's too little, make it larger.",
                             "SCALE_UP", "Make It 100× Larger"))

    mirrored = bool(skeleton and skeleton["mirrored"])
    turned = facing == "ROTATE_180" or (facing == "AUTO" and mirrored)
    if turned:
        plan.append("It is turned around to face forward." if facing == "AUTO" else "It is turned around.")
    tweaks.append(("TURN", "Don't Turn It" if turned else "Turn Around"))

    if humanoid and profile == "AUTO":
        if skeleton["pose"] == "A" and pose == "TPOSE":
            plan.append("Its arms hang down (A-pose). They are raised to the sides (T-pose), which the engine "
                        "needs for shared animations. The body and its animations stay the same.")
            tweaks.append(("KEEP_POSE", "Keep Arms Down"))
        elif skeleton["pose"] == "A":
            plan.append("Its arms stay down (A-pose), so animations shared between characters won't fit it.")
            tweaks.append(("TPOSE", "Raise Arms"))
        else:
            plan.append("Its skeleton is recognised as human, so it can use shared animations.")
    elif skeleton:
        plan.append("Its skeleton is kept as it is. It can use animations made for it.")

    _describe_materials(info, materials, plan, issues)
    _describe_normals(materials, tweaks, plan)
    if clips and animations:
        plan.append(f"{count(len(clips), 'animation')} added: {_names(list(clips))}.")
    if info.get("object_animation"):
        plan.append("Movement without a skeleton can't be converted. The model is exported standing still.")
    return {"state": CHECK if issues else READY, "title": title, "plan": plan, "issues": issues, "tweaks": tweaks}


def summarize(report):
    """Plain summary of a batch report: {"title", "done", "failed": [(name, text)], "notes": [(name, text)]}."""
    assets = report["assets"]
    done = [a for a in assets if a["status"] in ("OK", "PARTIAL")]
    clips = sum(len(a.get("animations", ())) for a in done)
    skipped = sum(a["status"] == "SKIPPED" for a in assets)
    text = count(len(done), "model")
    if clips:
        text += f" and {count(clips, 'animation')}"
    verb = "would convert without problems" if report["dry_run"] else "converted"
    failed, notes = [], []
    for asset in assets:
        name = os.path.splitext(os.path.basename(asset["source"]))[0]
        for message in asset["errors"][:3]:
            failed.append((name, explain_error(message)))
        plain = dict.fromkeys(filter(None, map(explain_warning, asset["warnings"])))
        notes += [(name, message) for message in plain]
    for item in report["unassigned_animations"]:
        failed.append((os.path.splitext(os.path.basename(item["source"]))[0],
                       "No model in this selection fits this animation. Add its character and convert again."))
    if skipped:
        notes.insert(0, (count(skipped, "model"), "was left alone, because the result already exists."))
    return {"title": f"{text} {verb}." if done else "Nothing was converted.", "done": len(done), "failed": failed,
            "notes": notes}
