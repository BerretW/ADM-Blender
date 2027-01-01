"""Unreal Engine FBX -> ADM intake: import, normalize, map, texture, retarget and export.

Every asset is processed inside a :class:`Transaction`, so a failed (or analysis-only) import leaves the
Blender file unchanged. Source files are only read; outputs are .adm / .adm_anim / JSON reports.
"""

import json
import math
import os
import traceback

import bpy
import numpy as np
from mathutils import Matrix, Vector

from ..core import skeleton as SK
from ..core import skeleton_profiles as SP
from ..core.rolemap import auto_map
from . import convert as cv
from . import rig
from . import unreal_materials as um
from . import unreal_rules as rules
from .export_adm import (ExportError, ExportOptions, ModelExporter, compute_rig_id, export_model,
                         rig_issue_blocks_semantic)
from .export_anim import AnimExporter

REPORT_NAME = "unreal_import_report.json"
T_LIMIT, A_LIMIT = 20.0, 75.0  # arm angle below horizontal: T <= 20 deg < A <= 75 deg
ROOT_MOTION_THRESHOLD = 0.05  # metres of horizontal root travel

DEFAULTS = {
    "pose": "KEEP",  # KEEP | TPOSE
    "facing": "AUTO",  # AUTO | KEEP | ROTATE_180
    "profile": "AUTO",  # AUTO (humanoid.vrm1 when valid) | GENERIC
    "normal_convention": "DIRECTX",  # DIRECTX | OPENGL
    "texture_dirs": [],
    "texture_search_depth": 1,
    "packed_layouts": {},  # suffix -> "R,G,B" channel roles
    "strict_textures": False,
    "weight_limit": 4,
    "display_bones": True,
    "image_format": "PRESERVE",
    "chunk_codec": "RAW",
    "animations": True,
    "binding": "AUTO",  # AUTO (exact + semantic for humanoids) | EXACT | SEMANTIC | BOTH
    "root_motion": "AUTO",  # AUTO | EXTRACT | IN_PLACE | IGNORE
    "language": "en",
    "overwrite": True,
    "overrides": {},  # file stem -> any of the settings above, plus "materials" and "anim_target"
}
_CHOICES = {
    "pose": ("KEEP", "TPOSE"), "facing": ("AUTO", "KEEP", "ROTATE_180"), "profile": ("AUTO", "GENERIC"),
    "normal_convention": ("DIRECTX", "OPENGL"), "binding": ("AUTO", "EXACT", "SEMANTIC", "BOTH"),
    "root_motion": ("AUTO", "EXTRACT", "IN_PLACE", "IGNORE"),
    "image_format": ("PRESERVE", "PNG", "AUTO", "KTX2", "DDS"), "chunk_codec": ("RAW", "ZSTD"),
}


class IntakeError(Exception):
    pass


class Settings:
    def __init__(self, data=None, **kw):
        values = {k: (v.copy() if isinstance(v, (dict, list)) else v) for k, v in DEFAULTS.items()}
        for source in (data or {}, kw):
            for key, value in source.items():
                if key not in DEFAULTS and key not in ("materials", "anim_target"):
                    raise IntakeError(f"unknown Unreal import setting {key!r}")
                if key in _CHOICES:
                    value = str(value).upper()
                    if value not in _CHOICES[key]:
                        raise IntakeError(f"setting {key!r} must be one of {', '.join(_CHOICES[key])}")
                values[key] = value
        values.setdefault("materials", {})
        values.setdefault("anim_target", "")
        self.__dict__.update(values)

    def as_dict(self):
        return dict(self.__dict__)

    def for_asset(self, stem):
        override = self.overrides.get(stem)
        if not override:
            return self
        data = self.as_dict()
        data.update(override)
        data["overrides"] = {}
        return Settings(data)


# --------------------------------------------------------------------------------------------------
# isolation and rollback
# --------------------------------------------------------------------------------------------------
_COLLECTIONS = ("objects", "meshes", "armatures", "materials", "images", "textures", "actions",
                "node_groups", "collections", "cameras", "lights", "curves")


class Transaction:
    """Removes every datablock created inside the block unless :meth:`keep` was called."""

    def __init__(self, context):
        self.context = context
        self.kept = False

    def __enter__(self):
        self.before = {name: {i.as_pointer() for i in getattr(bpy.data, name)} for name in _COLLECTIONS}
        render = self.context.scene.render
        self.frame = (self.context.scene.frame_current, render.fps, render.fps_base)
        return self

    def keep(self):
        self.kept = True

    def created(self, name):
        return [i for i in getattr(bpy.data, name) if i.as_pointer() not in self.before[name]]

    def __exit__(self, exc_type, exc, tb):
        if self.context.object is not None and self.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        scene = self.context.scene
        scene.frame_current, scene.render.fps, scene.render.fps_base = self.frame
        if not self.kept:
            ids = [i for name in _COLLECTIONS for i in self.created(name)]
            if ids:
                bpy.data.batch_remove(ids)
        return False


class IsolatedNames:
    """Temporarily rename existing datablocks so imported names stay exactly as in the FBX."""

    def __enter__(self):
        self.renamed = []
        index = 0
        for name in ("objects", "meshes", "armatures", "materials", "actions"):
            for item in list(getattr(bpy.data, name)):
                if item.library is None:
                    self.renamed.append((item, item.name))
                    item.name = f"__adm_hold_{index}"
                    index += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        for item, original in self.renamed:
            try:
                item.name = original
            except ReferenceError:
                pass
        return False


