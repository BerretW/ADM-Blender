"""Naming rules for model intake (textures, bones, animations). No bpy dependency."""

import os
import re

IMAGE_EXTENSIONS = (".png", ".tga", ".tif", ".tiff", ".jpg", ".jpeg", ".bmp", ".exr", ".dds", ".ktx2")

# suffix -> map kind
SINGLE_SUFFIXES = {
    "basecolor": "BASE", "base_color": "BASE", "bc": "BASE", "albedo": "BASE", "diffuse": "BASE",
    "diff": "BASE", "d": "BASE", "color": "BASE", "col": "BASE", "base": "BASE", "basecolour": "BASE",
    "colour": "BASE", "albedotransparency": "BASE",
    "normal": "NORMAL", "n": "NORMAL", "nrm": "NORMAL", "nor": "NORMAL", "norm": "NORMAL",
    "normals": "NORMAL", "normalmap": "NORMAL", "normal_map": "NORMAL",
    "roughness": "ROUGHNESS", "rough": "ROUGHNESS", "rgh": "ROUGHNESS",
    "metallic": "METALLIC", "metalness": "METALLIC", "metal": "METALLIC", "mtl": "METALLIC",
    "ao": "AO", "occlusion": "AO", "ambientocclusion": "AO",
    "emissive": "EMISSIVE", "emission": "EMISSIVE", "emit": "EMISSIVE", "e": "EMISSIVE",
    "opacity": "OPACITY", "opc": "OPACITY", "alpha": "OPACITY",
}
_NORMAL_HINTS = {"gl": "OPENGL", "ogl": "OPENGL", "opengl": "OPENGL", "dx": "DIRECTX", "directx": "DIRECTX"}
for _name in ("normal", "nor", "nrm", "n"):
    for _hint in _NORMAL_HINTS:
        SINGLE_SUFFIXES[f"{_name}_{_hint}"] = SINGLE_SUFFIXES[f"{_name}{_hint}"] = "NORMAL"
TEXTURE_FOLDERS = ("texture", "textures", "tex", "materials", "material", "maps", "images", "skins")
# Channel order (R, G, B) of the common packed layouts.
DEFAULT_PACKED_LAYOUTS = {
    "orm": ("AO", "ROUGHNESS", "METALLIC"),
    "arm": ("AO", "ROUGHNESS", "METALLIC"),
    "rma": ("ROUGHNESS", "METALLIC", "AO"),
    "mra": ("METALLIC", "ROUGHNESS", "AO"),
    "rm": ("ROUGHNESS", "METALLIC", "NONE"),
    "rme": ("ROUGHNESS", "METALLIC", "EMISSIVE"),
}
PACKED_CHANNELS = ("AO", "ROUGHNESS", "METALLIC", "EMISSIVE", "OPACITY", "NONE")
MAP_KINDS = ("BASE", "NORMAL", "ROUGHNESS", "METALLIC", "AO", "PACKED", "EMISSIVE", "OPACITY")

_NAME_PREFIX = re.compile(r"^(skm|sk|sm|mi|mat|m|t|as|a|anim)[_\-]", re.IGNORECASE)
MATCH_THRESHOLD = 50


def parse_layout(value):
    """'AO,ROUGHNESS,METALLIC' (or a sequence) -> validated 3-tuple."""
    parts = value.split(",") if isinstance(value, str) else list(value)
    parts = tuple(p.strip().upper() or "NONE" for p in parts)
    parts += ("NONE",) * (3 - len(parts))
    if len(parts) != 3 or any(p not in PACKED_CHANNELS for p in parts):
        raise ValueError(f"invalid channel layout {value!r}; use three of {', '.join(PACKED_CHANNELS)}")
    return parts


def strip_prefix(name):
    return _NAME_PREFIX.sub("", name, count=1)


def name_key(name):
    return re.sub(r"[^a-z0-9]+", "", strip_prefix(name).lower())


def name_tokens(name):
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", strip_prefix(name))
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", words) if w]


def slug(name, default="asset"):
    value = re.sub(r"[^a-z0-9_]+", "_", strip_prefix(name).lower()).strip("_")
    if not value:
        return default
    return value if value[0].isalpha() else f"{default}_{value}"


