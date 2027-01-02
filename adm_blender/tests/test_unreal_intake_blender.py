"""Blender integration test for the guided model import, mainly on a synthetic UE5 character."""

import hashlib
import json
import math
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, REPO)

import bpy  # noqa: E402
import numpy as np  # noqa: E402
from mathutils import Matrix, Vector  # noqa: E402

import adm_blender  # noqa: E402
from adm_blender.blender import import_advice as advice, import_wizard  # noqa: E402
from adm_blender.blender import unreal_cli, unreal_intake as intake, unreal_rules as rules  # noqa: E402
from adm_blender.blender.import_adm import import_model  # noqa: E402
from adm_blender.core.buffers import read_accessor_np  # noqa: E402
from adm_blender.core.validate import validate_file  # noqa: E402

ARM_ANGLE = math.radians(50)
FRAMES = 11


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("  ok   " + message)


# --------------------------------------------------------------------------------------------------
# synthetic Unreal-like source: centimetres, object scale 0.01, faces -Y (left on +X), A-pose
# --------------------------------------------------------------------------------------------------
def ue5_joints():
    joints = {"root": ((0, 0, 0), None)}

    def add(name, position, parent):
        joints[name] = (tuple(position), parent)

    add("pelvis", (0, 0, 95), "root")
    parent = "pelvis"
    for i, z in enumerate((100, 110, 120, 130, 140), 1):
        add(f"spine_0{i}", (0, 0, z), parent)
        parent = f"spine_0{i}"
    add("neck_01", (0, 0, 150), "spine_05")
    add("neck_02", (0, 0, 156), "neck_01")
    add("head", (0, 0, 162), "neck_02")
    for side, sx in (("l", 1.0), ("r", -1.0)):
        direction = Vector((sx * math.cos(ARM_ANGLE), 0, -math.sin(ARM_ANGLE)))
        shoulder = Vector((sx * 18, 0, 145))
        elbow = shoulder + direction * 28
        wrist = elbow + direction * 26
        add(f"clavicle_{side}", (sx * 3, 0, 145), "spine_05")
        add(f"upperarm_{side}", shoulder, f"clavicle_{side}")
        add(f"lowerarm_{side}", elbow, f"upperarm_{side}")
        add(f"hand_{side}", wrist, f"lowerarm_{side}")
        for n in (1, 2):
            add(f"upperarm_twist_0{n}_{side}", shoulder + direction * 9 * n, f"upperarm_{side}")
            add(f"lowerarm_twist_0{n}_{side}", elbow + direction * 8 * n, f"lowerarm_{side}")
        previous = f"hand_{side}"
        for n in (1, 2, 3):
            add(f"thumb_0{n}_{side}", wrist + direction * (2 + 3 * n) + Vector((0, -4, 0)), previous)
            previous = f"thumb_0{n}_{side}"
        for i, finger in enumerate(("index", "middle", "ring", "pinky")):
            offset = Vector((0, -2 + 1.6 * i, 0))
            add(f"{finger}_metacarpal_{side}", wrist + direction * 4 + offset, f"hand_{side}")
            previous = f"{finger}_metacarpal_{side}"
            for n in (1, 2, 3):
                add(f"{finger}_0{n}_{side}", wrist + direction * (6 + 3 * n) + offset, previous)
                previous = f"{finger}_0{n}_{side}"
        add(f"thigh_{side}", (sx * 10, 0, 92), "pelvis")
        add(f"calf_{side}", (sx * 11, 0, 50), f"thigh_{side}")
        add(f"foot_{side}", (sx * 11, 1, 8), f"calf_{side}")
        add(f"ball_{side}", (sx * 11, -12, 2), f"foot_{side}")
        for n, z in ((1, 80), (2, 66)):
            add(f"thigh_twist_0{n}_{side}", (sx * 10.3, 0, z), f"thigh_{side}")
        for n, z in ((1, 36), (2, 22)):
            add(f"calf_twist_0{n}_{side}", (sx * 11, 0, z), f"calf_{side}")
    add("weapon_r", joints["hand_r"][0], "hand_r")
    add("camera_root", (0, 0, 170), "root")
    add("ik_foot_root", (0, 0, 0), "root")
    add("ik_foot_l", joints["foot_l"][0], "ik_foot_root")
    add("ik_foot_r", joints["foot_r"][0], "ik_foot_root")
    add("ik_hand_root", (0, 0, 0), "root")
    add("ik_hand_gun", joints["hand_r"][0], "ik_hand_root")
    add("ik_hand_l", joints["hand_l"][0], "ik_hand_gun")
    add("ik_hand_r", joints["hand_r"][0], "ik_hand_gun")
    return joints


def reset_scene():
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj)
    for collection in ("meshes", "armatures", "materials", "actions", "images"):
        for item in list(getattr(bpy.data, collection)):
            getattr(bpy.data, collection).remove(item)


def build_armature(joints):
    data = bpy.data.armatures.new("Armature")
    arm = bpy.data.objects.new("Armature", data)
    bpy.context.scene.collection.objects.link(arm)
    bpy.context.view_layer.objects.active = arm
    bpy.ops.object.mode_set(mode="EDIT")
    children = {}
    for name, (_pos, parent) in joints.items():
        children.setdefault(parent, []).append(name)
    for name, (pos, parent) in joints.items():
        bone = data.edit_bones.new(name)
        bone.head = pos
        kids = [k for k in children.get(name, []) if "twist" not in k and not k.startswith("ik_")]
        tail = Vector(joints[kids[0]][0]) if kids else Vector(pos) + Vector((0, 0, 4))
        if name == "root" or (tail - Vector(pos)).length < 0.5:
            tail = Vector(pos) + Vector((0, 6, 0))
        bone.tail = tail
        if parent:
            bone.parent = data.edit_bones[parent]
    bpy.ops.object.mode_set(mode="OBJECT")
    arm.scale = (0.01, 0.01, 0.01)
    return arm


