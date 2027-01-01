"""Model intake (FBX, glTF, OBJ, STL, PLY, USD) -> ADM: import, normalize, map, texture, retarget, export.

Every asset is processed inside a :class:`Transaction`, so a failed (or analysis-only) import leaves the
Blender file unchanged. Source files are only read; outputs are .adm / .adm_anim / JSON reports.
"""

import json
import math
import os
import re
import traceback
from collections import namedtuple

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
HUMAN_HEIGHT = (0.3, 6.0)  # plausible humanoid heights; other sizes are treated as a unit mistake

# preferred first when one folder holds the same model in several formats
FORMATS = {"FBX": (".fbx",), "GLTF": (".glb", ".gltf"), "USD": (".usdc", ".usdz", ".usd", ".usda"),
           "OBJ": (".obj",), "PLY": (".ply",), "STL": (".stl",)}
_FORMAT_OF = {ext: name for name, extensions in FORMATS.items() for ext in extensions}
UNITLESS = ("OBJ", "PLY", "STL")

DEFAULTS = {
    "pose": "KEEP",  # KEEP | TPOSE
    "facing": "AUTO",  # AUTO | KEEP | ROTATE_180
    "profile": "AUTO",  # AUTO (humanoid.vrm1 when valid) | GENERIC
    "scale": 0.0,  # extra size factor; 0 = automatic correction of unit mistakes
    "normal_convention": "AUTO",  # AUTO (file name, image content, format) | DIRECTX | OPENGL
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
    "auto_target": False,  # pick a rig for animations that fit several models
    "root_motion": "AUTO",  # AUTO | EXTRACT | IN_PLACE | IGNORE
    "language": "en",
    "overwrite": True,
    "overrides": {},  # file path or stem -> any of the settings above, plus "materials" and "anim_target"
}
_CHOICES = {
    "pose": ("KEEP", "TPOSE"), "facing": ("AUTO", "KEEP", "ROTATE_180"), "profile": ("AUTO", "GENERIC"),
    "normal_convention": ("AUTO", "DIRECTX", "OPENGL"), "binding": ("AUTO", "EXACT", "SEMANTIC", "BOTH"),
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
                    raise IntakeError(f"unknown import setting {key!r}")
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

    def for_asset(self, path):
        override = self.overrides.get(path) or self.overrides.get(os.path.splitext(os.path.basename(path))[0])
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
                "node_groups", "collections", "cameras", "lights", "curves", "worlds")


class Transaction:
    """Removes every datablock created inside the block unless :meth:`keep` was called."""

    def __init__(self, context):
        self.context = context
        self.kept = False

    def __enter__(self):
        self.before = {name: {i.as_pointer() for i in getattr(bpy.data, name)} for name in _COLLECTIONS}
        scene = self.context.scene
        self.world = scene.world
        self.frame = (scene.frame_start, scene.frame_end, scene.frame_current, scene.render.fps,
                      scene.render.fps_base)
        return self

    def keep(self):
        self.kept = True

    def created(self, name):
        return [i for i in getattr(bpy.data, name) if i.as_pointer() not in self.before[name]]

    def __exit__(self, exc_type, exc, tb):
        if self.context.object is not None and self.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        scene = self.context.scene
        (scene.frame_start, scene.frame_end, scene.frame_current, scene.render.fps,
         scene.render.fps_base) = self.frame
        scene.world = self.world
        if not self.kept:
            ids = [i for name in _COLLECTIONS for i in self.created(name)]
            if ids:
                bpy.data.batch_remove(ids)
        return False


class IsolatedNames:
    """Temporarily rename existing datablocks so imported names stay exactly as in the file."""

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
Discovery = namedtuple("Discovery", "files duplicates others")


def file_format(path):
    return _FORMAT_OF.get(os.path.splitext(path)[1].lower())