def classify_texture(path, extra_layouts=None):
    """Return (set_name, kind, layout) for a texture file, or None when the suffix is unknown."""
    stem, ext = os.path.splitext(os.path.basename(path))
    if ext.lower() not in IMAGE_EXTENSIONS:
        return None
    parts = re.split(r"[_\-\s]+", stem)
    if len(parts) > 1 and parts[0].lower() == "t":
        parts = parts[1:]
    while len(parts) > 2 and re.fullmatch(r"\d{1,2}k", parts[-1], re.IGNORECASE):  # wood_diff_2k
        parts = parts[:-1]
    layouts = dict(DEFAULT_PACKED_LAYOUTS)
    for key, value in (extra_layouts or {}).items():
        layouts[key.lower()] = parse_layout(value)
    for width in (2, 1):
        if len(parts) <= width:
            continue
        suffix = "_".join(parts[-width:]).lower()
        name = "_".join(parts[:-width])
        if suffix in layouts:
            return name, "PACKED", layouts[suffix]
        if suffix in SINGLE_SUFFIXES:
            return name, SINGLE_SUFFIXES[suffix], None
    return None


def normal_hint(path):
    """'OPENGL' or 'DIRECTX' when the file name says so (Wood_NormalGL.png), otherwise None."""
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    match = re.search(r"(?:^|[_\-\s])(?:normal|nor|nrm|n)[_\-\s]?(gl|ogl|opengl|dx|directx)(?:[_\-\s]\d{1,2}k)?$", stem)
    return _NORMAL_HINTS[match[1]] if match else None


def match_score(set_name, target_name):
    """How well a texture set name fits a material or model name (0..100)."""
    a, b = name_key(set_name), name_key(target_name)
    if not a or not b:
        return 0
    if a == b:
        return 100
    if a.rstrip("0123456789") == b.rstrip("0123456789"):
        return 85
    if len(a) >= 4 and b.startswith(a) and len(b) - len(a) <= 2:
        return 75
    if len(a) >= 4 and b.endswith(a):
        return 70
    if len(b) >= 4 and a.endswith(b):
        return 60
    ta, tb = name_tokens(set_name), name_tokens(target_name)
    if ta and all(t in tb for t in ta):
        return 65
    singular = a[:-1] if a.endswith("s") else a
    if len(singular) >= 4 and b.startswith(singular):
        return 55
    return 0


class TextureSet:
    def __init__(self, name, directory):
        self.name, self.directory = name, directory
        self.maps = {}  # (kind, layout) -> [paths]

    def __repr__(self):
        return f"TextureSet({self.name!r}, {sorted(k for k, _ in self.maps)})"


def collect_texture_sets(files, extra_layouts=None):
    """Group recognised texture files into sets by (lowercase set name)."""
    sets, unknown = {}, []
    for path in sorted(files):
        info = classify_texture(path, extra_layouts)
        if info is None:
            if os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS:
                unknown.append(path)
            continue
        name, kind, layout = info
        entry = sets.setdefault(name.lower(), TextureSet(name, os.path.dirname(path)))
        entry.maps.setdefault((kind, layout), []).append(path)
    return sets, unknown


def pick_file(paths, referenced=()):
    """Prefer a file referenced by the model, then OpenGL normals and lossless formats; (path, ambiguous)."""
    if len({normal_hint(p) for p in paths}) > 1:  # the same map in both conventions
        paths = [p for p in paths if normal_hint(p) == "OPENGL"] or paths
    refs = [p for p in paths if os.path.normcase(p) in referenced]
    if len(refs) == 1:
        return refs[0], False
    order = {ext: i for i, ext in enumerate(IMAGE_EXTENSIONS)}
    best = sorted(paths, key=lambda p: (order.get(os.path.splitext(p)[1].lower(), 99), len(p), p))
    return best[0], len(best) > 1


def choose_set(sets, material_name, model_name, referenced_sets=(), single_material=False):
    """Return (set_key or None, candidates); more than one candidate means the choice is ambiguous."""
    scores = {}
    for key, entry in sets.items():
        score = match_score(entry.name, material_name)
        if score:
            score += 5
        if key in referenced_sets:
            score = max(score, 110)
        elif single_material:
            score = max(score, match_score(entry.name, model_name))
        scores[key] = score
    best = max(scores.values(), default=0)
    if best < MATCH_THRESHOLD:
        return None, []
    top = sorted(k for k, s in scores.items() if s == best)
    return (top[0], top) if len(top) == 1 else (None, top)