def build_mesh(arm, joints, material_name):
    """One small box per deforming bone; a few vertices with five influences."""
    verts, faces, weights = [], [], []
    skip = ("root", "camera_root", "weapon_r")
    for name, (pos, parent) in joints.items():
        if name in skip or name.startswith("ik_"):
            continue
        size = 1.0 if any(w in name for w in ("thumb", "index", "middle", "ring", "pinky")) else 3.5
        base = len(verts)
        for dx in (-1, 1):
            for dy in (-1, 1):
                for dz in (-1, 1):
                    verts.append(Vector(pos) + Vector((dx, dy, dz)) * size)
                    weight = {name: 0.75}
                    if dz < 0 and parent and parent != "root":
                        weight[parent] = 0.25
                    else:
                        weight[name] = 1.0
                    weights.append(weight)
        for face in ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)):
            faces.append([base + i for i in face])
    heavy = []
    for index in range(6):
        weights[index] = {"pelvis": 0.4, "spine_01": 0.25, "thigh_l": 0.2, "thigh_r": 0.1, "spine_02": 0.05}
        heavy.append(index)
    mesh = bpy.data.meshes.new("Body")
    mesh.from_pydata([tuple(v) for v in verts], [], faces)
    uv = mesh.uv_layers.new(name="UVMap")
    for loop, item in enumerate(uv.data):
        item.uv = ((loop % 4) in (1, 2), (loop % 4) in (2, 3))
    material = bpy.data.materials.new(material_name)
    mesh.materials.append(material)
    obj = bpy.data.objects.new("SKM_Body", mesh)
    bpy.context.scene.collection.objects.link(obj)
    for name in joints:
        obj.vertex_groups.new(name=name)
    for index, weight in enumerate(weights):
        for bone, value in weight.items():
            obj.vertex_groups[bone].add([index], value, "REPLACE")
    obj.parent = arm
    obj.modifiers.new("Armature", "ARMATURE").object = arm
    return obj, heavy, [i for i, w in enumerate(weights) if len(w) > 1]


def export_fbx(path, objects, animation=False):
    for obj in bpy.context.selected_objects:
        obj.select_set(False)
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = objects[0]
    bpy.ops.export_scene.fbx(filepath=path, use_selection=True, add_leaf_bones=False, bake_anim=animation,
                             bake_anim_use_all_actions=False, bake_anim_use_nla_strips=False,
                             bake_anim_simplify_factor=0.0, object_types={"ARMATURE", "MESH"})


def animate(arm):
    scene = bpy.context.scene
    scene.render.fps = 30
    scene.frame_start, scene.frame_end = 1, FRAMES
    for frame in range(1, FRAMES + 1):
        t = (frame - 1) / (FRAMES - 1)
        for name, axis, amount in (("upperarm_l", (1, 0, 0), 0.9), ("lowerarm_l", (0, 0, 1), 0.7),
                                   ("upperarm_r", (0, 1, 0), 0.6), ("thigh_l", (1, 0, 0), -0.8),
                                   ("spine_03", (0, 0, 1), 0.4), ("head", (1, 0, 0), 0.5)):
            pb = arm.pose.bones[name]
            pb.rotation_mode = "QUATERNION"
            pb.rotation_quaternion = Matrix.Rotation(amount * t, 4, Vector(axis)).to_quaternion()
            pb.keyframe_insert("rotation_quaternion", frame=frame)
        root = arm.pose.bones["root"]
        root.location = arm.data.bones["root"].matrix_local.to_3x3().inverted() @ Vector((0, -100 * t, 0))
        root.keyframe_insert("location", frame=frame)


def evaluated(mesh):
    depsgraph = bpy.context.evaluated_depsgraph_get()
    obj = mesh.evaluated_get(depsgraph)
    data = obj.to_mesh()
    result = [obj.matrix_world @ v.co for v in data.vertices]
    obj.to_mesh_clear()
    return result


def sample(mesh, frames):
    result = []
    for frame in frames:
        bpy.context.scene.frame_set(frame)
        result.append(evaluated(mesh))
    return result


def max_error(a, b, exclude=()):
    return max((x - y).length for i, (x, y) in enumerate(zip(a, b)) if i not in exclude)


def save_png(path, color, size=8):
    image = bpy.data.images.new(os.path.basename(path), size, size, alpha=True)
    image.pixels.foreach_set([c for _ in range(size * size) for c in color])
    image.filepath_raw = path
    image.file_format = "PNG"
    image.save()
    bpy.data.images.remove(image)