# --------------------------------------------------------------------------------------------------
# discovery and import
# --------------------------------------------------------------------------------------------------
def discover_fbx(inputs):
    """[(path, input root)] for files and (recursive) directories, without duplicates."""
    found, seen = [], set()
    for item in inputs:
        item = os.path.abspath(item)
        if os.path.isdir(item):
            paths = [os.path.join(d, n) for d, _s, names in os.walk(item) for n in names
                     if n.lower().endswith(".fbx")]
            root = item
        elif os.path.isfile(item) and item.lower().endswith(".fbx"):
            paths, root = [item], os.path.dirname(item)
        else:
            raise IntakeError(f"not an FBX file or directory: {item}")
        for path in sorted(paths):
            key = os.path.normcase(path)
            if key not in seen:
                seen.add(key)
                found.append((path, root))
    return found


def import_fbx(context, path):
    if context.object is not None and context.object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    before = {o.as_pointer() for o in bpy.data.objects}
    result = bpy.ops.import_scene.fbx(filepath=path, use_anim=True, ignore_leaf_bones=False,
                                      automatic_bone_orientation=False)
    if "FINISHED" not in result:
        raise IntakeError(f"FBX import failed: {path}")
    context.view_layer.update()
    return [o for o in bpy.data.objects if o.as_pointer() not in before]


def _depth(obj):
    n = 0
    while obj.parent is not None:
        obj, n = obj.parent, n + 1
    return n


def _skinned(obj, arm=None):
    return obj.type == "MESH" and any(m.type == "ARMATURE" and m.object is not None
                                      and (arm is None or m.object == arm) for m in obj.modifiers)


def world_heads(arm):
    mw = arm.matrix_world
    return {b.name: mw @ b.head_local for b in arm.data.bones}


def _roles(names):
    variant = rules.unreal_variant(names)
    return variant, (rules.unreal_role_map(names) if variant else auto_map(names))


def detect_mirrored(heads, parents, mapping):
    """True when the character's left side is on +X (i.e. it faces ADM +Z); None when unknown."""
    if mapping:
        table = {n: {"parent": parents.get(n), "head": tuple(cv.C3 @ heads[n])} for n in heads}
        facing = SK.facing_mirrored(SP.HUMANOID, table, {r: b for b, r in mapping.items()})
        if facing is not None:
            return facing
    left = [v.x for n, v in heads.items() if rules.side_of(n) == "L"]
    right = [v.x for n, v in heads.items() if rules.side_of(n) == "R"]
    if left and right:
        delta = sum(left) / len(left) - sum(right) / len(right)
        if abs(delta) > 1e-3:
            return delta > 0
    return None


def normalize_transforms(context, objects, rotation):
    """Bake FBX unit/axis/facing transforms into the data; objects end with unit scale."""
    worlds = {o: rotation @ o.matrix_world for o in objects}
    for obj in objects:
        if obj.animation_data:
            obj.animation_data_clear()
    desired = {}
    for obj in sorted(objects, key=_depth):
        world = worlds[obj]
        location, quat, _scale = world.decompose()
        skinned = obj.type == "ARMATURE" or _skinned(obj)
        if obj.type in ("MESH", "ARMATURE"):
            if obj.data.users > 1:
                obj.data = obj.data.copy()
            origin = Vector() if skinned else location
            bake = Matrix.Translation(-origin) @ world
            if obj.type == "MESH":
                obj.data.transform(bake, shape_keys=True)
                if bake.determinant() < 0:
                    obj.data.flip_normals()
                obj.data.update()
            else:
                obj.data.transform(bake)
            desired[obj] = Matrix.Translation(origin)
        else:
            desired[obj] = Matrix.LocRotScale(location, quat, None)
    for obj in sorted(objects, key=_depth):
        obj.matrix_parent_inverse = Matrix.Identity(4)
        if obj.parent is not None and obj.parent_type != "OBJECT":
            context.view_layer.update()
            obj.matrix_world = desired[obj]
        else:
            parent = desired.get(obj.parent, obj.parent.matrix_world if obj.parent else Matrix.Identity(4))
            obj.matrix_basis = parent.inverted_safe() @ desired[obj]
    context.view_layer.update()


# --------------------------------------------------------------------------------------------------
# skeleton
# --------------------------------------------------------------------------------------------------
def arm_angle(heads, mapping):
    """Mean angle (deg) of the upper arms below horizontal (+Z up), or None."""
    bone_of = {r: b for b, r in mapping.items()}
    angles = []
    for side in ("left", "right"):
        a, b = bone_of.get(side + "UpperArm"), bone_of.get(side + "LowerArm")
        if a and b:
            v = heads[b] - heads[a]
            angles.append(math.degrees(math.atan2(-v.z, math.hypot(v.x, v.y))))
    return sum(angles) / len(angles) if angles else None


def classify_pose(angle):
    if angle is None:
        return "UNKNOWN"
    if abs(angle) <= T_LIMIT:
        return "T"
    return "A" if T_LIMIT < angle <= A_LIMIT else "OTHER"


def _set_active(context, obj):
    for other in context.selected_objects:
        other.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj


def _pose_towards(context, arm, bone, child, direction):
    context.view_layer.update()
    pb = arm.pose.bones[bone]
    vector = arm.pose.bones[child].head - pb.head
    if vector.length < 1e-6:
        return
    head = pb.head.copy()
    rotation = vector.rotation_difference(direction).to_matrix().to_4x4()
    pb.matrix = Matrix.Translation(head) @ rotation @ Matrix.Translation(-head) @ pb.matrix