# --------------------------------------------------------------------------------------------------
# skeletons
# --------------------------------------------------------------------------------------------------
_SIDED = {"clavicle": "Shoulder", "upperarm": "UpperArm", "lowerarm": "LowerArm", "hand": "Hand",
          "thigh": "UpperLeg", "calf": "LowerLeg", "foot": "Foot", "ball": "Toes", "eye": "Eye"}
_FINGER_ROLES = {"thumb": "Thumb", "index": "Index", "middle": "Middle", "ring": "Ring", "pinky": "Little"}
_UE_SIDED = re.compile(r"^(?P<base>[a-z]+?)(?:_(?P<num>0[1-3]))?_(?P<side>l|r)$")


def unreal_variant(bone_names):
    """'UE4', 'UE5' or None."""
    names = {n.lower() for n in bone_names}
    if not {"pelvis", "spine_01", "thigh_l", "upperarm_l"} <= names:
        return None
    return "UE5" if names & {"spine_04", "spine_05", "neck_02"} else "UE4"


def unreal_role_map(bone_names):
    """Map Unreal mannequin bone names to ADM humanoid roles: {bone: role}."""
    lower = {n.lower(): n for n in bone_names}
    out = {}

    def put(key, role):
        if key in lower:
            out[lower[key]] = role

    put("pelvis", "hips")
    put("neck_01", "neck")
    put("head", "head")
    put("jaw", "jaw")
    spines = sorted(n for n in lower if re.fullmatch(r"spine_\d+", n))
    if spines:
        put(spines[0], "spine")
        if len(spines) >= 2:
            put(spines[-1], "upperChest" if len(spines) >= 3 else "chest")
        if len(spines) >= 3:
            put(spines[(len(spines) - 1) // 2], "chest")
    for key in lower:
        match = _UE_SIDED.match(key)
        if not match:
            continue
        base, num, side = match["base"], match["num"], "left" if match["side"] == "l" else "right"
        if base in _FINGER_ROLES and num:
            if base == "thumb":
                segment = ("Metacarpal", "Proximal", "Distal")[int(num) - 1]
            else:
                segment = ("Proximal", "Intermediate", "Distal")[int(num) - 1]
            out[lower[key]] = side + _FINGER_ROLES[base] + segment
        elif base in _SIDED and not num:
            out[lower[key]] = side + _SIDED[base]
    return out


def side_of(bone_name):
    match = re.search(r"(?:^|[_.\- ])(l|r|left|right)$", bone_name, re.IGNORECASE)
    return None if match is None else match[1][0].upper()


# --------------------------------------------------------------------------------------------------
# animations
# --------------------------------------------------------------------------------------------------
def match_animation(anim_stem, model_stems):
    """Longest model name that prefixes the animation name -> (model_stem, clip_name) or (None, name)."""
    anim = name_key(anim_stem)
    best = None
    for model in model_stems:
        key = name_key(model)
        if key and anim.startswith(key) and (best is None or len(key) > len(name_key(best))):
            best = model
    words = strip_prefix(anim_stem)
    if best is None:
        return None, words
    remaining, consumed = len(name_key(best)), 0
    for consumed, char in enumerate(words, 1):
        if char.isalnum():
            remaining -= 1
        if remaining == 0:
            break
    return best, words[consumed:].strip("_- ") or "clip"


_GENERIC_TAKE = re.compile(r"^(take|mixamo|unreal|scene|default|action|animation|anim|armature)[\s_.\-]*(take|com)?"
                           r"[\s_.\-]*\d*$", re.IGNORECASE)


def take_name(action_name):
    """Readable clip name of an imported action ('Armature|Walk|BaseLayer' -> 'Walk'); '' for generic names."""
    parts = [p for p in action_name.split("|") if p]
    if len(parts) >= 3:
        parts = parts[1:-1]
    name = re.sub(r"\.\d{3}$", "", parts[-1]) if parts else ""
    return "" if _GENERIC_TAKE.match(name) else name