def discover(inputs, formats=None):
    """Find model files in files and (recursive) directories.

    ``files`` is [(path, input root)]. ``duplicates`` are [(skipped, used instead)] copies of one model in
    another format; ``others`` are files of the inputs that cannot be read. ``formats`` limits directories.
    """
    formats = tuple(formats or FORMATS)
    candidates, others, seen = [], [], set()
    for item in inputs:
        item = os.path.abspath(item)
        if os.path.isdir(item):
            root = item
            paths = [os.path.join(d, n) for d, _s, names in os.walk(item) for n in names]
            others += sorted(p for p in paths if file_format(p) is None)
            paths = [p for p in paths if file_format(p) in formats]
        elif os.path.isfile(item):
            root, paths = os.path.dirname(item), [item]
            if file_format(item) is None:
                others.append(item)
                continue
        else:
            raise IntakeError(f"file or folder not found: {item}")
        for path in sorted(paths):
            key = os.path.normcase(path)
            if key not in seen:
                seen.add(key)
                candidates.append((path, root))
    order = [ext for extensions in FORMATS.values() for ext in extensions]
    best = {}
    for path, _root in candidates:
        key = os.path.normcase(os.path.splitext(path)[0])
        rank = order.index(os.path.splitext(path)[1].lower())
        if key not in best or rank < best[key][0]:
            best[key] = (rank, path)
    files, duplicates = [], []
    for path, root in candidates:
        used = best[os.path.normcase(os.path.splitext(path)[0])][1]
        if used == path:
            files.append((path, root))
        else:
            duplicates.append((path, used))
    return Discovery(files, duplicates, others)


def import_file(context, path):
    """Import one model file with the matching Blender importer; returns the new objects."""
    if context.object is not None and context.object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    kind = file_format(path)
    if kind is None:
        raise IntakeError(f"unsupported file type: {os.path.basename(path)}")
    before = {o.as_pointer() for o in bpy.data.objects}
    try:
        if kind == "FBX":
            result = bpy.ops.import_scene.fbx(filepath=path, use_anim=True, ignore_leaf_bones=False,
                                              automatic_bone_orientation=False)
        elif kind == "GLTF":
            result = bpy.ops.import_scene.gltf(filepath=path, bone_heuristic="BLENDER", disable_bone_shape=True)
        elif kind == "USD":
            result = bpy.ops.wm.usd_import(filepath=path, import_cameras=False, import_lights=False,
                                           create_world_material=False, validate_meshes=True)
        elif kind == "OBJ":
            result = bpy.ops.wm.obj_import(filepath=path)
        elif kind == "PLY":
            result = bpy.ops.wm.ply_import(filepath=path)
        else:
            result = bpy.ops.wm.stl_import(filepath=path)
    except RuntimeError as exc:
        raise IntakeError(f"cannot read {kind} file: {str(exc).strip()}") from exc
    if "FINISHED" not in result:
        raise IntakeError(f"cannot read {kind} file")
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


def dimensions(meshes):
    """World-space bounding box size of mesh objects."""
    points = [m.matrix_world @ Vector(c) for m in meshes for c in m.bound_box]
    if not points:
        return Vector()
    return Vector([max(p[i] for p in points) - min(p[i] for p in points) for i in range(3)])


def size_correction(path, size, mapped_roles):
    """Factor that repairs an obvious unit mistake, otherwise 1."""
    if max(size) <= 0.0:
        return 1.0
    if mapped_roles >= 12:
        height = max(size)
        if not HUMAN_HEIGHT[0] <= height <= HUMAN_HEIGHT[1]:
            for factor in (0.01, 100.0, 0.001, 1000.0, 0.0254, 39.37):
                if 1.2 <= height * factor <= 2.6:
                    return factor
    elif file_format(path) in UNITLESS and max(size) > 100.0:
        return 0.01
    return 1.0


def normalize_transforms(context, objects, rotation):
    """Bake unit/axis/facing transforms of the file into the data; objects end with unit scale."""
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
    if bone.name.lower().startswith("ik_"):
        return None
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
        if point_at_children and eb.parent is not None and eb.name not in plan:
            eb.length = min(eb.length, 0.1)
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


def nearby_texture_directories(path):
    """Folders named like texture folders next to the model's folder and one level above."""
    found, folder = [], os.path.dirname(os.path.abspath(path))
    for _level in range(2):
        folder, previous = os.path.dirname(folder), folder
        if folder == previous:
            break
        try:
            with os.scandir(folder) as entries:
                found += sorted(e.path for e in entries if e.is_dir() and e.name.lower() in rules.TEXTURE_FOLDERS)
        except OSError:
            break
    return found