def make_sources(directory):
    """Returns ground truth: rest and animated vertex positions of the Blender source."""
    reset_scene()
    joints = ue5_joints()
    arm = build_armature(joints)
    mesh, heavy, blended = build_mesh(arm, joints, "MI_Hero")
    bpy.context.view_layer.update()
    rest = evaluated(mesh)
    export_fbx(os.path.join(directory, "SKM_Hero.fbx"), [arm, mesh])
    animate(arm)
    frames = sample(mesh, (1, 6, FRAMES))
    bpy.context.scene.frame_set(1)
    export_fbx(os.path.join(directory, "A_Hero_Walk.fbx"), [arm], animation=True)
    names = [b.name for b in arm.data.bones]

    reset_scene()
    crate = bpy.data.meshes.new("Crate")
    crate.from_pydata([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)], [], [(0, 1, 2, 3)])
    uv = crate.uv_layers.new(name="UVMap")
    for i, item in enumerate(uv.data):
        item.uv = ((i in (1, 2)), (i in (2, 3)))
    crate.materials.append(bpy.data.materials.new("M_Wood"))
    crate.materials.append(bpy.data.materials.new("M_Metal"))
    obj = bpy.data.objects.new("SM_Crate", crate)
    bpy.context.scene.collection.objects.link(obj)
    os.makedirs(os.path.join(directory, "props"))
    export_fbx(os.path.join(directory, "props", "SM_Crate.fbx"), [obj])

    with open(os.path.join(directory, "props", "SM_Broken.fbx"), "wb") as fh:
        fh.write(b"not an fbx file")
    save_png(os.path.join(directory, "T_Hero_BC.png"), (0.8, 0.2, 0.1, 1.0))
    save_png(os.path.join(directory, "T_Hero_N.png"), (0.5, 0.8, 1.0, 1.0))
    save_png(os.path.join(directory, "T_Hero_ORM.png"), (0.9, 0.4, 0.6, 1.0))
    props = os.path.join(directory, "props")
    for name, color in (("T_Wood_BC", (0.5, 0.3, 0.1, 1)), ("T_Wood_Albedo", (0.4, 0.3, 0.1, 1)),
                        ("T_Wood_RMA", (0.7, 0.1, 0.9, 1)), ("T_Wood_Opacity", (0.5, 0.5, 0.5, 1))):
        save_png(os.path.join(props, name + ".png"), color)
    reset_scene()
    return {"rest": rest, "frames": frames, "heavy": heavy, "blended": blended, "bones": names}


def digests(directory):
    result = {}
    for current, _dirs, names in os.walk(directory):
        for name in names:
            with open(os.path.join(current, name), "rb") as fh:
                result[os.path.join(current, name)] = hashlib.sha256(fh.read()).hexdigest()
    return result


def read_clips(path):
    return validate_file(path).doc["clips"]


def hips_travel(path):
    """Largest horizontal hips translation of the first clip (ADM +Y up)."""
    report = validate_file(path)
    clip = report.doc["clips"][0]
    channel = next(c for c in clip["channels"]
                   if c["target"].get("role") == "hips" and c["path"] == "translation")
    values = read_accessor_np(report.doc, report.bin, clip["samplers"][channel["sampler"]]["output"])
    return max(math.hypot(v[0] - values[0][0], v[2] - values[0][2]) for v in values)


def datablock_counts():
    return {n: len(getattr(bpy.data, n)) for n in ("objects", "meshes", "armatures", "materials",
                                                   "images", "actions")}


# --------------------------------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------------------------------
def test_rules():
    check(rules.classify_texture("T_Skeleton_RM.png")[1] == "PACKED", "RM is recognised as packed")
    check(rules.classify_texture("T_City_X_BaseColor.png")[:2] == ("City_X", "BASE"), "set names keep inner '_'")
    check(rules.parse_layout("roughness,metallic") == ("ROUGHNESS", "METALLIC", "NONE"), "layouts are padded")
    check(rules.match_animation("A_NF_BoneDragon_SpecialA", ["SKM_NF_Bone", "SKM_NF_BoneDragon"])
          == ("SKM_NF_BoneDragon", "SpecialA"), "animation names match the longest model prefix")


def test_analysis(directory):
    before = datablock_counts()
    info = intake.analyze_file(bpy.context, os.path.join(directory, "SKM_Hero.fbx"), intake.Settings())
    skeleton = info["skeletons"][0]
    check(datablock_counts() == before, "analysis leaves the Blender file unchanged")
    check((skeleton["variant"], skeleton["bones"], skeleton["mapped_roles"]) == ("UE5", 89, 52),
          "UE5 skeleton with 89 bones and 52 humanoid roles")
    check(skeleton["pose"] == "A" and skeleton["mirrored"], "A-pose and reversed facing detected")
    found = info["materials"]["MI_Hero"]
    check(set(found["maps"]) == {"BASE", "NORMAL", "ORM"} and not found["ambiguous"], "textures matched by name")