def _follow_ik_bones(context, arm):
    """Keep Unreal IK target bones on the limbs they mirror."""
    pairs = (("ik_hand_gun", "hand_r"), ("ik_hand_r", "hand_r"), ("ik_hand_l", "hand_l"),
             ("ik_foot_l", "foot_l"), ("ik_foot_r", "foot_r"))
    lower = {b.name.lower(): b.name for b in arm.data.bones}
    for ik, target in pairs:
        if ik not in lower or target not in lower:
            continue
        ik_bone, target_bone = arm.data.bones[lower[ik]], arm.data.bones[lower[target]]
        if (ik_bone.head_local - target_bone.head_local).length > 0.02:
            continue
        context.view_layer.update()
        arm.pose.bones[ik_bone.name].matrix = (arm.pose.bones[target_bone.name].matrix
                                               @ target_bone.matrix_local.inverted() @ ik_bone.matrix_local)


def _bake_skin(mesh, arm, matrices):
    """Apply linear blend skinning to vertices and every shape key."""
    me = mesh.data
    group_bone = {g.index: matrices[g.name] for g in mesh.vertex_groups if g.name in matrices}
    count = len(me.vertices)
    blend = np.zeros((count, 4, 4))
    total = np.zeros(count)
    for v in me.vertices:
        for g in v.groups:
            matrix = group_bone.get(g.group)
            if matrix is not None and g.weight > 0.0:
                blend[v.index] += matrix * g.weight
                total[v.index] += g.weight
    deformed = total > 1e-8
    blend[deformed] /= total[deformed, None, None]
    blend[~deformed] = np.eye(4)

    def apply(collection):
        co = np.empty(count * 3, dtype=np.float32)
        collection.foreach_get("co", co)
        co = co.reshape(count, 3)
        moved = np.einsum("nij,nj->ni", blend[:, :3, :3], co) + blend[:, :3, 3]
        collection.foreach_set("co", moved.astype(np.float32).ravel())

    if me.shape_keys:
        for key in me.shape_keys.key_blocks:
            apply(key.data)
    apply(me.vertices)
    me.update()


def convert_to_t_pose(context, arm, meshes, mapping):
    """Pose arms (and deviating legs) into the ADM reference pose and make it the new bind pose."""
    bone_of = {r: b for b, r in mapping.items()}
    arm.data.pose_position = "POSE"
    for side, sign in (("left", -1.0), ("right", 1.0)):
        chain = [("UpperArm", "LowerArm", Vector((sign, 0, 0))), ("LowerArm", "Hand", Vector((sign, 0, 0))),
                 ("UpperLeg", "LowerLeg", Vector((0, 0, -1))), ("LowerLeg", "Foot", Vector((0, 0, -1)))]
        for parent, child, direction in chain:
            a, b = bone_of.get(side + parent), bone_of.get(side + child)
            if not a or not b:
                continue
            vector = arm.data.bones[b].head_local - arm.data.bones[a].head_local
            if parent.endswith("Leg") and vector.angle(direction, 0.0) < math.radians(T_LIMIT):
                continue
            _pose_towards(context, arm, a, b, direction)
    _follow_ik_bones(context, arm)
    context.view_layer.update()
    matrices = {b.name: np.array(arm.pose.bones[b.name].matrix @ b.matrix_local.inverted()) for b in arm.data.bones}
    for mesh in meshes:
        _bake_skin(mesh, arm, matrices)
    _set_active(context, arm)
    bpy.ops.object.mode_set(mode="POSE")
    bpy.ops.pose.armature_apply(selected=False)
    bpy.ops.object.mode_set(mode="OBJECT")
    context.view_layer.update()


def _display_child(bone):
    preferred = {"pelvis": "spine_01", "hand_l": "middle_metacarpal_l", "hand_r": "middle_metacarpal_r",
                 "upperarm_l": "lowerarm_l", "upperarm_r": "lowerarm_r", "lowerarm_l": "hand_l",
                 "lowerarm_r": "hand_r", "thigh_l": "calf_l", "thigh_r": "calf_r", "calf_l": "foot_l",
                 "calf_r": "foot_r", "spine_05": "neck_01"}
    children = {c.name.lower(): c for c in bone.children}
    if preferred.get(bone.name.lower()) in children:
        return children[preferred[bone.name.lower()]]
    main = [c for n, c in children.items() if "twist" not in n and not n.startswith("ik_")]
    if not main:
        return None
    return max(main, key=lambda c: len(c.children_recursive))


def apply_display_orientation(context, arm, point_at_children=True):
    """Point visible bone tails at their children and store orthonormal joint frames for export.

    The original joint frames are preserved; Blender's float bone matrices can carry a tiny scale that
    ADM rejects on IK chains.
    """
    plan = {}
    for bone in arm.data.bones if point_at_children else ():
        child = _display_child(bone)
        if child is not None and (child.head_local - bone.head_local).length > 1e-3:
            plan[bone.name] = child.head_local.copy()
        elif bone.parent is not None:
            direction = bone.head_local - bone.parent.head_local
            if direction.length > 1e-3:
                length = min(max(direction.length * 0.5, 0.01), 0.1)
                plan[bone.name] = bone.head_local + direction.normalized() * length
    plan.pop(next((b.name for b in arm.data.bones if b.parent is None and b.name.lower() == "root"), ""), None)
    original = {}
    for bone in arm.data.bones:
        frame = bone.matrix_local @ cv.bone_frame_correction(bone)
        original[bone.name] = Matrix.LocRotScale(frame.translation, frame.to_quaternion(), None)
    _set_active(context, arm)
    bpy.ops.object.mode_set(mode="EDIT")
    for eb in arm.data.edit_bones:
        eb.use_connect = False
    for name, tail in plan.items():
        eb = arm.data.edit_bones[name]
        z = eb.z_axis.copy()
        eb.tail = tail
        eb.align_roll(z)
    bpy.ops.object.mode_set(mode="OBJECT")
    for bone in arm.data.bones:
        cv.set_bone_frame_correction(bone, bone.matrix_local.inverted_safe() @ original[bone.name])