def resolve_normal(path, found, settings):
    """Resolved convention of a detected normal map: {"convention", "certain"}."""
    if settings.normal_convention != "AUTO":
        return {"convention": settings.normal_convention, "certain": True}
    default = "DIRECTX" if file_format(path) == "FBX" else "OPENGL"
    convention, certain = um.normal_convention(found["maps"]["NORMAL"], found["maps"].get("BASE"), default)
    return {"convention": convention, "certain": certain}


def detect_textures(path, materials, settings):
    files = um.list_textures(texture_directories(path, settings), settings.texture_search_depth)
    nearby = None
    stem = os.path.splitext(os.path.basename(path))[0]
    result = {}
    for material in materials:
        embedded = bool(um.working_images(material))
        if embedded and file_format(path) != "FBX":
            found = {"set": None, "maps": {}, "layouts": {}, "ambiguous": [], "missing": []}
        else:
            args = (len(materials) == 1, settings.packed_layouts)
            found = um.detect_material(material.name, stem, files, um.referenced_images(material, files), *args)
            if not found["maps"] and not found["ambiguous"] and not embedded:
                if nearby is None:
                    nearby = um.list_textures(nearby_texture_directories(path), 2)
                if nearby:
                    found = um.detect_material(material.name, stem, nearby,
                                               um.referenced_images(material, nearby), *args)
            if embedded and not found["maps"]:
                found["missing"] = []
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
        found["embedded"] = embedded and not found["maps"]
        if "NORMAL" in found["maps"]:
            found["normal"] = resolve_normal(path, found, settings)
        result[material.name] = found
    return result


def mesh_materials(path, meshes):
    """(used materials, whether the file had any); textured meshes without one get a material to fill."""
    materials = list(dict.fromkeys(s.material for m in meshes for s in m.material_slots if s.material))
    if materials or not any(m.data.uv_layers for m in meshes):
        return materials, bool(materials)
    material = bpy.data.materials.new(os.path.splitext(os.path.basename(path))[0])
    material.use_nodes = True
    for mesh in meshes:
        mesh.data.materials.clear()
        mesh.data.materials.append(material)
    return [material], False