def convert(directory, truth, pose):
    """Converts the hero inside a transaction and checks geometry, weights and deformation."""
    settings = intake.Settings(pose=pose)
    mirror = Matrix.Rotation(math.pi, 4, "Z")
    with intake.IsolatedNames(), intake.Transaction(bpy.context):
        asset = intake.convert_model(bpy.context, os.path.join(directory, "SKM_Hero.fbx"), settings)
        arm, mesh = asset.arms[0], asset.meshes[0]
        check(sorted(b.name for b in arm.data.bones) == sorted(truth["bones"]), f"{pose}: bone names kept")
        check(all(abs(s - 1.0) < 1e-5 for s in arm.matrix_world.to_scale()), f"{pose}: unit scale")
        counts = [sum(1 for g in v.groups if g.weight > 0) for v in mesh.data.vertices]
        sums = [sum(g.weight for g in v.groups) for v in mesh.data.vertices]
        check(max(counts) <= 4 and all(abs(s - 1.0) < 1e-4 for s in sums), f"{pose}: weights limited")
        check(asset.info["skeletons"][0]["weights"]["over_limit"] == len(truth["heavy"]),
              f"{pose}: truncated vertices reported")
        left = arm.data.bones["upperarm_l"].head_local
        check(left.x < 0, f"{pose}: character turned to the ADM facing")
        angle = intake.arm_angle(intake.world_heads(arm),
                                 {b.name: b.adm.role for b in arm.data.bones if b.adm.role})
        rest_truth = [mirror @ v for v in truth["rest"]]
        if pose == "KEEP":
            check(arm.data.adm.profile_id == "generic.v1", "A-pose falls back to generic.v1")
            check(40 < angle < 60, "A-pose kept")
            check(max_error(evaluated(mesh), rest_truth) < 1e-4, "rest mesh matches the source")
        else:
            check(arm.data.adm.profile_id == "humanoid.vrm1", "T-pose rig exports humanoid.vrm1")
            check(abs(angle) < 0.5, "arms converted to T-pose")
            check(max(abs(v.z - arm.data.bones["upperarm_r"].head_local.z)
                      for v in (arm.data.bones["hand_r"].head_local,)) < 1e-4, "hands at shoulder height")
            check((arm.data.bones["ik_hand_l"].head_local - arm.data.bones["hand_l"].head_local).length < 1e-4,
                  "IK bones follow the hands")
        action, info = intake.bake_animation(bpy.context, arm, os.path.join(directory, "A_Hero_Walk.fbx"),
                                             "walk", settings)
        check(info["root_motion"] == "EXTRACT" and abs(info["root_travel_m"] - 1.0) < 0.01,
              f"{pose}: root motion detected")
        arm.animation_data_create()
        arm.animation_data.action = action
        arm.animation_data.action_slot = action.slots[0]
        poses = sample(mesh, (1, 6, FRAMES))
        pairs = [(p, [mirror @ v for v in t]) for p, t in zip(poses, truth["frames"])]
        rigid = max(max_error(p, t, exclude=truth["blended"]) for p, t in pairs)
        check(rigid < 1e-4, f"{pose}: animation deforms rigid vertices like the source ({rigid:.6f} m)")
        # A new bind pose cannot be exact for vertices blended between differently rotated bones (LBS).
        blended = max(max_error(p, t, exclude=truth["heavy"]) for p, t in pairs)
        limit = 1e-4 if pose == "KEEP" else 0.02
        check(blended < limit, f"{pose}: blended vertices stay within {limit} m ({blended:.5f} m)")
        _action, in_place = intake.bake_animation(bpy.context, arm, os.path.join(directory, "A_Hero_Walk.fbx"),
                                                  "walk_ip", intake.Settings(root_motion="IN_PLACE"))
        check(in_place["root_motion"] == "IN_PLACE", f"{pose}: in-place mode")
        root_curves = [abs(k.co.y) for layer in _action.layers for strip in layer.strips
                       for bag in strip.channelbags for c in bag.fcurves
                       if c.data_path == 'pose.bones["root"].location' for k in c.keyframe_points]
        check(root_curves and max(root_curves) < 1e-3, f"{pose}: in-place root does not travel")