def assign_profile(arm, mapping, settings, report):
    """Use humanoid.vrm1 when it validates, otherwise fall back to generic.v1."""
    sk = arm.data.adm
    reasons = []
    if settings.profile == "AUTO":
        table = rig.joint_table(arm)
        issues = SK.analyze_rig(SP.HUMANOID, table, [(b, r) for b, r in mapping.items()])
        reasons = [i.message for i in issues
                   if i.severity == SK.ERROR and rig_issue_blocks_semantic(SP.HUMANOID, i.code)]
        if not mapping:
            reasons = ["no humanoid bones recognised"]
    else:
        reasons = ["generic profile requested"]
    rig.apply_mapping(arm, mapping, overwrite=True)
    if reasons:
        sk.profile = SP.GENERIC
        report["warnings"].append(f"{arm.name}: using {SP.GENERIC}: {'; '.join(reasons[:3])}"
                                  + (f" (+{len(reasons) - 3} more)" if len(reasons) > 3 else ""))
    else:
        sk.profile = SP.HUMANOID
        rig.apply_normalized_corrections(arm)
        rig.add_chains_from_profile(arm, replace=True)
    sk.export_profile = True
    sk.write_rig_id = True
    return sk.profile_id


def _bone_parents(arm):
    return {b.name: b.parent.name if b.parent else "" for b in arm.data.bones}


def process_skeleton(context, arm, meshes, settings, report):
    names = [b.name for b in arm.data.bones]
    variant, mapping = _roles(names)
    info = {"armature": arm.name, "bones": len(names), "variant": variant or "OTHER",
            "mapped_roles": len(mapping), "parents": _bone_parents(arm)}
    limit = settings.weight_limit
    weights = {"over_limit": 0, "unweighted": 0, "changed": 0}
    for mesh in meshes:
        stats = rig.skin_stats(mesh, arm)
        deform = {g.index for g in mesh.vertex_groups if g.name in arm.data.bones}
        weights["over_limit"] += sum(1 for v in mesh.data.vertices
                                     if sum(1 for g in v.groups if g.group in deform and g.weight > 0) > limit)
        weights["unweighted"] += stats["unweighted"] if isinstance(stats, dict) else 0
        weights["changed"] += rig.limit_and_normalize_weights(mesh, arm, limit)
    info["weights"] = weights
    if weights["over_limit"]:
        report["warnings"].append(f"{arm.name}: {weights['over_limit']} vertices had more than {limit} "
                                  "influences; smallest weights removed and the rest normalized")
    if weights["unweighted"]:
        report["warnings"].append(f"{arm.name}: {weights['unweighted']} vertices have no bone weights")
    arm["adm_unreal_source_heads"] = json.dumps({n: list(v) for n, v in world_heads(arm).items()})
    angle = arm_angle(world_heads(arm), mapping)
    info["arm_angle"] = None if angle is None else round(angle, 1)
    info["pose"] = classify_pose(angle)
    converted = False
    if settings.pose == "TPOSE" and info["pose"] == "A" and mapping:
        convert_to_t_pose(context, arm, meshes, mapping)
        converted = True
        report["warnings"].append(f"{arm.name}: A-pose converted to the ADM T reference pose (new bind pose "
                                  "and rigId; rigidly skinned vertices are exact, blended joint areas can "
                                  "differ slightly when animated)")
    elif info["pose"] == "A" and mapping and settings.profile == "AUTO":
        report["warnings"].append(f"{arm.name}: A-pose kept (pose=KEEP); set pose=TPOSE to export humanoid.vrm1")
    info["converted_to_t"] = converted
    apply_display_orientation(context, arm, settings.display_bones)
    info["profile"] = assign_profile(arm, mapping, settings, report)
    info["roles"] = {b.name: b.adm.role for b in arm.data.bones if b.adm.role}
    return info


# --------------------------------------------------------------------------------------------------
# materials
# --------------------------------------------------------------------------------------------------
def texture_directories(path, settings):
    return [os.path.dirname(os.path.abspath(path))] + [os.path.abspath(d) for d in settings.texture_dirs]


def detect_textures(path, materials, settings):
    files = um.list_textures(texture_directories(path, settings), settings.texture_search_depth)
    stem = os.path.splitext(os.path.basename(path))[0]
    result = {}
    for material in materials:
        referenced = um.referenced_images(material, files)
        found = um.detect_material(material.name, stem, files, referenced, len(materials) == 1,
                                   settings.packed_layouts)
        override = settings.materials.get(material.name)
        if override is not None:
            maps = {k: v for k, v in found["maps"].items() if k not in override}
            layouts = dict(found["layouts"])
            for channel, value in override.items():
                if channel == "layouts":
                    layouts.update(value)
                elif channel not in um.CHANNELS:
                    raise IntakeError(f"unknown texture channel {channel!r} for material '{material.name}'")
                elif value:
                    if not os.path.isfile(value):
                        raise IntakeError(f"texture not found: {value}")
                    maps[channel] = os.path.abspath(value)
            found.update(maps=maps, layouts=layouts, ambiguous=[],
                         missing=[c for c in found["missing"] if c not in maps])
        result[material.name] = found
    return result


