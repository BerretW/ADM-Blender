"""Texture discovery and PBR material assembly for model intake."""

import math
import os
import re

import bpy
import numpy as np

from . import unreal_rules as rules
from .materials import OCCLUSION_NODE

# material channel names accepted in overrides
CHANNELS = ("BASE", "NORMAL", "ORM", "ROUGHNESS", "METALLIC", "AO", "EMISSIVE", "OPACITY", "PACKED")
_ORM = ("AO", "ROUGHNESS", "METALLIC")


def list_textures(directories, depth=1):
    """Image files in ``directories`` and their subdirectories up to ``depth``."""
    files, seen = [], set()
    for base in directories:
        base = os.path.abspath(base)
        for current, subdirs, names in os.walk(base):
            if current[len(base):].count(os.sep) >= depth:
                subdirs[:] = []
            subdirs.sort()
            for name in sorted(names):
                path = os.path.join(current, name)
                if name.lower().endswith(rules.IMAGE_EXTENSIONS) and os.path.normcase(path) not in seen:
                    seen.add(os.path.normcase(path))
                    files.append(path)
    return files


def referenced_images(material, search_files):
    """Existing texture files that the imported FBX material points at (matched by path or file name)."""
    by_name = {}
    for path in search_files:
        by_name.setdefault(os.path.basename(path).lower(), path)
    found = []
    if material.node_tree is None:
        return found
    for node in material.node_tree.nodes:
        image = getattr(node, "image", None)
        if image is None:
            continue
        raw = bpy.path.abspath(image.filepath) if image.filepath else image.name
        name = os.path.basename(raw.replace("\\", "/")).lower()
        if name in by_name:
            found.append(by_name[name])
    return found


def detect_material(material_name, model_name, files, referenced=(), single_material=False,
                    extra_layouts=None):
    """Pick a texture set for one material.

    Returns {"set": name or None, "maps": {channel: path}, "layouts": {channel: layout},
    "ambiguous": [str], "missing": [channel]}.
    """
    sets, unknown = rules.collect_texture_sets(files, extra_layouts)
    refs = {os.path.normcase(p) for p in referenced}
    ref_sets = set()
    for path in referenced:
        info = rules.classify_texture(path, extra_layouts)
        if info:
            ref_sets.add(info[0].lower())
    key, candidates = rules.choose_set(sets, material_name, model_name, ref_sets, single_material)
    result = {"set": None, "maps": {}, "layouts": {}, "ambiguous": [], "missing": []}
    if key is None:
        if candidates:
            result["ambiguous"].append(f"texture sets {', '.join(candidates)} fit material '{material_name}' "
                                       "equally well; choose manually")
        names = {rules.name_key(material_name)} | ({rules.name_key(model_name)} if single_material else set())
        linked = [p for p in unknown if os.path.normcase(p) in refs]
        plain = linked if len(linked) == 1 else [
            p for p in unknown if rules.name_key(os.path.splitext(os.path.basename(p))[0]) in names - {""}]
        if plain and not candidates:  # chair.obj + chair.png
            path, _ambiguous = rules.pick_file(plain, refs)
            result.update(set=os.path.splitext(os.path.basename(path))[0], maps={"BASE": path})
            return result
        result["missing"] = ["BASE"]
        return result
    return _set_maps(sets[key], refs, result)