def test_batch(directory, output):
    before_files, before = digests(directory), datablock_counts()
    settings = intake.Settings(pose="TPOSE")
    report = intake.run_batch(bpy.context, [directory], output, settings)
    assets = {os.path.basename(a["source"]): a for a in report["assets"]}
    for asset in report["assets"]:
        print("   ", asset["status"], os.path.basename(asset["source"]), asset["errors"])
    check(assets["SKM_Hero.fbx"]["status"] == "OK", "hero exported")
    check(assets["SM_Crate.fbx"]["status"] == "OK", "static prop exported")
    check(assets["SM_Broken.fbx"]["status"] == "FAILED", "broken FBX reported")
    check(not report["unassigned_animations"] and intake.report_failed(report), "failure fails the batch")
    check(datablock_counts() == before, "batch rolls back all datablocks, including failed imports")
    check(digests(directory) == before_files, "source files are untouched")
    expected = ["SKM_Hero.adm", "SKM_Hero.adm_anim", "SKM_Hero_semantic.adm_anim",
                os.path.join("props", "SM_Crate.adm"), intake.REPORT_NAME]
    check(all(os.path.isfile(os.path.join(output, p)) for p in expected), "outputs mirror the input tree")
    for name in expected[:-1]:
        issues = validate_file(os.path.join(output, name))
        check(not issues.errors, f"{name} passes the ADM validator")
    warnings = " | ".join(assets["SM_Crate.fbx"]["warnings"])
    check("several BASE textures" in warnings, "ambiguous textures reported")
    check("M_Metal" in warnings and "no matching textures" in warnings, "missing textures reported")
    check(assets["SKM_Hero.fbx"]["animations"][0]["clip_id"] == "walk", "animation assigned to its model")
    exact = read_clips(os.path.join(output, "SKM_Hero.adm_anim"))
    semantic = read_clips(os.path.join(output, "SKM_Hero_semantic.adm_anim"))
    check(exact[0]["rootMotion"] == "IGNORE" and semantic[0]["rootMotion"] == "EXTRACT",
          "root motion is extracted only where ADM v1 allows it")
    travel = hips_travel(os.path.join(output, "SKM_Hero_semantic.adm_anim"))
    check(abs(travel - 1.0) < 0.02, f"semantic root motion carries the 1 m travel ({travel:.3f} m)")

    _importer, root = import_model(bpy.context, os.path.join(output, "SKM_Hero.adm"))
    objects = [root, *root.children_recursive]
    arm = next(o for o in objects if o.type == "ARMATURE")
    mesh = next(o for o in objects if o.type == "MESH")
    bpy.context.view_layer.update()
    check(len(arm.data.bones) == 89 and arm.data.adm.profile_id == "humanoid.vrm1", "round-trip skeleton")
    check((arm.matrix_world @ arm.data.bones["hand_l"].head_local).x < -0.6, "round-trip T-pose")
    check(all(b.length < 0.101 for b in arm.data.bones if b.name.startswith("ik_")),
          "IK helper bones are drawn short instead of across the character")
    rest = evaluated(mesh)
    arm.data.pose_position = "REST"
    bpy.context.view_layer.update()
    check(max_error(rest, evaluated(mesh)) < 1e-4, "round-trip bind matrices leave the rest mesh undeformed")
    material = mesh.material_slots[0].material
    images = {n.image.name for n in material.node_tree.nodes if n.type == "TEX_IMAGE" and n.image}
    bsdf = next(n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    check(len(images) >= 3 and all(bsdf.inputs[s].is_linked
                                   for s in ("Base Color", "Normal", "Roughness", "Metallic")),
          "round-trip PBR material")
    normal = bsdf.inputs["Normal"].links[0].from_node.inputs["Color"].links[0].from_node.image
    green = normal.pixels[1]
    check(abs(green - 0.2) < 0.02, "DirectX normal map converted to OpenGL")
    reset_scene()

    report = intake.run_batch(bpy.context, [directory], output, intake.Settings(strict_textures=True),
                              write=False)
    statuses = {os.path.basename(a["source"]): a["status"] for a in report["assets"]}
    check(statuses["SM_Crate.fbx"] == "FAILED" and statuses["SKM_Hero.fbx"] == "OK", "strict texture mode")


def test_overrides_and_packing(directory, output):
    props = os.path.join(directory, "props")
    override = {"SM_Crate": {"materials": {
        "M_Wood": {"BASE": os.path.join(props, "T_Wood_BC.png"), "PACKED": os.path.join(props, "T_Wood_RMA.png"),
                   "OPACITY": os.path.join(props, "T_Wood_Opacity.png"),
                   "layouts": {"PACKED": "ROUGHNESS,METALLIC,AO"}}}}}
    settings = intake.Settings(overrides=override)
    with intake.IsolatedNames(), intake.Transaction(bpy.context):
        asset = intake.convert_model(bpy.context, os.path.join(props, "SM_Crate.fbx"), settings)
        material = next(s.material for s in asset.meshes[0].material_slots if s.material.name == "M_Wood")
        orm = next(n.image for n in material.node_tree.nodes if n.type == "TEX_IMAGE" and "ORM" in n.image.name)
        pixel = list(orm.pixels[:3])
        check(all(abs(a - b) < 0.02 for a, b in zip(pixel, (0.9, 0.7, 0.1))), "RMA repacked to ORM order")
        check(material.adm.alpha_mode == "BLEND", "opacity map drives alpha")
        intake.export_converted(bpy.context, asset, os.path.join(output, "crate_override.adm"), settings)
    check(not validate_file(os.path.join(output, "crate_override.adm")).errors, "override export is valid")


def test_cli(directory, output):
    code = unreal_cli.main(["--input", os.path.join(directory, "SKM_Hero.fbx"), "--output", output,
                            "--dry-run", "--pose", "tpose"])
    check(code == 0 and not os.path.isdir(output), "CLI dry run succeeds without writing")
    check(unreal_cli.main(["--input", directory, "--output", output, "--dry-run"]) == 1,
          "CLI reports failed assets")
    check(unreal_cli.main(["--output", output]) == 2, "CLI rejects missing arguments")


def advice_of(state, name):
    return json.loads(state.assets[name].advice)


def select(state, name):
    state.asset_index = state.assets.find(name)


def choose(directory, *names):
    """What the file browser does after the user picked files, or a folder when no name is given."""
    if not names:
        return bpy.ops.adm.import_folder(directory=directory)
    return bpy.ops.adm.import_files(directory=directory, files=[{"name": n} for n in names])


def test_guided_unreal(directory):
    """The whole path of a user who only picks a folder and presses Convert."""
    reset_scene()
    state = bpy.context.scene.adm_import
    source, before = digests(directory), datablock_counts()
    check(choose(directory) == {"FINISHED"}, "choosing a folder analyses it at once")
    output = os.path.normpath(state.output_dir)
    check(output == os.path.normpath(directory) + "_ADM", "output folder is set next to the source")
    states = {a.name: a.state for a in state.assets}
    check(states == {"SKM_Hero": "READY", "A_Hero_Walk": "READY", "SM_Crate": "CHECK", "SM_Broken": "BLOCKED"},
          f"every file is rated ({states})")
    check(state.assets[state.asset_index].state != "READY", "the first problem is selected")
    hero = advice_of(state, "SKM_Hero")
    check("1 animation added: walk" in " ".join(hero["plan"]) and "T-pose" in " ".join(hero["plan"]),
          "the plan names the animation and the pose change")
    check("SKM_Hero" in advice_of(state, "A_Hero_Walk")["plan"][0], "animation tells its model")
    issues = advice_of(state, "SM_Crate")["issues"]
    check([i["material"] for i in issues] == ["M_Wood", "M_Metal"] and all(i["fix"] == "PICK_TEXTURE" for i in issues),
          "unclear and missing textures offer a fix")
    check("damaged" in advice_of(state, "SM_Broken")["issues"][0]["text"], "broken file is explained")

    select(state, "SM_Crate")
    wood = os.path.join(directory, "props", "T_Wood_Albedo.png")
    for material in ("M_Wood", "M_Metal"):
        check(bpy.ops.adm.import_pick_texture(filepath=wood, material=material) == {"FINISHED"}, f"{material} picked")
    check(state.assets["SM_Crate"].state == "READY", "picking textures resolves the problems")
    check(next(m for m in state.materials if m.name == "M_Wood").packed.endswith("T_Wood_RMA.png"),
          "the rest of the texture set is filled in")
    bpy.ops.adm.import_analyze()
    check(state.assets["SM_Crate"].state == "READY", "choices survive looking again")

    select(state, "SKM_Hero")
    bpy.ops.adm.import_fix(fix="KEEP_POSE")
    check("stay down" in " ".join(advice_of(state, "SKM_Hero")["plan"]), "pose button changes the plan")
    bpy.ops.adm.import_fix(fix="TPOSE")
    check(bpy.ops.adm.import_convert(dry_run=True) == {"FINISHED"} and not os.path.isdir(output),
          "test run writes nothing")
    bpy.ops.adm.import_back()
    check(bpy.ops.adm.import_convert() == {"FINISHED"}, "conversion")
    report = json.loads(state.report)
    statuses = {os.path.basename(a["source"]): a["status"] for a in report["assets"]}
    check(statuses == {"SKM_Hero.fbx": "OK", "SM_Crate.fbx": "OK"}, "unreadable files are left out")
    check(read_clips(os.path.join(output, "SKM_Hero.adm_anim"))[0]["id"] == "walk", "animation library written")
    check(digests(directory) == source and datablock_counts() == before, "sources and scene are unchanged")
    select(state, "SKM_Hero")
    check(bpy.ops.adm.import_show() == {"FINISHED"} and any(o.type == "ARMATURE" for o in bpy.data.objects),
          "the result opens in the scene")
    reset_scene()
    check(bpy.ops.adm.import_preview() == {"FINISHED"} and bpy.context.active_object.adm.adm_type == "MODEL",
          "the model can be opened without saving")
    bpy.ops.adm.import_back()
    check(state.existing == 2, "earlier results are announced")
    bpy.ops.adm.import_reset()
    check(not state.assets and not state.output_dir, "start over")


def relief_png(path, opengl, size=64):
    """Normal map of bumps lit by their own height in the matching base colour."""
    ys, xs = np.mgrid[0:size, 0:size] / size * 4 * math.pi
    height = np.sin(xs) * np.sin(ys)
    normal = np.dstack([-np.cos(xs) * np.sin(ys), -np.sin(xs) * np.cos(ys), np.ones_like(xs) * 1.5])
    normal /= np.linalg.norm(normal, axis=2, keepdims=True)
    if not opengl:
        normal[..., 1] *= -1
    for name, rgb in ((path, normal * 0.5 + 0.5), (path.replace("_N.", "_BC."), np.dstack([height * 0.4 + 0.5] * 3))):
        image = bpy.data.images.new("relief", size, size, alpha=True)
        image.pixels.foreach_set(np.dstack([rgb, np.ones((size, size))]).astype(np.float32).ravel())
        image.filepath_raw, image.file_format = name, "PNG"
        image.save()
        bpy.data.images.remove(image)


def cube(name, size, material=True, image=None):
    bpy.ops.mesh.primitive_cube_add(size=size)
    obj = bpy.context.active_object
    obj.name = obj.data.name = name
    if material:
        mat = bpy.data.materials.new("M_" + name)
        mat.use_nodes = True
        obj.data.materials.append(mat)
        if image:
            node = mat.node_tree.nodes.new("ShaderNodeTexImage")
            node.image = bpy.data.images.load(image)
            bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
            mat.node_tree.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])
    return obj