def build_materials(path, meshes, settings, report):
    materials = []
    for mesh in meshes:
        for slot in mesh.material_slots:
            if slot.material is not None and slot.material not in materials:
                materials.append(slot.material)
    detected = detect_textures(path, materials, settings)
    cache = um.new_cache()
    strict_problems = []
    for material in materials:
        found = detected[material.name]
        for text in found["ambiguous"]:
            report["warnings"].append(f"material '{material.name}': {text}")
            strict_problems.append(text)
        if not any(m.data.uv_layers for m in meshes if material.name in m.data.materials):
            report["warnings"].append(f"material '{material.name}': mesh has no UV map, textures are not used")
            um.drop_broken_images(material)
            continue
        if found["maps"]:
            um.build_material(material, found["maps"], found["layouts"],
                              directx=settings.normal_convention == "DIRECTX", cache=cache)
            if "BASE" in found["missing"]:
                report["warnings"].append(f"material '{material.name}': no base color texture")
        else:
            um.drop_broken_images(material)
            material.use_backface_culling = True
            report["warnings"].append(f"material '{material.name}': no matching textures, FBX values kept")
            strict_problems.append(f"no textures for material '{material.name}'")
    if settings.strict_textures and strict_problems:
        raise IntakeError("strict textures: " + "; ".join(strict_problems[:5]))
    return detected


# --------------------------------------------------------------------------------------------------
# model conversion
# --------------------------------------------------------------------------------------------------
class Asset:
    def __init__(self, path, root, arms, meshes, info):
        self.path, self.root, self.arms, self.meshes, self.info = path, root, arms, meshes, info


def _new_report(path):
    return {"source": path, "status": "OK", "warnings": [], "errors": [], "outputs": [], "skeletons": [],
            "materials": {}}