def build_materials(path, meshes, settings, report):
    materials, _had_materials = mesh_materials(path, meshes)
    detected = detect_textures(path, materials, settings)
    cache = um.new_cache()
    strict_problems = []
    for material in materials:
        found = detected[material.name]
        for text in found["ambiguous"]:
            report["warnings"].append(f"material '{material.name}': {text}")
            strict_problems.append(text)
        if not any(m.data.uv_layers for m in meshes if material.name in m.data.materials):
            if found["maps"] or found["embedded"]:
                report["warnings"].append(f"material '{material.name}': mesh has no UV map, textures are not used")
                for node in [n for n in material.node_tree.nodes if n.type == "TEX_IMAGE"]:
                    material.node_tree.nodes.remove(node)
            um.drop_broken_images(material)
            continue
        if found["maps"]:
            um.build_material(material, found["maps"], found["layouts"],
                              directx=found.get("normal", {}).get("convention") == "DIRECTX", cache=cache)
            if "BASE" in found["missing"]:
                report["warnings"].append(f"material '{material.name}': no base color texture")
        elif found["embedded"]:
            um.drop_broken_images(material)
        else:
            um.drop_broken_images(material)
            material.use_backface_culling = True
            report["warnings"].append(f"material '{material.name}': no matching textures, file values kept")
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
    """Import one file as an ADM model (inside an existing Transaction)."""
    report = report if report is not None else _new_report(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    settings = settings.for_asset(path)
    actions = {a.as_pointer() for a in bpy.data.actions}
    objects = import_file(context, path)
    ignored = [o for o in objects if o.type not in ("ARMATURE", "MESH", "EMPTY")]
    objects = [o for o in objects if o not in ignored]
    for obj in ignored:
        report["warnings"].append(f"ignored {obj.type.lower()} '{obj.name}'")
        bpy.data.objects.remove(obj)
    arms = [o for o in objects if o.type == "ARMATURE"]
    meshes = [o for o in objects if o.type == "MESH"]
    if not meshes:
        raise IntakeError("no mesh in file (animation-only files are processed as animations)")
    for arm in arms:
        arm.data.pose_position = "REST"
    context.view_layer.update()
    rotation = Matrix.Identity(4)
    mirrored, mapping = None, {}
    if arms:
        heads = {n: v for arm in arms for n, v in world_heads(arm).items()}
        parents = {n: p for arm in arms for n, p in _bone_parents(arm).items()}
        mapping = _roles(list(heads))[1]
        mirrored = detect_mirrored(heads, parents, mapping)
    if settings.facing == "ROTATE_180" or (settings.facing == "AUTO" and mirrored):
        rotation = Matrix.Rotation(math.pi, 4, "Z")
    report["rotated_180"] = rotation != Matrix.Identity(4)
    report["scale"] = settings.scale or size_correction(path, dimensions(meshes), len(mapping))
    correction = Matrix.Scale(report["scale"], 4) @ rotation
    for arm in arms:
        arm["adm_unreal_import_matrix"] = [v for row in correction for v in row]
    normalize_transforms(context, objects, correction)
    # Clips are baked from the file again; leftovers would also change the names of those actions.
    bpy.data.batch_remove([a for a in bpy.data.actions if a.as_pointer() not in actions])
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
    report["size_m"] = [round(v, 3) for v in dimensions(meshes)]
    report["height_m"] = report["size_m"][2]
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


def armature_takes(arm, actions):
    """[(action, slot)] of the imported actions that animate bones of an armature."""
    bones = {f'pose.bones["{bpy.utils.escape_identifier(b.name)}"]' for b in arm.data.bones}
    data = arm.animation_data
    current = (data.action, data.action_slot) if data and data.action and data.action_slot else None
    found = []
    for action in actions:
        slots = [s for s in action.slots for layer in action.layers for strip in layer.strips
                 for bag in strip.channelbags
                 if bag.slot == s and any(c.data_path.rpartition(".")[0] in bones for c in bag.fcurves)]
        if slots:
            own = [s for s in slots if current and current == (action, s)] \
                or [s for s in slots if s.name_display == arm.name] or slots
            found.append((action, own[0]))
    return found


def _take_key(action_name):
    """Action name without the armature name, which Blender may make unique ('Armature.001|Walk|Base')."""
    return re.sub(r"\.\d{3}$", "", action_name.partition("|")[2] or action_name)


def _alignment(arm, src_rest, stored, common):
    """Transform of the animation file's space onto the converted rig: (matrix, scale, rotation, residual)."""
    target = np.array([stored[n] for n in common])
    spread = np.linalg.svd(target - target.mean(axis=0), compute_uv=False) if len(common) > 2 else (0.0, 0.0)
    if len(spread) > 1 and spread[1] > 1e-3 * max(spread[0], 1e-9):
        return _similarity([src_rest[n].translation for n in common], [stored[n] for n in common])
    # Too few joints to fit a transform: assume the animation uses the model's units and axes.
    values = list(arm["adm_unreal_import_matrix"])
    matrix = Matrix([values[i:i + 4] for i in range(0, 16, 4)])
    residual = max(((matrix @ src_rest[n].translation) - Vector(stored[n])).length for n in common)
    return matrix, matrix.to_scale()[0], matrix.to_3x3().normalized(), residual


def bake_animation(context, arm, path, clip_name, settings, take=None):
    """Retarget an animation file onto a converted rig of the same skeleton.

    Bone world transforms are matched frame by frame, which preserves the deformation even when the
    rig was rotated, rescaled or converted to the T reference pose. ``take`` names one of several
    animations in the file.
    """
    with Transaction(context) as transaction:
        objects = import_file(context, path)
        actions = transaction.created("actions")
        sources = [(rig_compatibility(_bone_parents(o), _bone_parents(arm)), o, t) for o in objects
                   if o.type == "ARMATURE" for t in [armature_takes(o, actions)] if t]
        if not sources:
            raise IntakeError("no armature animation in file")
        _match, src, takes = max(sources, key=lambda item: item[0])
        source_action, source_slot = next((t for t in takes if take and _take_key(t[0].name) == _take_key(take)),
                                          takes[0])
        for track in list(src.animation_data.nla_tracks):
            src.animation_data.nla_tracks.remove(track)
        src.animation_data.action = source_action
        src.animation_data.action_slot = source_slot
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
        align, _scale, rotation, residual = _alignment(arm, src_rest, stored, common)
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


def _is_loop(clip_id):
    return any(w in clip_id.lower() for w in ("idle", "walk", "run", "loop"))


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
            lib.description = (f"Animations converted for {stem}; "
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
                clip.loop = "REPEAT" if _is_loop(clip_id) else "ONCE"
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
    """Inspect one file without changing the scene: kind, size, skeleton, takes, materials and textures."""
    stem = os.path.splitext(os.path.basename(path))[0]
    settings = settings.for_asset(path)
    with IsolatedNames(), Transaction(context) as transaction:
        objects = import_file(context, path)
        arms = [o for o in objects if o.type == "ARMATURE"]
        meshes = [o for o in objects if o.type == "MESH" and o.data.vertices]
        actions = transaction.created("actions")
        takes = armature_takes(arms[0], actions) if arms else []
        if meshes:  # a single key is only a stored pose
            takes = [t for t in takes if t[0].frame_range[1] - t[0].frame_range[0] > 0.5]
        kind = "MODEL" if meshes else "ANIMATION" if takes else "EMPTY"
        size = dimensions(meshes)
        info = {"path": path, "stem": stem, "kind": kind, "animated": bool(takes), "skeletons": [],
                "takes": [t[0].name for t in takes], "modified": os.path.getmtime(path),
                "object_animation": bool(actions) and not takes and not arms,
                "has_uv": any(m.data.uv_layers for m in meshes), "materials": {}}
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
        info["size"] = [round(v, 4) for v in size]
        info["auto_scale"] = size_correction(path, size, max((s["mapped_roles"] for s in info["skeletons"]),
                                                             default=0))
        if meshes:
            materials, info["had_materials"] = mesh_materials(path, meshes)
            info["materials"] = detect_textures(path, materials, settings)
    return info


def _output_dir(output_dir, path, root):
    relative = os.path.relpath(os.path.dirname(path), root)
    return os.path.normpath(os.path.join(output_dir, "" if relative == "." else relative))


def assign_animations(models, animations, settings, report):
    """Map animation analyses to model analyses: {model path: [(anim info, clip id, take name or None)]}."""
    assigned = {}
    for anim in animations:
        anim_parents = anim["skeletons"][0]["parents"] if anim["skeletons"] else {}
        compatible = [m for m in models if m["skeletons"]
                      and rig_compatibility(anim_parents, m["skeletons"][0]["parents"]) >= 0.95]
        wanted = settings.for_asset(anim["path"]).anim_target
        clip = rules.strip_prefix(anim["stem"])
        if anim["kind"] == "MODEL" and not wanted:
            target, clip = anim, "clip"
        elif wanted:
            target = next((m for m in compatible if wanted in (m["path"], m["stem"])), None)
            clip = rules.match_animation(anim["stem"], [os.path.splitext(os.path.basename(wanted))[0]])[1]
        else:
            folder = os.path.dirname(anim["path"])
            near = [m for m in compatible if os.path.dirname(m["path"]) == folder]
            stem, name = rules.match_animation(anim["stem"], [m["stem"] for m in compatible])
            named = [m for m in compatible if m["stem"] == stem]
            target = next((m for m in named if m in near), named[0] if named else None)
            if target is not None:
                clip = name
            elif len(compatible) == 1 or (compatible and settings.auto_target):
                target = (near or compatible)[0]
        if target is None:
            reason = ("no compatible skeleton in this batch" if not compatible else
                      f"ambiguous: {len(compatible)} compatible rigs "
                      f"({', '.join(m['stem'] for m in compatible[:4])}...); set overrides anim_target")
            report["unassigned_animations"].append({"source": anim["path"], "reason": reason})
            continue
        entries = assigned.setdefault(target["path"], [])
        takes = anim.get("takes") or [None]
        for take in takes:
            name = rules.take_name(take) if take and (len(takes) > 1 or anim["kind"] == "MODEL") else ""
            if name and anim["kind"] != "MODEL":
                name = f"{clip}_{name}"
            clip_id = base = rules.slug(name or clip, "clip")
            taken = {entry[1] for entry in entries}
            index = 2
            while clip_id in taken:
                clip_id, index = f"{base}_{index}", index + 1
            entries.append((anim, clip_id, take if len(takes) > 1 else None))
    return assigned


def _describe(exc):
    report = getattr(exc, "report", None)
    details = [str(e) for e in getattr(report, "errors", [])[:5]]
    return f"{exc}: {'; '.join(details)}" if details else str(exc).strip()


def process_model(context, info, clips, directory, settings, write=True):
    """Convert, export and (optionally) build the animation library for one model; rolls back after."""
    path, stem = info["path"], info["stem"]
    asset_settings = settings.for_asset(path)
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
                for anim, clip_id, take in clips:
                    anim_settings = settings.for_asset(anim["path"])
                    try:
                        action, anim_info = bake_animation(context, asset.arms[0], anim["path"], clip_id,
                                                           anim_settings, take)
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


def analyze_all(context, files, settings, analyses, failures):
    """Generator: analyse every file into ``analyses`` {path: info} or ``failures`` {path: message}.

    Yields (done, total, text) before each file, so callers can show progress or stop.
    """
    for index, (path, _root) in enumerate(files):
        yield index, len(files), f"Looking at {os.path.basename(path)}"
        try:
            analyses[path] = analyze_file(context, path, settings)
        except Exception as exc:
            failures[path] = f"{type(exc).__name__}: {exc}"


def output_directories(files, output_dir):
    """{path: directory} mirroring the input folders; equal names from different inputs stay apart."""
    result, taken = {}, set()
    for path, root in files:
        stem = os.path.splitext(os.path.basename(path))[0]
        base = directory = _output_dir(output_dir, path, root)
        index = 1
        while os.path.normcase(os.path.join(directory, stem)) in taken:
            name = os.path.basename(root) or "models"
            directory = os.path.join(base, name if index == 1 else f"{name}_{index}")
            index += 1
        taken.add(os.path.normcase(os.path.join(directory, stem)))
        result[path] = directory
    return result


def batch(context, files, output_dir, settings, write=True, analyses=None):
    """Generator converting [(path, root)] files; yields (done, total, text), returns the report.

    The scene is unchanged at every yield. ``analyses`` may hold earlier analyze_file() results.
    """
    output_dir = os.path.abspath(output_dir)
    report = {"settings": settings.as_dict(), "dry_run": not write, "assets": [], "unassigned_animations": []}
    known = {path: info for path, info in (analyses or {}).items()
             if os.path.isfile(path) and info.get("modified") == os.path.getmtime(path)}
    pending = [f for f in files if f[0] not in known]
    failures = {}
    for done, _total, text in analyze_all(context, pending, settings, known, failures):
        yield done, len(pending) + len(files), text
    for path, _root in files:
        error = failures.get(path) or ("no mesh and no animation in file" if known[path]["kind"] == "EMPTY" else "")
        if error:
            failed = _new_report(path)
            failed.update(status="FAILED", errors=[error])
            report["assets"].append(failed)
    infos = [known[path] for path, _root in files if path in known]
    models = [a for a in infos if a["kind"] == "MODEL"]
    animations = [a for a in infos if a["kind"] == "ANIMATION" or (a["kind"] == "MODEL" and a["animated"])]
    assigned = assign_animations(models, animations, settings, report) if settings.animations else {}
    directories = output_directories(files, output_dir)
    for index, info in enumerate(models):
        yield len(pending) + index, len(pending) + len(models), f"Converting {info['stem']}"
        report["assets"].append(process_model(context, info, assigned.get(info["path"], []),
                                              directories[info["path"]], settings, write=write))
    counts = {}
    for asset in report["assets"]:
        counts[asset["status"]] = counts.get(asset["status"], 0) + 1
    report["summary"] = counts
    if write:
        os.makedirs(output_dir, exist_ok=True)
        with open(os.path.join(output_dir, REPORT_NAME), "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, default=_json_default)
    return report


def run_batch(context, inputs, output_dir, settings, write=True, progress=None, files=None, formats=None):
    """Convert every model in ``inputs`` (or the [(path, root)] ``files``); returns a JSON-serialisable
    report that is also written to the output directory."""
    files = discover(inputs, formats).files if files is None else files
    if not files:
        raise IntakeError("no model files found")
    steps = batch(context, files, output_dir, settings, write)
    while True:
        try:
            step = next(steps)
        except StopIteration as finished:
            return finished.value
        if progress:
            progress(*step)


def _json_default(value):
    if isinstance(value, (set, tuple)):
        return list(value)
    return str(value)


def report_failed(report):
    return any(a["status"] in ("FAILED", "PARTIAL") for a in report["assets"]) \
        or bool(report["unassigned_animations"])