def make_mixed(directory):
    """One prop in every readable format, plus the usual surprises of a download folder."""
    reset_scene()
    for folder in ("a", "b", "textures", "elsewhere"):
        os.makedirs(os.path.join(directory, folder))
    chest = os.path.join(directory, "elsewhere", "chest.png")
    save_png(chest, (0.7, 0.5, 0.1, 1.0))

    cube("Chest", 1.0, image=chest)
    bpy.ops.export_scene.gltf(filepath=os.path.join(directory, "chest.glb"), use_selection=True)
    bpy.ops.wm.usd_export(filepath=os.path.join(directory, "usd_chest.usdc"), selected_objects_only=True)
    reset_scene()
    chair = cube("chair", 1.0)
    bpy.ops.wm.obj_export(filepath=os.path.join(directory, "chair.obj"), export_selected_objects=True,
                          export_materials=False)
    save_png(os.path.join(directory, "textures", "chair.png"), (0.1, 0.5, 0.2, 1.0))
    export_fbx(os.path.join(directory, "a", "lamp.fbx"), [chair])
    export_fbx(os.path.join(directory, "b", "lamp.fbx"), [chair])
    bpy.ops.export_scene.gltf(filepath=os.path.join(directory, "b", "lamp.glb"), use_selection=True)
    reset_scene()
    cube("statue", 1500.0, material=False)
    bpy.ops.wm.stl_export(filepath=os.path.join(directory, "statue.stl"), export_selected_objects=True)
    bpy.ops.wm.ply_export(filepath=os.path.join(directory, "scan.ply"), export_selected_objects=True)
    reset_scene()
    for kind, opengl in (("gl", True), ("dx", False)):
        export_fbx(os.path.join(directory, f"wall_{kind}.fbx"), [cube(f"wall_{kind}", 1.0)])
        relief_png(os.path.join(directory, f"T_wall_{kind}_N.png"), opengl)
        reset_scene()
    for name in ("hero.uasset", "pack.zip", "readme.txt"):
        with open(os.path.join(directory, name), "wb") as fh:
            fh.write(b"x")