def _set_maps(entry, refs, result):
    result["set"] = entry.name
    packed = sorted((layout, paths) for (kind, layout), paths in entry.maps.items() if kind == "PACKED")
    for (kind, _layout), paths in sorted(entry.maps.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
        if kind == "PACKED":
            continue
        path, ambiguous = rules.pick_file(paths, refs)
        result["maps"][kind] = path
        if ambiguous:
            result["ambiguous"].append(f"several {kind} textures for set '{entry.name}', using "
                                       f"{os.path.basename(path)}")
    if packed:
        layout, paths = packed[0]
        path, ambiguous = rules.pick_file(paths, refs)
        channel = "ORM" if layout == _ORM else "PACKED"
        result["maps"][channel] = path
        result["layouts"][channel] = layout
        if ambiguous or len(packed) > 1:
            result["ambiguous"].append(f"several packed textures for set '{entry.name}', using "
                                       f"{os.path.basename(path)}")
    result["missing"] = [c for c in ("BASE", "NORMAL") if c not in result["maps"]]
    if not ({"ORM", "PACKED"} & set(result["maps"])):
        result["missing"] += [c for c in ("ROUGHNESS", "METALLIC") if c not in result["maps"]]
    return result


def maps_for_texture(path, extra_layouts=None):
    """Every map belonging to the texture set of one picked file, as detect_material() returns it."""
    path = os.path.abspath(path)
    result = {"set": None, "maps": {}, "layouts": {}, "ambiguous": [], "missing": []}
    info = rules.classify_texture(path, extra_layouts)
    if info is None:
        result.update(set=os.path.splitext(os.path.basename(path))[0], maps={"BASE": path})
        return result
    files = list_textures([os.path.dirname(path)], 0)
    sets, _unknown = rules.collect_texture_sets(files, extra_layouts)
    return _set_maps(sets[info[0].lower()], {os.path.normcase(path)}, result)


def working_images(material):
    """Images in an imported material that can really be used."""
    if material.node_tree is None:
        return []
    return [n.image for n in material.node_tree.nodes if n.type == "TEX_IMAGE" and not _broken(n.image)]


def _broken(image):
    return image is None or (image.packed_file is None and (
        image.size[0] == 0 or not os.path.isfile(bpy.path.abspath(image.filepath))))


# --------------------------------------------------------------------------------------------------
# normal map convention
# --------------------------------------------------------------------------------------------------
_CERTAIN = 0.05
_scores = {}


def _correlation(a, b):
    return float((a * b).sum() / max(float((a * a).sum() * (b * b).sum()), 1e-12) ** 0.5)


def _reduced(path, size):
    image = _load(path, True)
    try:
        rgb = _pixels(image)[..., :3]
    finally:
        bpy.data.images.remove(image)
    step = max(1, min(rgb.shape[:2]) // size)
    height, width = (n // step for n in rgb.shape[:2])
    return rgb[:height * step, :width * step].reshape(height, step, width, step, 3).mean((1, 3))


def _normal_score(path, base):
    """> 0 for OpenGL (+Y up), < 0 for DirectX normal maps; near 0 when the image does not tell.

    Two independent signs are added: a surface's slopes must be integrable (dp/dy == dq/dx), and baked
    base colours darken cavities, so brightness follows both slopes with the same sign.
    """
    normal = _reduced(path, 512) * 2.0 - 1.0
    if min(normal.shape[:2]) < 16:
        return 0.0
    z = np.maximum(normal[..., 2], 0.3)
    p, q = normal[..., 0] / z, normal[..., 1] / z
    dp, dq = p[2:, 1:-1] - p[:-2, 1:-1], q[1:-1, 2:] - q[1:-1, :-2]
    usable = (normal[1:-1, 1:-1, 2] > 0.3) & (np.abs(dp) < 1.0) & (np.abs(dq) < 1.0)
    score = _correlation(dp[usable], dq[usable])
    if base:
        light = _reduced(base, 512).mean(axis=2)
        if light.shape == normal.shape[:2]:
            gx, gy = light[1:-1, 2:] - light[1:-1, :-2], light[2:, 1:-1] - light[:-2, 1:-1]
            usable = (normal[1:-1, 1:-1, 2] > 0.3) & (np.abs(gx) < 0.15) & (np.abs(gy) < 0.15)
            cx = _correlation(normal[1:-1, 1:-1, 0][usable], gx[usable])
            cy = _correlation(normal[1:-1, 1:-1, 1][usable], gy[usable])
            score += math.copysign(abs(cx * cy) ** 0.5, cx * cy)
    return score


def _score(path, base):
    key = (os.path.normcase(path), os.path.getmtime(path), base and os.path.normcase(base))
    if key not in _scores:
        try:
            _scores[key] = _normal_score(path, base)
        except (ValueError, RuntimeError, MemoryError):
            _scores[key] = 0.0
    return _scores[key]


def normal_convention(path, base=None, default="DIRECTX"):
    """(convention, certain) of a normal map: file name, image content, its folder neighbours, default."""
    hint = rules.normal_hint(path)
    if hint:
        return hint, True
    score = _score(path, base)
    if abs(score) < _CERTAIN:
        sets, _unknown = rules.collect_texture_sets(list_textures([os.path.dirname(path)], 0))
        votes = []
        for entry in list(sets.values())[:16]:
            maps = {kind: paths[0] for (kind, _layout), paths in entry.maps.items()}
            if "NORMAL" in maps:
                votes.append(_score(maps["NORMAL"], maps.get("BASE")))
        clear = [v for v in votes if abs(v) >= _CERTAIN]
        if len(clear) < 2 or len({v > 0 for v in clear}) > 1:
            return default, False
        score = clear[0]
    return ("OPENGL" if score > 0 else "DIRECTX"), True


# --------------------------------------------------------------------------------------------------
# image processing
# --------------------------------------------------------------------------------------------------
def _load(path, non_color):
    image = bpy.data.images.load(os.path.abspath(path), check_existing=False)
    if image.size[0] == 0:
        raise ValueError(f"cannot read texture '{path}'")
    image.colorspace_settings.name = "Non-Color" if non_color else "sRGB"
    return image


def _pixels(image):
    width, height = image.size
    data = np.empty(width * height * 4, dtype=np.float32)
    image.pixels.foreach_get(data)
    return data.reshape(height, width, 4)


def _resize(array, shape):
    if array.shape[:2] == shape:
        return array
    rows = np.arange(shape[0]) * array.shape[0] // shape[0]
    cols = np.arange(shape[1]) * array.shape[1] // shape[1]
    return array[rows][:, cols]


def _new_image(name, array, non_color, alpha=False):
    height, width = array.shape[:2]
    image = bpy.data.images.new(name, width, height, alpha=alpha)
    image.colorspace_settings.name = "Non-Color" if non_color else "sRGB"
    image.pixels.foreach_set(np.ascontiguousarray(array, dtype=np.float32).ravel())
    image.file_format = "PNG"
    image.pack()
    return image


def _label(path, suffix):
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r"_[^_]+$", "", stem)
    return f"{stem}_{suffix}"


class _ImageCache:
    """Derived images are shared between materials that use the same sources."""

    def __init__(self):
        self.items = {}

    def get(self, key, factory):
        if key not in self.items:
            self.items[key] = factory()
        return self.items[key]


def new_cache():
    return _ImageCache()


def _base_with_alpha(base, opacity, cache):
    def build():
        opacity_pixels = _pixels(_load(opacity, True))
        if base:
            rgba = _pixels(_load(base, False)).copy()
        else:
            rgba = np.ones_like(opacity_pixels)
        rgba[..., 3] = _resize(opacity_pixels, rgba.shape[:2])[..., 0]
        return _new_image(_label(base or opacity, "BaseColorAlpha"), rgba, False, alpha=True)

    return cache.get(("alpha", base, opacity), build)


def _alpha_mode(image):
    alpha = _pixels(image)[..., 3]
    if alpha.min() > 0.999:
        return "OPAQUE"
    soft = np.count_nonzero((alpha > 0.05) & (alpha < 0.95)) / alpha.size
    return "MASK" if soft < 0.1 else "BLEND"


def _gl_normal(path, directx, cache):
    if not directx:
        return cache.get(("normal", path, False), lambda: _load(path, True))

    def build():
        rgba = _pixels(_load(path, True)).copy()
        rgba[..., 1] = 1.0 - rgba[..., 1]
        rgba[..., 3] = 1.0
        return _new_image(_label(path, "NormalGL"), rgba, True)

    return cache.get(("normal", path, True), build)


def _orm_image(maps, layouts, cache):
    """glTF/ADM layout R=occlusion, G=roughness, B=metallic; returns (image, channels present)."""
    sources = {}
    for channel in ("ORM", "PACKED"):
        if channel in maps:
            for index, name in enumerate(layouts.get(channel, _ORM)):
                if name in _ORM:
                    sources[name] = (maps[channel], index)
    for name in _ORM:
        if name in maps:
            sources[name] = (maps[name], 0)
    if not sources:
        return None, ()
    paths = {p for p, _ in sources.values()}
    if len(paths) == 1 and all(index == _ORM.index(name) for name, (_, index) in sources.items()) \
            and ("ORM" in maps or {"ROUGHNESS", "METALLIC"} <= set(sources)):
        path = next(iter(paths))
        return cache.get(("data", path), lambda: _load(path, True)), tuple(sources)

    def build():
        loaded = {path: _pixels(_load(path, True)) for path in paths}
        shape = max((a.shape[:2] for a in loaded.values()), key=lambda s: s[0] * s[1])
        out = np.ones((*shape, 4), dtype=np.float32)
        out[..., 1] = 0.5
        out[..., 2] = 0.0
        for name, (path, index) in sources.items():
            out[..., _ORM.index(name)] = _resize(loaded[path], shape)[..., index]
        return _new_image(_label(sorted(paths)[0], "ORM"), out, True)

    return cache.get(("orm", tuple(sorted((k, v) for k, v in sources.items()))), build), tuple(sources)


def _emissive_from_packed(maps, layouts, cache):
    layout = layouts.get("PACKED", ())
    if "PACKED" not in maps or "EMISSIVE" not in layout:
        return None
    path, index = maps["PACKED"], layout.index("EMISSIVE")

    def build():
        source = _pixels(_load(path, True))
        out = np.ones_like(source)
        out[..., :3] = source[..., index:index + 1]
        return _new_image(_label(path, "Emissive"), out, False)

    image = cache.get(("emissive", path, index), build)
    return image if _pixels(image)[..., :3].max() > 0.01 else None


# --------------------------------------------------------------------------------------------------
# material assembly
# --------------------------------------------------------------------------------------------------
def build_material(material, maps, layouts=None, *, directx=True, cache=None):
    """Replace the material node tree with an ADM-exportable Principled setup."""
    cache = cache or new_cache()
    layouts = {k: rules.parse_layout(v) for k, v in (layouts or {}).items()}
    material.use_nodes = True
    tree = material.node_tree
    tree.nodes.clear()
    output = tree.nodes.new("ShaderNodeOutputMaterial")
    output.location = (400, 0)
    bsdf = tree.nodes.new("ShaderNodeBsdfPrincipled")
    tree.links.new(bsdf.outputs["BSDF"], output.inputs["Surface"])

    def texture(image, y, name=None):
        node = tree.nodes.new("ShaderNodeTexImage")
        node.image = image
        node.location = (-700, y)
        if name:
            node.name = node.label = name
        return node

    alpha_mode = "OPAQUE"
    base = maps.get("BASE")
    if maps.get("OPACITY"):
        node = texture(_base_with_alpha(base, maps["OPACITY"], cache), 300)
        alpha_mode = _alpha_mode(node.image)
        tree.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])
        if alpha_mode != "OPAQUE":
            tree.links.new(node.outputs["Alpha"], bsdf.inputs["Alpha"])
    elif base:
        node = texture(cache.get(("base", base), lambda: _load(base, False)), 300)
        tree.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])

    orm, channels = _orm_image(maps, layouts, cache)
    if orm is not None:
        if {"ROUGHNESS", "METALLIC"} & set(channels):
            node = texture(orm, 0)
            split = tree.nodes.new("ShaderNodeSeparateColor")
            split.location = (-350, 0)
            tree.links.new(node.outputs["Color"], split.inputs["Color"])
            tree.links.new(split.outputs["Green"], bsdf.inputs["Roughness"])
            tree.links.new(split.outputs["Blue"], bsdf.inputs["Metallic"])
        if "AO" in channels:
            texture(orm, -600, OCCLUSION_NODE)

    if maps.get("NORMAL"):
        node = texture(_gl_normal(maps["NORMAL"], directx, cache), -300)
        normal = tree.nodes.new("ShaderNodeNormalMap")
        normal.location = (-350, -300)
        tree.links.new(node.outputs["Color"], normal.inputs["Color"])
        tree.links.new(normal.outputs["Normal"], bsdf.inputs["Normal"])

    emissive = None
    if maps.get("EMISSIVE"):
        emissive = cache.get(("base", maps["EMISSIVE"]), lambda: _load(maps["EMISSIVE"], False))
    else:
        emissive = _emissive_from_packed(maps, layouts, cache)
    if emissive is not None:
        node = texture(emissive, -900)
        tree.links.new(node.outputs["Color"], bsdf.inputs["Emission Color"])
        bsdf.inputs["Emission Strength"].default_value = 1.0

    material.adm.alpha_mode = alpha_mode
    material.use_backface_culling = alpha_mode == "OPAQUE"
    return alpha_mode


def drop_broken_images(material):
    """Remove imported texture nodes whose file does not exist (they would break the export)."""
    if material.node_tree is None:
        return []
    removed = []
    for node in list(material.node_tree.nodes):
        if node.type != "TEX_IMAGE":
            continue
        image = node.image
        if _broken(image):
            removed.append(image.name if image else node.name)
            material.node_tree.nodes.remove(node)
    return removed