def convert_model(context, path, settings, report=None):
    """Import one FBX as an ADM model (inside an existing Transaction)."""
    report = report if report is not None else _new_report(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    settings = settings.for_asset(stem)
    objects = import_fbx(context, path)
    ignored = [o for o in objects if o.type in ("CAMERA", "LIGHT")]
    objects = [o for o in objects if o not in ignored]
    for obj in ignored:
        report["warnings"].append(f"ignored {obj.type.lower()} '{obj.name}'")
        bpy.data.objects.remove(obj)
    arms = [o for o in objects if o.type == "ARMATURE"]
    meshes = [o for o in objects if o.type == "MESH"]
    if not meshes:
        raise IntakeError("no mesh in file (animation-only FBX files are processed as animations)")
    for arm in arms:
        arm.data.pose_position = "REST"
    context.view_layer.update()
    rotation = Matrix.Identity(4)
    mirrored = None
    if arms:
        heads = {n: v for arm in arms for n, v in world_heads(arm).items()}
        parents = {n: p for arm in arms for n, p in _bone_parents(arm).items()}
        mirrored = detect_mirrored(heads, parents, _roles(list(heads))[1])
    if settings.facing == "ROTATE_180" or (settings.facing == "AUTO" and mirrored):
        rotation = Matrix.Rotation(math.pi, 4, "Z")
    report["rotated_180"] = rotation != Matrix.Identity(4)
    normalize_transforms(context, objects, rotation)
    for arm in arms:
        arm.data.pose_position = "POSE"
        for pb in arm.pose.bones:
            pb.matrix_basis = Matrix.Identity(4)
    context.view_layer.update()

    root = bpy.data.objects.new(stem, None)
    root.adm.adm_type = "MODEL"
    context.scene.collection.objects.link(root)
    for obj in objects:
        if obj.parent is None:
            obj.parent = root
    context.view_layer.update()
    for obj in meshes:
        if obj.name.upper().startswith(("UCX_", "UBX_", "UCP_", "USP_")):
            obj.adm.export_exclude = True
            report["warnings"].append(f"Unreal collision mesh '{obj.name}' excluded from the render model")

    for arm in arms:
        skinned = [m for m in meshes if _skinned(m, arm)]
        report["skeletons"].append(process_skeleton(context, arm, skinned, settings, report))
    report["materials"] = build_materials(path, meshes, settings, report)
    heights = [(m.matrix_world @ Vector(c)).z for m in meshes for c in m.bound_box]
    report["height_m"] = round(max(heights) - min(heights), 3) if heights else 0.0
    return Asset(path, root, arms, meshes, report)


def export_options(settings):
    return ExportOptions(image_format=settings.image_format, chunk_codec=settings.chunk_codec)


def export_converted(context, asset, filepath, settings, write=True):
    """Export (or, with write=False, only validate) a converted asset."""
    options = export_options(settings)
    if write:
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        exporter, report = export_model(context, filepath, asset.root, options)
        asset.info["outputs"].append(filepath)
    else:
        exporter = ModelExporter(context, asset.root, options)
        _data, report = exporter.export()
    asset.info["warnings"] += [w for w in exporter.warnings if w not in asset.info["warnings"]]
    asset.info["validation_warnings"] = len(report.warnings) if report else 0
    for skeleton, arm in zip(asset.info["skeletons"], asset.arms):
        skeleton["rig_id"] = compute_rig_id(context, arm)
    return exporter


# --------------------------------------------------------------------------------------------------
# animations
# --------------------------------------------------------------------------------------------------
def rig_compatibility(anim_parents, rig_parents):
    """Share of animation bones found in the rig with the same parent."""
    if not anim_parents:
        return 0.0
    ok = sum(1 for n, p in anim_parents.items() if n in rig_parents and rig_parents[n] == p)
    return ok / len(anim_parents)


def _similarity(source, target):
    """Best rotation + uniform scale + translation mapping source points onto target (Umeyama)."""
    a, b = np.array(source), np.array(target)
    ma, mb = a.mean(axis=0), b.mean(axis=0)
    a0, b0 = a - ma, b - mb
    u, s, vt = np.linalg.svd(b0.T @ a0 / len(a))
    d = np.eye(3)
    d[2, 2] = np.sign(np.linalg.det(u @ vt)) or 1.0
    rotation = u @ d @ vt
    scale = float(np.trace(np.diag(s) @ d) / max((a0 ** 2).sum() / len(a), 1e-12))
    translation = mb - scale * rotation @ ma
    m = np.eye(4)
    m[:3, :3] = scale * rotation
    m[:3, 3] = translation
    residual = float(np.sqrt((((scale * (rotation @ a.T)).T + translation - b) ** 2).sum(axis=1).mean()))
    return Matrix(m.tolist()), scale, Matrix(rotation.tolist()), residual


def _curves(action, slot, path, count, frames, values):
    layer = action.layers[0] if action.layers else action.layers.new("Layer")
    strip = layer.strips[0] if layer.strips else layer.strips.new(type="KEYFRAME")
    bag = strip.channelbag(slot, ensure=True)
    for index in range(count):
        curve = bag.fcurves.new(path, index=index)
        curve.keyframe_points.add(len(frames))
        co = np.empty(len(frames) * 2, dtype=np.float32)
        co[0::2] = frames
        co[1::2] = values[:, index]
        curve.keyframe_points.foreach_set("co", co)
        for point in curve.keyframe_points:
            point.interpolation = "LINEAR"
        curve.update()


def bake_animation(context, arm, path, clip_name, settings):
    """Retarget an FBX animation onto a converted rig of the same skeleton.

    Bone world transforms are matched frame by frame, which preserves the deformation even when the
    rig was rotated, rescaled or converted to the T reference pose.
    """
    with Transaction(context):
        objects = import_fbx(context, path)
        sources = [o for o in objects if o.type == "ARMATURE" and o.animation_data and o.animation_data.action]
        if not sources:
            raise IntakeError("no armature animation in file")
        src = sources[0]
        source_action = src.animation_data.action
        fps = context.scene.render.fps / context.scene.render.fps_base
        start, end = (int(math.floor(source_action.frame_range[0])), int(math.ceil(source_action.frame_range[1])))
        target_parents = _bone_parents(arm)
        compatibility = rig_compatibility(_bone_parents(src), target_parents)
        if compatibility < 0.95:
            raise IntakeError(f"skeleton incompatible with rig '{arm.name}' ({compatibility:.0%} of bones match)")
        stored = json.loads(arm["adm_unreal_source_heads"])
        common = [n for n in stored if n in src.data.bones]
        context.view_layer.update()
        src_rest = {b.name: src.matrix_world @ b.matrix_local for b in src.data.bones}
        align, scale, rotation, residual = _similarity([src_rest[n].translation for n in common],
                                                       [stored[n] for n in common])
        rest_scale = {n: m.to_scale() for n, m in src_rest.items()}
        order = sorted(arm.data.bones, key=lambda b: len(b.parent_recursive))
        rest = {b.name: b.matrix_local.copy() for b in arm.data.bones}
        correction = {b.name: cv.bone_frame_correction(b).inverted_safe() for b in arm.data.bones}
        root_name = next((b.name for b in order if b.parent is None and b.name in src.data.bones), None)
        frames = list(range(start, end + 1))
        worlds = []
        for frame in frames:
            context.scene.frame_set(frame)
            worlds.append({pb.name: src.matrix_world @ pb.matrix for pb in src.pose.bones})
        travel = 0.0
        offsets = [Vector()] * len(frames)
        if root_name:
            points = [(align @ w[root_name].translation) for w in worlds]
            travel = max(math.hypot(p.x - points[0].x, p.y - points[0].y) for p in points)
        mode = settings.root_motion
        if mode == "AUTO":
            mode = "EXTRACT" if travel > ROOT_MOTION_THRESHOLD else "IN_PLACE"
        if mode == "IN_PLACE" and root_name:
            offsets = [Vector((p.x - points[0].x, p.y - points[0].y, 0.0)) for p in points]
        samples = {b.name: {"location": [], "rotation_quaternion": [], "scale": []} for b in order}
        previous = {}
        for world, offset in zip(worlds, offsets):
            posed = {}
            for bone in order:
                name = bone.name
                source = world.get(name)
                if source is None:
                    parent = posed[bone.parent.name] @ rest[bone.parent.name].inverted() if bone.parent \
                        else Matrix.Identity(4)
                    posed[name] = parent @ rest[name]
                    basis = Matrix.Identity(4)
                else:
                    location = align @ source.translation - offset
                    quat = (rotation @ source.to_3x3().normalized()).to_quaternion()
                    ratio = Vector([source.to_scale()[i] / rest_scale[name][i] for i in range(3)])
                    joint = Matrix.LocRotScale(location, quat, ratio)
                    posed[name] = joint @ correction[name]
                    if bone.parent:
                        pn = bone.parent.name
                        space = posed[pn] @ rest[pn].inverted() @ rest[name]
                    else:
                        space = rest[name]
                    basis = space.inverted_safe() @ posed[name]
                loc, q, sca = basis.decompose()
                if name in previous and previous[name].dot(q) < 0:
                    q.negate()
                previous[name] = q
                samples[name]["location"].append(loc)
                samples[name]["rotation_quaternion"].append(q)
                samples[name]["scale"].append(sca)

    action = bpy.data.actions.new(clip_name)
    slot = action.slots.new(id_type="OBJECT", name=arm.name)
    keys = np.arange(1, len(frames) + 1, dtype=np.float32)
    for bone in order:
        pb = arm.pose.bones[bone.name]
        pb.rotation_mode = "QUATERNION"
        base = f'pose.bones["{bpy.utils.escape_identifier(bone.name)}"].'
        for attr, count in (("location", 3), ("rotation_quaternion", 4), ("scale", 3)):
            _curves(action, slot, base + attr, count, keys, np.array([list(v) for v in samples[bone.name][attr]]))
    info = {"source": path, "frames": len(frames), "fps": fps, "root_travel_m": round(travel, 3),
            "root_motion": mode, "root_bone": root_name or "", "compatibility": round(compatibility, 3),
            "alignment_error_m": round(residual, 4)}
    return action, info


def _binding_list(settings, profile):
    if settings.binding == "AUTO":
        return ["EXACT"] + (["SEMANTIC"] if profile == SP.HUMANOID else [])
    if settings.binding == "BOTH":
        return ["EXACT", "SEMANTIC"]
    return [settings.binding]


def export_animation_library(context, asset, clips, directory, stem, settings, write=True):
    """clips: [(clip_id, action, info)] -> written (or validated) .adm_anim paths."""
    arm = asset.arms[0]
    profile = arm.data.adm.profile_id
    outputs = []
    for binding in _binding_list(settings, profile):
        if binding == "SEMANTIC" and profile != SP.HUMANOID:
            asset.info["warnings"].append("semantic animation library skipped: rig is not humanoid.vrm1")
            continue
        libraries = context.scene.adm_anim.libraries
        lib = libraries.add()
        try:
            suffix = "_semantic" if binding == "SEMANTIC" else ""
            lib.lib_id = f"unreal@{rules.slug(stem)}{suffix}"
            lib.title = f"{stem} animations" + (" (semantic)" if suffix else "")
            lib.description = (f"Animations converted from Unreal FBX for {stem}; "
                               f"{binding.lower()} binding.")
            lib.language = settings.language
            lib.armature = arm
            lib.binding = binding
            if binding == "SEMANTIC":
                lib.root_motion_from_hips = any(i["root_motion"] == "EXTRACT" for _c, _a, i in clips)
            for clip_id, action, info in clips:
                clip = lib.clips.add()
                clip.clip_id = clip_id
                clip.title = clip_id.replace("_", " ").title()
                clip.description = f"Imported from {os.path.basename(info['source'])}."
                clip.language = settings.language
                clip.action = action
                clip.use_action_range = True
                clip.fps = info["fps"]
                mode = info["root_motion"]
                if mode == "EXTRACT" and binding == "EXACT":
                    # ADM v1 extracts root motion only for SEMANTIC humanoids; keep the travel on the bone.
                    mode = "IGNORE"
                clip.root_motion = mode
                clip.root_bone = info["root_bone"]
                lowered = clip_id.lower()
                clip.loop = "REPEAT" if any(w in lowered for w in ("idle", "walk", "run", "loop")) else "ONCE"
            exporter = AnimExporter(context, lib)
            exporter.opts.chunk_codec = settings.chunk_codec
            data, _report = exporter.export()
            asset.info["warnings"] += [w for w in exporter.warnings if w not in asset.info["warnings"]]
            if write:
                path = os.path.join(directory, f"{stem}{suffix}.adm_anim")
                temporary = path + ".tmp"
                with open(temporary, "wb") as fh:
                    fh.write(data)
                os.replace(temporary, path)
                outputs.append(path)
        finally:
            libraries.remove(len(libraries) - 1)
    return outputs


# --------------------------------------------------------------------------------------------------
# batch
# --------------------------------------------------------------------------------------------------
def analyze_file(context, path, settings):
    """Inspect one FBX without changing the file: kind, skeleton, materials and texture matches."""
    stem = os.path.splitext(os.path.basename(path))[0]
    settings = settings.for_asset(stem)
    with IsolatedNames(), Transaction(context):
        objects = import_fbx(context, path)
        arms = [o for o in objects if o.type == "ARMATURE"]
        meshes = [o for o in objects if o.type == "MESH"]
        actions = any(o.animation_data and o.animation_data.action for o in objects)
        kind = "MODEL" if meshes else "ANIMATION" if arms and actions else "EMPTY"
        info = {"path": path, "stem": stem, "kind": kind, "animated": actions, "skeletons": [], "materials": {}}
        for arm in arms:
            parents = _bone_parents(arm)
            names = list(parents)
            variant, mapping = _roles(names)
            heads = world_heads(arm)
            angle = arm_angle(heads, mapping)
            info["skeletons"].append({
                "armature": arm.name, "bones": len(names), "variant": variant or "OTHER",
                "mapped_roles": len(mapping), "parents": parents, "roles": mapping,
                "mirrored": detect_mirrored(heads, parents, mapping),
                "arm_angle": None if angle is None else round(angle, 1), "pose": classify_pose(angle)})
        if meshes:
            materials = []
            for mesh in meshes:
                for slot in mesh.material_slots:
                    if slot.material and slot.material not in materials:
                        materials.append(slot.material)
            info["materials"] = detect_textures(path, materials, settings)
    return info


def _output_dir(output_dir, path, root):
    relative = os.path.relpath(os.path.dirname(path), root)
    return os.path.normpath(os.path.join(output_dir, "" if relative == "." else relative))


def assign_animations(models, animations, settings, report):
    """Map animation analyses to model analyses: {model path: [(anim info, clip id)]}."""
    assigned = {}
    stems = [m["stem"] for m in models]
    for anim in animations:
        anim_parents = anim["skeletons"][0]["parents"] if anim["skeletons"] else {}
        compatible = [m for m in models if m["skeletons"]
                      and rig_compatibility(anim_parents, m["skeletons"][0]["parents"]) >= 0.95]
        wanted = settings.for_asset(anim["stem"]).anim_target
        model_stem, clip = rules.match_animation(anim["stem"], [wanted] if wanted else stems)
        target = next((m for m in compatible if m["stem"] == (wanted or model_stem)), None)
        if target is None and not wanted and len(compatible) == 1:
            target = compatible[0]
            clip = rules.strip_prefix(anim["stem"])
        if target is None:
            reason = ("no compatible skeleton in this batch" if not compatible else
                      f"ambiguous: {len(compatible)} compatible rigs "
                      f"({', '.join(m['stem'] for m in compatible[:4])}...); set overrides anim_target")
            report["unassigned_animations"].append({"source": anim["path"], "reason": reason})
            continue
        entries = assigned.setdefault(target["path"], [])
        clip_id = base = rules.slug(clip, "clip")
        taken = {c for _a, c in entries}
        index = 2
        while clip_id in taken:
            clip_id, index = f"{base}_{index}", index + 1
        entries.append((anim, clip_id))
    return assigned


def _describe(exc):
    report = getattr(exc, "report", None)
    details = [str(e) for e in getattr(report, "errors", [])[:5]]
    return f"{exc}: {'; '.join(details)}" if details else str(exc).strip()


def process_model(context, info, clips, directory, settings, write=True):
    """Convert, export and (optionally) build the animation library for one model; rolls back after."""
    path, stem = info["path"], info["stem"]
    asset_settings = settings.for_asset(stem)
    report = _new_report(path)
    target = os.path.join(directory, stem + ".adm")
    if write and not asset_settings.overwrite and os.path.exists(target):
        report["status"] = "SKIPPED"
        report["warnings"].append("output exists and overwrite is disabled")
        return report
    try:
        with IsolatedNames(), Transaction(context):
            asset = convert_model(context, path, settings, report)
            export_converted(context, asset, target, asset_settings, write=write)
            if clips and asset_settings.animations:
                if not asset.arms:
                    raise IntakeError("animations assigned to a model without a skeleton")
                baked = []
                for anim, clip_id in clips:
                    anim_settings = settings.for_asset(anim["stem"])
                    try:
                        action, anim_info = bake_animation(context, asset.arms[0], anim["path"], clip_id,
                                                           anim_settings)
                    except IntakeError as exc:
                        report["errors"].append(f"{os.path.basename(anim['path'])}: {exc}")
                        continue
                    baked.append((clip_id, action, anim_info))
                report["animations"] = [dict(i, clip_id=c) for c, _a, i in baked]
                if baked:
                    try:
                        report["outputs"] += export_animation_library(context, asset, baked, directory, stem,
                                                                      asset_settings, write=write)
                    except (IntakeError, ExportError, ValueError) as exc:
                        report["errors"].append(f"animation library: {_describe(exc)}")
    except Exception as exc:
        report["status"] = "FAILED"
        report["errors"].append(f"{type(exc).__name__}: {_describe(exc)}")
        if not isinstance(exc, (IntakeError, ExportError, ValueError)):
            report["traceback"] = traceback.format_exc()
    if report["errors"] and report["status"] == "OK":
        report["status"] = "PARTIAL"
    return report


def run_batch(context, inputs, output_dir, settings, write=True, progress=None, files=None):
    """Convert every FBX in ``inputs`` (or the [(path, root)] ``files``); returns a JSON-serialisable report
    that is also written to the output directory."""
    output_dir = os.path.abspath(output_dir)
    files = discover_fbx(inputs) if files is None else files
    if not files:
        raise IntakeError("no FBX files found")
    report = {"settings": settings.as_dict(), "dry_run": not write, "assets": [], "unassigned_animations": []}
    roots = dict(files)
    analyses = []
    for index, (path, _root) in enumerate(files):
        if progress:
            progress(index, len(files) * 2, f"Analyzing {os.path.basename(path)}")
        try:
            analyses.append(analyze_file(context, path, settings))
        except Exception as exc:
            failed = _new_report(path)
            failed.update(status="FAILED", errors=[f"{type(exc).__name__}: {exc}"])
            report["assets"].append(failed)
    models = [a for a in analyses if a["kind"] == "MODEL"]
    animations = [a for a in analyses if a["kind"] == "ANIMATION" or (a["kind"] == "MODEL" and a["animated"])]
    for info in analyses:
        if info["kind"] == "EMPTY":
            failed = _new_report(info["path"])
            failed.update(status="FAILED", errors=["no mesh and no animation in file"])
            report["assets"].append(failed)
    assigned = assign_animations(models, animations, settings, report) if settings.animations else {}
    for index, info in enumerate(models):
        if progress:
            progress(len(files) + index, len(files) + len(models), f"Converting {info['stem']}")
        directory = _output_dir(output_dir, info["path"], roots[info["path"]])
        report["assets"].append(process_model(context, info, assigned.get(info["path"], []), directory,
                                              settings, write=write))
    counts = {}
    for asset in report["assets"]:
        counts[asset["status"]] = counts.get(asset["status"], 0) + 1
    report["summary"] = counts
    if write:
        os.makedirs(output_dir, exist_ok=True)
        with open(os.path.join(output_dir, REPORT_NAME), "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, default=_json_default)
    return report


def _json_default(value):
    if isinstance(value, (set, tuple)):
        return list(value)
    return str(value)


def report_failed(report):
    return any(a["status"] in ("FAILED", "PARTIAL") for a in report["assets"]) \
        or bool(report["unassigned_animations"])