def add_two_takes(directory):
    """A GLB with a two-bone rig, a skinned mesh and two named animations."""
    reset_scene()
    data = bpy.data.armatures.new("Rig")
    arm = bpy.data.objects.new("Rig", data)
    bpy.context.scene.collection.objects.link(arm)
    bpy.context.view_layer.objects.active = arm
    bpy.ops.object.mode_set(mode="EDIT")
    base, lid = data.edit_bones.new("base"), data.edit_bones.new("lid")
    base.head, base.tail, lid.head, lid.tail = (0, 0, 0), (0, 0, 1), (0, 0, 1), (0, 0, 2)
    lid.parent = base
    bpy.ops.object.mode_set(mode="OBJECT")
    mesh = cube("box", 1.0)
    mesh.vertex_groups.new(name="lid").add(range(8), 1.0, "REPLACE")
    mesh.parent = arm
    mesh.modifiers.new("Armature", "ARMATURE").object = arm
    arm.animation_data_create()
    for name, angle in (("Open", 1.2), ("Shake", 0.3)):
        action = bpy.data.actions.new(name)
        arm.animation_data.action = action
        pb = arm.pose.bones["lid"]
        pb.rotation_mode = "QUATERNION"
        for frame, value in ((1, 0.0), (10, angle)):
            pb.rotation_quaternion = Matrix.Rotation(value, 4, "X").to_quaternion()
            pb.keyframe_insert("rotation_quaternion", frame=frame)
        track = arm.animation_data.nla_tracks.new()
        track.name = name
        track.strips.new(name, 1, action)
        arm.animation_data.action = None
    arm.select_set(True)
    mesh.select_set(True)
    bpy.ops.export_scene.gltf(filepath=os.path.join(directory, "box.glb"), use_selection=True,
                              export_animation_mode="NLA_TRACKS")
    reset_scene()


def test_guided_any_format(directory):
    make_mixed(directory)
    add_two_takes(directory)
    source = digests(directory)
    state = bpy.context.scene.adm_import
    check(choose(directory) == {"FINISHED"}, "mixed folder is analysed")
    for asset in state.assets:
        print("   ", asset.state, asset.name, json.loads(asset.advice)["title"], asset.error)
    notes = json.loads(state.notes)
    check(len(notes) == 3 and "Unreal Editor" in notes[0][1] and "Unpack" in notes[1][1] and "1 file" in notes[2][0],
          "unreadable files and duplicates are explained")
    names = {a.name for a in state.assets}
    check({"chest", "chair", "statue", "scan", "usd_chest", "lamp", "lamp (b)"} <= names,
          "every format is listed, equal names stay apart")
    check(all(a.state != "BLOCKED" for a in state.assets), "every format is readable")
    check("textures stored in the file" in " ".join(advice_of(state, "chest")["plan"]), "embedded textures are kept")
    check(next(m for m in state.materials if m.asset == state.assets["chair"].path).base.endswith("chair.png"),
          "texture in a neighbouring folder is found")
    check("unit mistake" in " ".join(advice_of(state, "statue")["plan"]), "wrong units are corrected and explained")
    check("2 animations" in " ".join(advice_of(state, "box")["plan"]), "both animations of one file are found")
    conventions = {k: json.loads(state.assets[k].info)["materials"]["M_" + k]["normal"]["convention"]
                   for k in ("wall_gl", "wall_dx")}
    check(conventions == {"wall_gl": "OPENGL", "wall_dx": "DIRECTX"}, f"normal map type is recognised {conventions}")

    check(bpy.ops.adm.import_convert() == {"FINISHED"}, "mixed folder is converted")
    report = json.loads(state.report)
    for asset in report["assets"]:
        check(asset["status"] == "OK", f"{os.path.basename(asset['source'])} {asset['errors']}")
    output = os.path.normpath(state.output_dir)
    for asset in state.assets:
        check(not validate_file(asset.output).errors, f"{asset.name} is a valid ADM model")
    check(len(validate_file(os.path.join(output, "chest.adm")).doc.get("images", [])) == 1, "embedded texture exported")
    clips = [c["id"] for c in read_clips(os.path.join(output, "box.adm_anim"))]
    check(sorted(clips) == ["open", "shake"], f"animations keep their names ({clips})")
    statue = next(a for a in report["assets"] if a["source"].endswith("statue.stl"))
    check(abs(statue["height_m"] - 15.0) < 0.01, "corrected size is exported")
    check(digests(directory) == source, "source files are untouched")
    bpy.ops.adm.import_reset()


def test_guided_problems(directory):
    """Situations an inexperienced user gets into."""
    state = bpy.context.scene.adm_import
    choose(directory, "A_Hero_Walk.fbx")
    only = advice_of(state, "A_Hero_Walk")
    check(only["state"] == "BLOCKED" and only["issues"][0]["fix"] == "ADD_FILES", "lone animation asks for its model")
    try:
        bpy.ops.adm.import_convert()
        raise AssertionError("conversion without a model must be refused")
    except RuntimeError as exc:
        check("Nothing to convert" in str(exc), "nothing to convert is reported")
    choose(directory, "SKM_Hero.fbx")
    check([a.state for a in state.assets] == ["READY", "READY"], "adding the model resolves it")
    bpy.ops.adm.import_reset()

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
        import shutil
        models, textures = os.path.join(work, "models"), os.path.join(work, "far", "away")
        os.makedirs(models)
        os.makedirs(textures)
        shutil.copy(os.path.join(directory, "SKM_Hero.fbx"), models)
        choose(models, "SKM_Hero.fbx")
        check(state.assets[0].state == "CHECK", "missing textures are pointed out")
        for name in ("BC", "N", "ORM"):
            shutil.copy(os.path.join(directory, f"T_Hero_{name}.png"), textures)
        bpy.ops.adm.import_texture_folder(directory=textures)
        check(state.assets[0].state == "READY" and state.materials[0].orm, "searching another folder finds them")

        # Stopping: the generator is closed between two files.
        before = datablock_counts()
        steps = import_wizard._conversion(bpy.context, True)
        next(steps)
        steps.close()
        check(datablock_counts() == before and not state.report, "stopping leaves the scene unchanged")
        bpy.ops.adm.import_reset()


def test_scene_isolation():
    """Analysis must not disturb ongoing authoring; kept previews must not rename existing IDs."""
    reset_scene()
    context = bpy.context
    bpy.ops.mesh.primitive_cube_add()
    original = context.object
    original.name = "Existing"
    original.data.name = "ExistingMesh"
    material = bpy.data.materials.new("ExistingMaterial")
    original.data.materials.append(material)
    bpy.ops.mesh.primitive_cube_add()
    second = context.object
    second.select_set(True)
    original.select_set(True)
    context.view_layer.objects.active = original
    context.scene.frame_end = 400
    context.scene.frame_start = 300
    context.scene.frame_set(7, subframe=0.25)
    bpy.ops.object.mode_set(mode="EDIT")

    for fail in (False, True):
        try:
            with intake.IsolatedNames(), intake.Transaction(context):
                bpy.ops.object.mode_set(mode="OBJECT")
                bpy.ops.mesh.primitive_cube_add()
                context.object.name = "Existing"
                context.scene.frame_start = 1
                context.scene.frame_end = 20
                context.scene.frame_set(20)
                if fail:
                    raise RuntimeError("intentional rollback")
        except RuntimeError as exc:
            if not fail or str(exc) != "intentional rollback":
                raise
        check(context.object == original and original.mode == "EDIT", "original active object and edit mode restored")
        check(original.select_get() and second.select_get(), "original multi-object selection restored")
        check(context.scene.frame_current == 7 and abs(context.scene.frame_subframe - 0.25) < 1e-6,
              "fractional frame restored")
        check((context.scene.frame_start, context.scene.frame_end) == (300, 400), "frame range restored")
        check(original.name == "Existing" and len(bpy.data.objects) == 2, "rollback preserves old objects and names")

    with intake.IsolatedNames(), intake.Transaction(context) as outer:
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.mesh.primitive_cube_add()
        newcomer = context.object
        newcomer.name = "Existing"
        newcomer.data.name = "ExistingMesh"
        new_material = bpy.data.materials.new("ExistingMaterial")
        newcomer.data.materials.append(new_material)
        with intake.Transaction(context):
            bpy.ops.mesh.primitive_cube_add()
        check(context.object == newcomer, "nested transaction restores its own active object")
        outer.keep()
    check(original.name == "Existing" and original.data.name == "ExistingMesh"
          and material.name == "ExistingMaterial", "kept preview preserves existing datablock names")
    check(newcomer.name != original.name and newcomer.data.name != original.data.name
          and new_material.name != material.name, "incoming colliding datablocks get unique names")
    check(context.object == original and original.mode == "OBJECT" and len(bpy.data.objects) == 3,
          "kept preview restores selection context in Object Mode for display")
    context.scene.frame_start, context.scene.frame_end = 1, 250
    context.scene.frame_set(1)
    reset_scene()


def test_advice():
    info = {"path": "x.fbx", "kind": "MODEL", "skeletons": [], "size": [0.5, 0.5, 200.0], "auto_scale": 1.0,
            "materials": {}, "has_uv": False}
    big = advice.describe(info)
    check(big["state"] == "CHECK" and big["issues"][0]["fix"] == "SCALE_DOWN", "odd size offers a correction")
    check(advice.describe(info, scale=0.01)["state"] == "READY", "corrected size is accepted")
    check("Binary" in advice.explain_error("ASCII FBX files are not supported"), "ASCII FBX is explained")
    check("report" in advice.explain_error("something unknown"), "unknown errors point to the report")


def main():
    adm_blender.register()
    try:
        test_scene_isolation()
        test_rules()
        test_advice()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            source = os.path.join(work, "source")
            os.makedirs(source)
            truth = make_sources(source)
            test_analysis(source)
            convert(source, truth, "KEEP")
            convert(source, truth, "TPOSE")
            test_batch(source, os.path.join(work, "batch"))
            test_overrides_and_packing(source, os.path.join(work, "override"))
            test_cli(source, os.path.join(work, "cli"))
            test_guided_unreal(source)
            test_guided_problems(source)
            mixed = os.path.join(work, "mixed")
            os.makedirs(mixed)
            test_guided_any_format(mixed)
    finally:
        adm_blender.unregister()
    print("ALL UNREAL INTAKE TESTS PASSED")


if __name__ == "__main__":
    main()
