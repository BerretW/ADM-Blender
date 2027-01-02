"""Sollumz-style UI: 3D View sidebar tab "ADM", Properties editor panels, Add menu."""

import json
from contextlib import ExitStack

import bpy

from ..core import constants as K
from ..core import skeleton_profiles as SP
from .export_adm import find_model_root
from .operators import _active_clip, _active_library, active_armature

from .props import ADM_TYPES
from .material_workflow import (draw_material, _vec_prop, _shader_param_groups, _draw_shader_params)

TYPE_ICON = {t[0]: t[3] for t in ADM_TYPES}


def _list_buttons(layout, owner, coll, index_prop, move=False):
    col = layout.column(align=True)
    op = col.operator("adm.list_add", icon="ADD", text="")
    op.owner, op.coll, op.index_prop = owner, coll, index_prop
    op = col.operator("adm.list_remove", icon="REMOVE", text="")
    op.owner, op.coll, op.index_prop = owner, coll, index_prop
    if move:
        col.separator()
        for d, icon in (("UP", "TRIA_UP"), ("DOWN", "TRIA_DOWN")):
            op = col.operator("adm.list_move", icon=icon, text="")
            op.owner, op.coll, op.index_prop, op.direction = owner, coll, index_prop, d
    return col


# ==================================================================================================
# UI lists
# ==================================================================================================
class ADM_UL_lod_levels(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=f"LOD{index}")
        row.prop(item, "object", text="")
        row.prop(item, "min_distance", text="")


class ADM_UL_tint_palette(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=f"Entry {index}")
        swatch = layout.row()
        swatch.enabled = False
        swatch.prop(item, "color", text="")


class ADM_UL_face_bindings(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "channel", text="")
        row.prop(item, "object", text="")
        if item.object and item.object.data.shape_keys:
            row.prop_search(item, "target", item.object.data.shape_keys, "key_blocks", text="")
        else:
            row.prop(item, "target", text="")
        row.prop(item, "scale", text="")

    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        flt = []
        if self.filter_name:
            f = self.filter_name.lower()
            flt = [self.bitflag_filter_item if f in it.channel.lower() or f in it.target.lower() else 0
                   for it in items]
        order = bpy.types.UI_UL_list.sort_items_by_name(items, "channel") if self.use_filter_sort_alpha else []
        return flt, order


class ADM_UL_expressions(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False, icon="SHAPEKEY_DATA")
        row.label(text=f"{item.group} · {len(item.bindings)}")


class ADM_UL_expression_bindings(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "object", text="")
        if item.object and item.object.data.shape_keys:
            row.prop_search(item, "target", item.object.data.shape_keys, "key_blocks", text="")
        else:
            row.prop(item, "target", text="")
        row.prop(item, "weight", text="")


class ADM_UL_ik_chains(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "chain_id", text="", emboss=False, icon="CON_KINEMATIC")
        row.label(text=f"{item.root} › {item.mid} › {item.end}")


class ADM_UL_bone_roles(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=item.name, icon="BONE_DATA" if item.use_deform else "GROUP_BONE")
        arm = active_armature(context)
        if arm is not None and arm.data == data:
            _role_widget(row, context, arm, item)
        else:
            row.prop(item.adm, "role", text="")

    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        mapped_only = data.adm.roles_mapped_only
        f = self.filter_name.lower()
        flt = []
        for b in items:
            ok = (not mapped_only or bool(b.adm.role)) and (not f or f in b.name.lower() or f in b.adm.role.lower())
            flt.append(self.bitflag_filter_item if ok else 0)
        return flt, []


class ADM_UL_libraries(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "lib_id", text="", emboss=False, icon="ACTION")
        row.label(text=f"{'model.any' if item.target == 'MODEL_ANY' else item.binding.lower()} · {len(item.clips)}")


class ADM_UL_shader_defs(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=item.name or "?", icon="SCRIPT")
        row.label(text=f"{len(item.params)} params")


class ADM_UL_shader_params(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False, icon="ANIM" if item.animatable else "DOT")
        row.label(text=item.type)


class ADM_UL_clips(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        ok = bool(item.title.strip() and item.description.strip() and item.action)
        row.prop(item, "clip_id", text="", emboss=False, icon="PLAY" if ok else "ERROR")
        row.label(text=item.action.name if item.action else "—")


class ADM_UL_events(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "time", text="")
        row.prop(item, "name", text="")


class ADM_UL_report(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        ic = {"ERROR": "CANCEL", "WARNING": "ERROR"}.get(item.severity, "INFO")
        row = layout.row(align=True)
        where = " · ".join(x for x in (item.role, item.bone) if x)
        row.label(text=f"{item.code}{' [' + where + ']' if where else ''}: {item.message}", icon=ic)
        if item.fix:
            row.label(text="", icon="TOOL_SETTINGS")


# ==================================================================================================
# drawing helpers shared by sidebar and properties editor
# ==================================================================================================
def draw_object_props(layout, context, obj):
    p = obj.adm
    layout.use_property_split = True
    layout.use_property_decorate = False
    row = layout.row()
    row.prop(p, "adm_type", text="Type")
    root = find_model_root(obj)
    if root is not None and root != obj:
        row = layout.row()
        row.enabled = False
        row.prop(root, "name", text="Model", icon="OUTLINER_OB_EMPTY")
    layout.prop(p, "export_exclude")
    t = p.adm_type
    if t == "MODEL":
        layout.prop(p, "copyright")
        layout.prop(p, "default_scene")
        layout.prop(p, "model_profiles_json", text="Model Profiles")
        draw_model_metadata(layout, p)
    elif t == "COLLIDER":
        box = layout.box()
        box.prop(p, "collider_shape")
        if p.collider_shape == "BOX":
            box.prop(p, "collider_size")
        elif p.collider_shape == "SPHERE":
            box.prop(p, "collider_radius")
        elif p.collider_shape == "CAPSULE":
            box.prop(p, "collider_radius")
            box.prop(p, "collider_height")
        else:
            box.label(text="Uses this object's mesh triangles", icon="INFO")
        box.prop(p, "collider_trigger")
        if root is not None:
            box.prop_search(p, "physical_material", root.adm, "physical_materials")
            if p.collider_shape == "MESH":
                box.label(text="Select faces in Edit Mode, then return to Object Mode", icon="INFO")
                box.operator("adm.physical_material_assign_faces", icon="FACESEL")
        else:
            box.prop(p, "physical_material")
    elif t == "LOD_GROUP":
        layout.use_property_split = False
        row = layout.row()
        row.template_list("ADM_UL_lod_levels", "", p, "lod_levels", p, "active_lod_level", rows=3)
        col = row.column(align=True)
        col.operator("adm.lod_level_add", icon="ADD", text="")
        col.operator("adm.lod_level_remove", icon="REMOVE", text="")
        row = layout.row(align=True)
        row.prop(p, "lod_preview_distance", text="Preview")
        row.operator("adm.lod_preview", text="", icon="HIDE_OFF").show_all = False
        op = row.operator("adm.lod_preview", text="", icon="RESTRICT_VIEW_OFF")
        op.show_all = True
        layout.operator("adm.generate_lods", text="Regenerate LODs", icon="MOD_DECIM")
    if t in {"NONE", "ATTACHMENT", "LOD_GROUP"}:
        col = layout.column()
        col.prop(p, "attachment_name", text="Attachment" if t != "ATTACHMENT" else "Name")
    if t in {"NONE", "ATTACHMENT"}:
        col = layout.column()
        col.prop(p, "component_role")
        if p.component_role.strip():
            col.prop(p, "component_profile")
    if obj.type == "MESH" and t != "COLLIDER" and any(
            slot.material is not None and slot.material.adm.shader == "INTERACTIVE"
            for slot in obj.material_slots):
        box = layout.box()
        box.label(text="Interactive Surface", icon="MATERIAL")
        box.prop(p, "interactive_surface_id")
        box.prop(p, "interactive_tex_coord")
        box.prop(p, "interactive_aspect_ratio")
        box.label(text="Select display faces in Edit Mode, then return to Object Mode", icon="INFO")
        row = box.row(align=True)
        row.operator("adm.interactive_surface_assign_faces", text="Assign Selected", icon="FACESEL")
        row.operator("adm.interactive_surface_assign_faces", text="Clear").clear = True
        box.operator("adm.interactive_surface_assign_faces", text="Read Selected Faces").load = True
        if obj.data.users > 1:
            box.label(text="Linked mesh objects share face IDs", icon="ERROR")


def draw_model_metadata(layout, props):
    for collection, index, title, fields in (
            ("physical_materials", "active_physical_material", "Physical Materials",
             ("profile", "surface_type", "surface_subtype", "surface_tags_json",
              "surface_description", "friction", "restitution")),
            ("model_components", "active_model_component", "Model Components", ("role", "object", "bone", "socket")),
            ("hitboxes", "active_hitbox", "Hitboxes", ("collider", "object", "bone", "role"))):
        box = layout.box()
        box.label(text=title)
        row = box.row()
        row.template_list("UI_UL_list", collection, props, collection, props, index, rows=2)
        _list_buttons(row, "root", collection, index)
        items = getattr(props, collection)
        active = getattr(props, index)
        if 0 <= active < len(items):
            item = items[active]
            box.prop(item, "name")
            for field in fields:
                if field == "bone":
                    if item.object is not None and item.object.type == "ARMATURE":
                        box.prop_search(item, field, item.object.data, "bones")
                    elif item.bone:
                        box.prop(item, field)
                else:
                    box.prop(item, field)
    layout.label(text="Known vehicle and firearm profile metadata is validated; assign component roles on nodes.",
                 icon="INFO")


def _role_widget(layout, context, arm, bone, text=None):
    """Role editor: search list for the active profile (unique roles enforced by the operator)."""
    wm = context.window_manager.adm
    row = layout.row(align=True)
    if arm.data.adm.profile == "humanoid.vrm1" and len(wm.role_names):
        row.prop_search(bone.adm, "role", wm, "role_names", text=text if text is not None else "", icon="NONE")
    else:
        row.prop(bone.adm, "role", text=text if text is not None else "")
    if SP.status(arm.data.adm.profile_id.strip()) in (SP.NORMATIVE, SP.PROVISIONAL):
        op = row.operator("adm.set_bone_role", text="", icon="VIEWZOOM")
        op.bone = bone.name
    return row


def draw_bone_props(layout, context, arm, bone):
    p = bone.adm
    layout.use_property_split = True
    layout.use_property_decorate = False
    _role_widget(layout, context, arm, bone, text="Role")
    col = layout.column(heading="Reference")
    col.prop(p, "use_reference_correction", text="Correction")
    if p.use_reference_correction:
        col.prop(p, "reference_correction", text="")
    layout.prop(p, "attachment_name", text="Attachment")
    layout.prop(p, "component_role")
    if p.component_role.strip():
        layout.prop(p, "component_profile")


def _profile_status_box(layout, pid):
    st = SP.status(pid)
    if st == SP.PROVISIONAL:
        box = layout.box()
        box.label(text="PROVISIONAL profile - not registered in ADM 1.0", icon="ERROR")
        box.label(text="Same-profile tooling only; no certified interoperability")
    elif st is None and pid:
        layout.label(text="Unregistered profile: EXACT (rigId) binding only", icon="INFO")
    elif st == SP.EXACT_ONLY:
        layout.label(text="generic.v1: exact-rig binding, roles optional", icon="INFO")


def draw_skeleton(layout, context, arm):
    """Profile selection, detection, validation summary (section 1, 2, 11)."""
    sk = arm.data.adm
    wm = context.window_manager.adm
    layout.use_property_split = True
    layout.use_property_decorate = False
    layout.prop(sk, "profile")
    if sk.profile == "CUSTOM":
        layout.prop(sk, "custom_profile")
    _profile_status_box(layout, sk.profile_id.strip())
    layout.prop(sk, "export_profile")
    col = layout.column()
    col.enabled = sk.export_profile
    row = col.row(heading="Target Height")
    row.prop(sk, "use_target_height", text="")
    sub = row.row()
    sub.enabled = sk.use_target_height
    sub.prop(sk, "target_height", text="")
    col.prop(sk, "write_rig_id")
    layout.use_property_split = False
    row = layout.row(align=True)
    row.operator("adm.detect_profile", icon="VIEWZOOM")
    row.operator("adm.auto_map_roles", icon="AUTOMERGE_ON", text="Auto-Map")
    row.operator("adm.clear_roles", icon="X", text="")
    row = layout.row(align=True)
    row.scale_y = 1.4
    row.operator("adm.validate_rig", icon="CHECKMARK")
    if wm.rig_report_title and wm.rig_report_title.startswith(arm.name + " "):
        nerr = sum(1 for r in wm.rig_report if r.severity == "ERROR")
        layout.label(text=wm.rig_report_title[len(arm.name) + 1:], icon="CANCEL" if nerr else "CHECKMARK")
    row = layout.row(align=True)
    row.operator("adm.compute_rig_id", icon="KEY_HLT")
    if sk.rig_id:
        layout.label(text=sk.rig_id[:32] + "…", icon="LINKED")


def draw_role_mapping(layout, context, arm):
    """Role mapping editor + missing required roles (sections 3, 4)."""
    sk = arm.data.adm
    pid = sk.profile_id.strip()
    roles = {b.adm.role for b in arm.data.bones if b.adm.role}
    required = SP.required_roles(pid)
    if required:
        missing = [r for r in required if r not in roles]
        if missing:
            box = layout.box()
            box.label(text=f"Missing {len(missing)} of {len(required)} required role(s):", icon="ERROR")
            flow = box.grid_flow(columns=2, align=True)
            for r in missing:
                flow.label(text=r)
            box.operator("adm.auto_map_roles", icon="AUTOMERGE_ON", text="Auto-Map Missing")
        else:
            layout.label(text=f"{len(roles)} roles mapped · all {len(required)} required present",
                         icon="CHECKMARK")
        dup = sorted(r for r in roles if sum(1 for b in arm.data.bones if b.adm.role == r) > 1)
        if dup:
            layout.label(text="Duplicate roles: " + ", ".join(dup), icon="CANCEL")
    row = layout.row()
    row.prop(sk, "roles_mapped_only", toggle=True, icon="FILTER")
    layout.template_list("ADM_UL_bone_roles", "", arm.data, "bones", sk, "active_bone_index", rows=6)


def _report_subset(layout, wm, prefixes, empty_text):
    items = [r for r in wm.rig_report if r.code.startswith(prefixes)]
    if not wm.rig_report_title:
        layout.label(text="Run 'Validate ADM Rig'", icon="INFO")
        return
    if not items:
        layout.label(text=empty_text, icon="CHECKMARK")
        return
    for it in items[:8]:
        box = layout.box()
        row = box.row(align=True)
        row.label(text=it.code + (f" [{it.role or it.bone}]" if it.role or it.bone else ""),
                  icon={"ERROR": "CANCEL", "WARNING": "ERROR"}.get(it.severity, "INFO"))
        if it.fix:
            op = row.operator("adm.rig_fix", text="Fix", icon="TOOL_SETTINGS")
            op.fix, op.role, op.bone = it.fix, it.role, it.bone
        _wrap(box.column(align=True), it.message)


def draw_reference(layout, context, arm):
    """Reference pose + normalized corrections (section 5)."""
    pid = arm.data.adm.profile_id.strip()
    prof = SP.get(pid)
    if prof and prof.get("referencePose"):
        rp = prof["referencePose"]
        layout.label(text=f"Reference pose '{rp['name']}': +Y up, -Z forward, +X = right", icon="ARMATURE_DATA")
    _report_subset(layout, context.window_manager.adm, ("REFERENCE", "CORRECTION"),
                   "Reference pose and corrections OK")
    row = layout.row(align=True)
    row.operator("adm.normalize_corrections", icon="ORIENTATION_GLOBAL")
    row.operator("adm.clear_corrections", icon="X", text="")


def draw_ik(layout, context, arm):
    """IK chain editor (section 6)."""
    sk = arm.data.adm
    row = layout.row(align=True)
    row.operator("adm.ik_from_profile", icon="CON_KINEMATIC")
    row.operator("adm.ik_from_constraints", icon="CONSTRAINT_BONE")
    row = layout.row()
    row.template_list("ADM_UL_ik_chains", "", sk, "ik_chains", sk, "active_ik_chain", rows=3)
    col = row.column(align=True)
    col.operator("adm.ik_chain_add", icon="ADD", text="")
    op = col.operator("adm.list_remove", icon="REMOVE", text="")
    op.owner, op.coll, op.index_prop = "armature", "ik_chains", "active_ik_chain"
    if 0 <= sk.active_ik_chain < len(sk.ik_chains):
        ch = sk.ik_chains[sk.active_ik_chain]
        col = layout.column()
        col.use_property_split = True
        col.prop(ch, "chain_id")
        for f in ("root", "mid", "end"):
            col.prop_search(ch, f, arm.data, "bones")
        col.prop(ch, "pole")
        col.prop(ch, "weight")
        col.prop(ch, "target")
    row = layout.row(align=True)
    row.operator("adm.ik_add_target", icon="EMPTY_AXIS", text="Targets")
    row.operator("adm.ik_preview", icon="PLAY")
    row.operator("adm.ik_reset", icon="LOOP_BACK", text="Reset")
    _report_subset(layout, context.window_manager.adm, ("IK_", "BLENDER_"), "IK chains valid")


def draw_sockets(layout, context, arm):
    """Profile attachment sockets (section 7)."""
    pid = arm.data.adm.profile_id.strip()
    templates = SP.socket_templates(pid)
    present = {o.adm.attachment_name or o.name: o for o in bpy.data.objects
               if o.adm.adm_type == "ATTACHMENT" and o.parent == arm}
    present.update({b.adm.attachment_name: b for b in arm.data.bones if b.adm.attachment_name})
    col = layout.column(align=True)
    for t in templates:
        ok = t["name"] in present
        label = f"{t['name']}  →  {t['role']}"
        if pid == SP.HUMANOID and t["name"] not in SP.HUMANOID_SOCKET_NAMES:
            label += " (legacy)"
        col.label(text=label, icon="CHECKMARK" if ok else "DOT")
    for name in sorted(set(present) - {t["name"] for t in templates}):
        col.label(text=f"{name} (custom)", icon="EMPTY_ARROWS")
    if pid == SP.HUMANOID:
        layout.label(text="Generated markers start at bone origins; move them to the authored mount points.",
                     icon="INFO")
        layout.label(text="Standard frame: +X right, +Y up, -Z forward.")
    row = layout.row(align=True)
    row.operator("adm.create_profile_sockets", icon="EMPTY_ARROWS")
    row.operator("adm.create_attachment", icon="ADD", text="Custom")
    if pid == SP.HUMANOID:
        layout.operator("adm.align_socket_frames", icon="ORIENTATION_GLOBAL")


def draw_skinning(layout, context, arm):
    """Skinning check (section 8)."""
    _report_subset(layout, context.window_manager.adm, ("SKIN_",), "Skinning OK (≤ 4 normalized influences)")
    layout.operator("adm.skin_fix", icon="MOD_VERTEX_WEIGHT")


def draw_anim_compat(layout, context, arm):
    """Animation library import + compatibility test (sections 9, 10)."""
    wm = context.window_manager.adm
    row = layout.row(align=True)
    row.operator("import_anim.adm_anim", text="Import Library", icon="IMPORT")
    row.operator("adm.anim_compat_test", text="Test Compatibility", icon="LINKED")
    if wm.compat_title:
        level = wm.compat_title.split(": ")[-1].split(" ")[0]
        layout.label(text=wm.compat_title, icon={"INCOMPATIBLE": "CANCEL", "PROVISIONAL_SEMANTIC": "ERROR"}.get(
            level, "CHECKMARK"))
        if len(wm.compat_report):
            layout.template_list("ADM_UL_report", "adm_compat", wm, "compat_report", wm, "active_compat", rows=3)
            if 0 <= wm.active_compat < len(wm.compat_report):
                _wrap(layout.box().column(align=True), wm.compat_report[wm.active_compat].message)


def draw_rig_report(layout, context, arm):
    """Full validation list with per-issue bone/role and fixes (section 11)."""
    wm = context.window_manager.adm
    layout.operator("adm.validate_rig", icon="CHECKMARK")
    if not len(wm.rig_report):
        return
    layout.template_list("ADM_UL_report", "adm_rig", wm, "rig_report", wm, "active_rig_issue", rows=5)
    if 0 <= wm.active_rig_issue < len(wm.rig_report):
        it = wm.rig_report[wm.active_rig_issue]
        box = layout.box()
        col = box.column(align=True)
        if it.role:
            col.label(text=f"Role: {it.role}", icon="GROUP_BONE")
        if it.bone:
            row = col.row(align=True)
            row.label(text=f"Bone/Object: {it.bone}", icon="BONE_DATA")
            row.operator("adm.select_issue", text="", icon="RESTRICT_SELECT_OFF").bone = it.bone
        _wrap(col, it.message)
        if it.fix:
            op = box.operator("adm.rig_fix", text=f"Apply Fix: {it.fix}", icon="TOOL_SETTINGS")
            op.fix, op.role, op.bone = it.fix, it.role, it.bone


# ==================================================================================================
# sidebar panels
# ==================================================================================================
class _Side:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "ADM"


class ADM_PT_tools(_Side, bpy.types.Panel):
    bl_label = "ADM Tools"
    bl_order = 0

    def draw_header(self, context):
        self.layout.label(icon="MOD_BUILD")

    def draw(self, context):
        lay = self.layout
        wm = context.window_manager.adm
        col = lay.column()
        col.scale_y = 1.4
        col.operator("adm.import_open_wizard", icon="IMPORT")
        box = lay.box()
        box.label(text="Create", icon="ADD")
        col = box.column(align=True)
        col.operator("adm.create_model_root", icon="OUTLINER_OB_EMPTY")
        col.operator("adm.create_scene", icon="SCENE_DATA")
        col.operator("adm.create_terrain_heightmap", icon="MESH_GRID")
        row = col.row(align=True)
        row.operator("adm.create_collider", icon="MESH_ICOSPHERE")
        row.prop(wm, "collider_shape", text="")
        col.operator("adm.create_lod_group", icon="MOD_DECIM")
        col.operator("adm.generate_lods", icon="MOD_DECIM")
        col.operator("adm.create_attachment", icon="EMPTY_ARROWS")
        box = lay.box()
        box.label(text="Shader Test", icon="NODE_MATERIAL")
        box.operator("adm.create_edge_wear_harness", icon="NODE_MATERIAL")
        obj = context.object
        if obj is not None and obj.type == "MESH" and obj.active_material is not None:
            mat = obj.active_material
            if mat.adm.shader == "CORE" and mat.adm.shader_version == K.SHADER_PROFILE_EDGE_WEAR:
                from .shader_preview import PREVIEW_WEAR_AMOUNT
                if PREVIEW_WEAR_AMOUNT in obj:
                    box.prop(obj, f'["{PREVIEW_WEAR_AMOUNT}"]', text="Engine Wear Preview", slider=True)
                else:
                    box.operator("adm.enable_wear_preview")
                box.label(text="Preview only; not exported", icon="INFO")
        box = lay.box()
        box.label(text="Convert", icon="FILE_REFRESH")
        col = box.column(align=True)
        col.operator_menu_enum("adm.set_type", "adm_type", text="Set ADM Type", icon="OBJECT_DATA")
        col.operator("adm.convert_to_collider", icon="MOD_PHYSICS")
        col.operator("adm.convert_materials", icon="MATERIAL")
        box = lay.box()
        box.label(text="Files", icon="FILE")
        box.operator("export_scene.adm", text="Export", icon="EXPORT")
        row = box.row(align=True)
        row.operator("import_anim.adm_anim", text="Import Anim", icon="IMPORT")
        row.operator("export_anim.adm_anim", text="Export Anim", icon="EXPORT")


class ADM_PT_terrain_tools(_Side, bpy.types.Panel):
    bl_label = "Terrain Tools"
    bl_order = 1

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "MESH" \
            and ("adm_terrain_source_image" in obj or "adm_terrain_tile_id" in obj)

    def draw(self, context):
        obj = context.active_object
        layout = self.layout
        if "adm_terrain_tile_id" in obj:
            layout.label(text=f"Tile: {obj['adm_terrain_tile_id']}")
            layout.operator("adm.terrain_sync_borders", icon="SNAP_ON")
            layout.operator("adm.generate_lods", icon="MOD_DECIM")
            layout.operator("export_scene.adm", text="Export Tile", icon="EXPORT")
            layout.label(text="Use Export > All Model Roots for a tile set")
            return
        layout.label(text=f"Working grid: {obj.get('adm_terrain_samples_x', 0)} x "
                          f"{obj.get('adm_terrain_samples_y', 0)} samples")
        layout.label(text=f"Area: {obj.get('adm_terrain_width_m', 0):g} x "
                          f"{obj.get('adm_terrain_depth_m', 0):g} m")
        layout.operator("adm.terrain_preview_fixed_grid",
                        text="Regenerate Preview" if "adm_terrain_preview_settings" in obj
                        else "Preview Tiling", icon="MESH_GRID")
        if "adm_terrain_preview_settings" in obj:
            settings = obj["adm_terrain_preview_settings"]
            try:
                mode = json.loads(settings).get("mode", "FIXED").replace("_", " ").title()
            except (TypeError, ValueError):
                mode = "Terrain"
            layout.label(text=f"{mode} boundary preview is active", icon="HIDE_OFF")
            row = layout.row(align=True)
            row.operator("adm.terrain_apply_tiling", icon="CHECKMARK")
            row.operator("adm.terrain_cancel_preview", icon="CANCEL")
        layout.operator("adm.terrain_guide", text="Terrain Preparation Guide", icon="HELP")


class ADM_PT_object(_Side, bpy.types.Panel):
    bl_label = "Object"
    bl_order = 1

    @classmethod
    def poll(cls, context):
        return context.active_object is not None

    def draw_header(self, context):
        self.layout.label(icon=TYPE_ICON.get(context.active_object.adm.adm_type, "OBJECT_DATA"))

    def draw(self, context):
        obj = context.active_object
        if obj.type == "ARMATURE" and obj.mode == "POSE" and context.active_bone is not None:
            self.layout.label(text=f"Bone: {context.active_bone.name}", icon="BONE_DATA")
            draw_bone_props(self.layout, context, obj, obj.data.bones[context.active_bone.name])
            self.layout.separator()
        draw_object_props(self.layout, context, obj)


def draw_vertex_colors(layout, context, show_palette_picker=True, show_shader_picker=True):
    from .vertex_colors import DEFAULTS, VertexColorError, validate_layers
    from ..core import constants as K
    obj = context.object
    wm = context.window_manager.adm
    mat = obj.active_material
    if mat is not None and show_shader_picker:
        layout.prop(mat.adm, "shader", text="Shader")
        if mat.adm.shader not in ("CUSTOM", "INTERACTIVE"):
            layout.prop(mat.adm, "shader_version", text="Profile Version")
        key = mat.adm.shader_key()
        layout.label(text=f"Active profile: {key[0]}@{key[1]}", icon="NODE_MATERIAL")
    if wm.vertex_color_layer == "COLOR_0":
        layout.label(text="R: Tint  G: Normal  B: Reflectivity  A: Wetness")
    elif mat is not None and K.has_color1_profile(mat.adm.shader, mat.adm.shader_version) \
            and mat.adm.shader in K.COLOR1_CONTRACTS:
        for channel, effect in zip(K.SHADER_MASK_CHANNELS, K.COLOR1_CONTRACTS[mat.adm.shader]):
            layout.label(text=f"{channel}: {effect['label']}")
    else:
        layout.label(text="COLOR_1 is reserved for this shader version", icon="INFO")
    try:
        validate_layers(obj.data)
    except VertexColorError as exc:
        layout.label(text=str(exc), icon="ERROR")
        return
    for name in DEFAULTS:
        attr = obj.data.color_attributes.get(name)
        layout.label(text=f"{name}: {attr.domain} / {attr.data_type}" if attr else f"{name}: missing",
                     icon="CHECKMARK" if attr else "ERROR")
    layout.operator("adm.vertex_colors", text="Initialize Layers", icon="ADD").action = "INITIALIZE"
    if mat is not None and K.has_color1_profile(mat.adm.shader, mat.adm.shader_version) \
            and mat.adm.shader in K.COLOR1_CONTRACTS:
        layout.operator("adm.initialize_shader_masks", icon="ADD")
    layout.prop(wm, "vertex_color_scope")
    layout.operator("adm.vertex_colors", text="Reset Defaults", icon="LOOP_BACK").action = "RESET"
    row = layout.row(align=True)
    row.prop(wm, "vertex_color_layer", text="")
    row.operator("adm.vertex_colors", text="Make Active", icon="COLOR").action = "ACTIVE"
    layout.prop(wm, "vertex_color_channel")
    layout.prop(wm, "vertex_color_intensity")
    row = layout.row(align=True)
    for i, channel in enumerate("RGBA"):
        sub = row.row()
        sub.enabled = wm.vertex_color_channel in {"RGBA", channel}
        sub.prop(wm, "vertex_color_values", index=i, text=channel)
    row = layout.row(align=True)
    row.operator("adm.vertex_colors", text="Fill", icon="ADD").action = "FILL"
    row.operator("adm.vertex_colors", text="Clear", icon="REMOVE").action = "CLEAR"
    row.operator("adm.vertex_colors", text="Invert", icon="ARROW_LEFTRIGHT").action = "INVERT"
    layout.operator("adm.vertex_colors", text="Apply Channels", icon="BRUSH_DATA").action = "APPLY"
    layout.prop(wm, "vertex_color_preview")
    if obj.data.users > 1:
        layout.label(text="Shared mesh: edits affect all its users", icon="ERROR")
    if mat is None:
        layout.label(text="Assign a material to enable vertex-control preview", icon="INFO")
        return
    if show_palette_picker:
        layout.prop(mat.adm, "vertex_controls_enabled")
        layout.template_ID(mat.adm, "vertex_tint_palette", new="image.new", open="image.open")
    palette = mat.adm.vertex_tint_palette
    if palette is None:
        layout.label(text="Choose a Tint Palette image (1-5 px high) for swatches", icon="INFO")
        return
    if not 1 <= palette.size[1] <= 5 or palette.size[0] < 1 or palette.channels != 4:
        layout.label(text="Tint Palette must be an RGBA image 1-5 px high", icon="ERROR")
        return
    if palette.size[1] > 1:
        layout.label(text="Only the top row is used as the palette", icon="INFO")
    layout.operator("adm.tint_palette_refresh", icon="FILE_REFRESH")
    if len(mat.adm.tint_palette_entries) != palette.size[0]:
        layout.label(text="Refresh Palette to load its current swatches", icon="INFO")
        return
    layout.template_list("ADM_UL_tint_palette", "", mat.adm, "tint_palette_entries",
                         mat.adm, "active_tint_entry", rows=3)
    layout.label(text="R stores a normalized index, not the swatch RGB")
    layout.label(text="Palette edits apply only to faces using the active material")
    layout.operator("adm.vertex_colors", text="Apply Palette to R", icon="COLOR").action = "TINT"


class ADM_PT_vertex_colors(_Side, bpy.types.Panel):
    bl_label = "Vertex Colors"
    bl_parent_id = "ADM_PT_object"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        obj = context.object
        return obj is not None and obj.type == "MESH" and obj.adm.adm_type != "COLLIDER"

    def draw(self, context):
        draw_vertex_colors(self.layout, context)


class ADM_PT_skeleton(_Side, bpy.types.Panel):
    bl_label = "ADM Skeleton & Animation"
    bl_order = 2
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return active_armature(context) is not None

    def draw_header(self, context):
        self.layout.label(icon="ARMATURE_DATA")

    def draw(self, context):
        draw_skeleton(self.layout, context, active_armature(context))


class _SkelSub(_Side):
    bl_parent_id = "ADM_PT_skeleton"
    bl_options = {"DEFAULT_CLOSED"}
    drawer = None

    def draw(self, context):
        type(self).drawer(self.layout, context, active_armature(context))


class ADM_PT_skel_roles(_SkelSub, bpy.types.Panel):
    bl_label = "Role Mapping"
    drawer = staticmethod(draw_role_mapping)


class ADM_PT_skel_reference(_SkelSub, bpy.types.Panel):
    bl_label = "Reference Pose"
    drawer = staticmethod(draw_reference)


class ADM_PT_ik(_SkelSub, bpy.types.Panel):
    bl_label = "IK Chains"
    drawer = staticmethod(draw_ik)


class ADM_PT_skel_sockets(_SkelSub, bpy.types.Panel):
    bl_label = "Sockets"
    drawer = staticmethod(draw_sockets)


class ADM_PT_skel_skin(_SkelSub, bpy.types.Panel):
    bl_label = "Skinning"
    drawer = staticmethod(draw_skinning)


class ADM_PT_skel_anim(_SkelSub, bpy.types.Panel):
    bl_label = "Animation Libraries & Compatibility"
    drawer = staticmethod(draw_anim_compat)


class ADM_PT_skel_report(_SkelSub, bpy.types.Panel):
    bl_label = "Rig Validation Report"
    drawer = staticmethod(draw_rig_report)


class ADM_PT_face(_Side, bpy.types.Panel):
    bl_label = "Face & Expressions"
    bl_order = 3
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and find_model_root(context.active_object) is not None

    def draw_header(self, context):
        self.layout.label(icon="SHAPEKEY_DATA")

    def draw(self, context):
        lay = self.layout
        root = find_model_root(context.active_object)
        p = root.adm
        lay.prop(p, "face_enabled")
        row = lay.row(align=True)
        row.operator("adm.add_arkit_shape_keys", icon="SHAPEKEY_DATA")
        row.operator("adm.auto_bind_face", icon="LINKED", text="Auto-Bind")
        bound = len({b.channel for b in p.face_bindings})
        lay.label(text=f"ARKit channels bound: {bound}/52", icon="CHECKMARK" if bound == 52 else "INFO")
        row = lay.row()
        row.template_list("ADM_UL_face_bindings", "", p, "face_bindings", p, "active_face_binding", rows=4)
        _list_buttons(row, "root", "face_bindings", "active_face_binding")


class ADM_PT_expressions(_Side, bpy.types.Panel):
    bl_label = "Expressions"
    bl_parent_id = "ADM_PT_face"

    def draw(self, context):
        lay = self.layout
        p = find_model_root(context.active_object).adm
        row = lay.row()
        row.template_list("ADM_UL_expressions", "", p, "expressions", p, "active_expression", rows=3)
        _list_buttons(row, "root", "expressions", "active_expression")
        if 0 <= p.active_expression < len(p.expressions):
            ex = p.expressions[p.active_expression]
            col = lay.column()
            col.use_property_split = True
            col.prop(ex, "name")
            col.prop(ex, "group")
            col.prop(ex, "priority")
            row = lay.row()
            row.template_list("ADM_UL_expression_bindings", "", ex, "bindings", ex, "active_binding", rows=3)
            _list_buttons(row, "expression", "bindings", "active_binding")
            lay.operator("adm.expression_key", icon="KEYFRAME").name = ex.name


class ADM_PT_animation(_Side, bpy.types.Panel):
    bl_label = "Animation Libraries"
    bl_order = 5
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        self.layout.label(icon="ACTION")

    def draw(self, context):
        lay = self.layout
        s = context.scene.adm_anim
        row = lay.row()
        row.template_list("ADM_UL_libraries", "", s, "libraries", s, "active_library", rows=2)
        _list_buttons(row, "scene", "libraries", "active_library")
        lay.operator("import_anim.bvh_adm", text="Import BVH Animation", icon="IMPORT")
        lay.operator("import_anim.mixamo_fbx", text="Import Mixamo Animation", icon="IMPORT")
        lib = _active_library(context)
        if lib is None:
            lay.label(text="Add a library to author .adm_anim clips", icon="INFO")
            return
        col = lay.column()
        col.use_property_split = True
        col.use_property_decorate = False
        col.prop(lib, "lib_id")
        col.prop(lib, "target")
        if lib.target == "MODEL_ANY":
            col.prop(lib, "armature", text="Rig (Optional)")
            r = col.row()
            r.enabled = False
            r.label(text=f"Target profile: {K.MODEL_ANY_PROFILE} (semantic)")
        elif lib.target == "COMPONENTS":
            col.prop(lib, "model_root")
            col.prop(lib, "component_profile")
            r = col.row()
            r.enabled = False
            r.label(text=f"Target profile: {lib.component_profile} (semantic)")
        else:
            col.prop(lib, "armature")
            col.prop(lib, "binding")
        if lib.armature is not None and lib.target == "RIG":
            r = col.row()
            r.enabled = False
            r.label(text=f"Target profile: {lib.armature.data.adm.profile_id}")
        col.prop(lib, "title")
        col.prop(lib, "description")
        col.prop(lib, "language")
        col.prop(lib, "tags")
        sub = lay.column()
        sub.use_property_split = True
        hdr, body = sub.panel("adm_lib_meta", default_closed=True)
        hdr.label(text="Distribution & Motion")
        if body is not None:
            for k in ("author", "license", "revision", "namespace"):
                body.prop(lib, k)
            if lib.binding == "SEMANTIC" and lib.target == "RIG":
                body.prop(lib, "use_motion_scale")
                rr = body.row()
                rr.enabled = lib.use_motion_scale
                rr.prop(lib, "source_height")
                body.prop(lib, "root_motion_from_hips")
        lay.separator()
        row = lay.row()
        row.template_list("ADM_UL_clips", "", lib, "clips", lib, "active_clip", rows=4)
        col = _list_buttons(row, "library", "clips", "active_clip", move=True)
        col.separator()
        col.operator("adm.clips_from_actions", icon="IMPORT", text="")
        clip = _active_clip(context)
        if clip is None:
            return
        col = lay.column()
        col.use_property_split = True
        col.use_property_decorate = False
        col.prop(clip, "clip_id")
        col.prop(clip, "action")
        col.prop(clip, "use_action_range")
        r = col.row(align=True)
        r.enabled = not clip.use_action_range
        r.prop(clip, "frame_start")
        r.prop(clip, "frame_end")
        col.prop(clip, "fps")
        col.prop(clip, "title")
        col.prop(clip, "description")
        if not clip.description.strip():
            col.label(text="Description is required (never auto-generated)", icon="ERROR")
        col.prop(clip, "language")
        col.prop(clip, "tags")
        col.prop(clip, "loop")
        col.prop(clip, "root_motion")
        if clip.root_motion == "EXTRACT" and lib.binding == "EXACT" and lib.armature is not None:
            col.prop_search(clip, "root_bone", lib.armature.data, "bones")
        row = lay.row(align=True)
        row.scale_y = 1.3
        row.operator("adm.play_clip", icon="PLAY")
        row = lay.row(align=True)
        row.operator("adm.validate_library", icon="CHECKMARK")
        row.operator("export_anim.adm_anim", icon="EXPORT", text="Export")
        hdr, body = lay.panel("adm_clip_events", default_closed=True)
        hdr.label(text=f"Events ({len(clip.events)})")
        if body is not None:
            row = body.row()
            row.template_list("ADM_UL_events", "", clip, "events", clip, "active_event", rows=3)
            _list_buttons(row, "clip", "events", "active_event")
            body.operator("adm.events_from_markers", icon="MARKER_HLT")
            if 0 <= clip.active_event < len(clip.events):
                body.prop(clip.events[clip.active_event], "payload")


class ADM_PT_validation(_Side, bpy.types.Panel):
    bl_label = "Validation"
    bl_order = 6

    def draw_header(self, context):
        self.layout.label(icon="CHECKMARK")

    def draw(self, context):
        lay = self.layout
        wm = context.window_manager.adm
        row = lay.row(align=True)
        row.operator("adm.validate_model", icon="CHECKMARK")
        row.operator("adm.validate_file", icon="FILE_TICK", text="File…")
        if wm.report_title:
            nerr = sum(1 for r in wm.report if r.severity == "ERROR")
            nwarn = sum(1 for r in wm.report if r.severity == "WARNING")
            row = lay.row()
            row.label(text=wm.report_title, icon="CANCEL" if nerr else "CHECKMARK")
            row.label(text=f"{nerr} errors · {nwarn} warnings")
            row.operator("adm.clear_report", icon="X", text="")
            if len(wm.report):
                lay.template_list("ADM_UL_report", "", wm, "report", wm, "active_report", rows=4)
                if 0 <= wm.active_report < len(wm.report):
                    it = wm.report[wm.active_report]
                    box = lay.box()
                    col = box.column(align=True)
                    if it.path:
                        col.label(text=it.path, icon="RNA")
                    _wrap(col, it.message)


def _wrap(layout, text, width=48):
    line = ""
    for word in text.split():
        if len(line) + len(word) + 1 > width:
            layout.label(text=line)
            line = word
        else:
            line = (line + " " + word).strip()
    if line:
        layout.label(text=line)


# ==================================================================================================
# properties editor panels
# ==================================================================================================
class ADM_PT_object_properties(bpy.types.Panel):
    bl_label = "ADM"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "object"

    @classmethod
    def poll(cls, context):
        return context.object is not None

    def draw(self, context):
        draw_object_props(self.layout, context, context.object)


class ADM_PT_bone_properties(bpy.types.Panel):
    bl_label = "ADM"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "bone"

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == "ARMATURE" and context.bone is not None

    def draw(self, context):
        draw_bone_props(self.layout, context, context.object, context.bone)


class ADM_PT_armature_properties(bpy.types.Panel):
    bl_label = "ADM Skeleton"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "data"

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == "ARMATURE"

    def draw(self, context):
        draw_skeleton(self.layout, context, context.object)
        for key, label, fn in (("adm_arm_roles", "Role Mapping", draw_role_mapping),
                               ("adm_arm_ref", "Reference Pose", draw_reference),
                               ("adm_arm_ik", "IK Chains", draw_ik),
                               ("adm_arm_sockets", "Sockets", draw_sockets),
                               ("adm_arm_skin", "Skinning", draw_skinning),
                               ("adm_arm_report", "Rig Validation Report", draw_rig_report)):
            hdr, body = self.layout.panel(key, default_closed=True)
            hdr.label(text=label)
            if body is not None:
                fn(body, context, context.object)


class ADM_PT_material_properties(bpy.types.Panel):
    bl_label = "ADM"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "material"

    @classmethod
    def poll(cls, context):
        return context.material is not None

    def draw(self, context):
        draw_material(self.layout, context, context.material)


class ADM_PT_shaders(_Side, bpy.types.Panel):
    bl_label = "Materials & Shaders"
    bl_order = 4
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        self.layout.label(icon="NODE_MATERIAL")

    def draw(self, context):
        lay = self.layout
        ob = context.object
        mat = ob.active_material if ob is not None else None
        if ob is not None and ob.type == "MESH":
            row = lay.row()
            row.template_list("MATERIAL_UL_matslots", "adm_materials", ob, "material_slots", ob,
                              "active_material_index", rows=3)
            buttons = row.column(align=True)
            buttons.operator("object.material_slot_add", icon="ADD", text="")
            buttons.operator("object.material_slot_remove", icon="REMOVE", text="")
            lay.template_ID(ob, "active_material", new="material.new")
            if ob.mode == "EDIT":
                row = lay.row(align=True)
                row.operator("object.material_slot_assign", text="Assign")
                row.operator("object.material_slot_select", text="Select")
                row.operator("object.material_slot_deselect", text="Deselect")
        if mat is not None:
            hdr, body = lay.panel("adm_side_material", default_closed=False)
            hdr.label(text=f"Material: {mat.name}", icon="MATERIAL")
            if body is not None:
                draw_material(body, context, mat)
        hdr, body = lay.panel("adm_side_shader_defs", default_closed=True)
        s = context.scene.adm_anim
        hdr.label(text=f"Custom Shader Definitions ({len(s.shaders)})", icon="SCRIPT")
        if body is None:
            return
        row = body.row()
        row.template_list("ADM_UL_shader_defs", "", s, "shaders", s, "active_shader", rows=2)
        _list_buttons(row, "scene", "shaders", "active_shader")
        if not 0 <= s.active_shader < len(s.shaders):
            return
        sd = s.shaders[s.active_shader]
        col = body.column()
        col.use_property_split = True
        col.use_property_decorate = False
        for k in ("shader_id", "version", "description", "author"):
            col.prop(sd, k)
        if sd.shader_id.startswith("adm."):
            col.label(text="'adm.*' ids are reserved for official shaders", icon="ERROR")
        row = body.row()
        row.template_list("ADM_UL_shader_params", "", sd, "params", sd, "active_param", rows=3)
        _list_buttons(row, "shader", "params", "active_param", move=True)
        if 0 <= sd.active_param < len(sd.params):
            prm = sd.params[sd.active_param]
            col = body.column()
            col.use_property_split = True
            col.use_property_decorate = False
            col.prop(prm, "name")
            col.prop(prm, "type")
            col.prop(prm, "description")
            if prm.type in K.SHADER_NUMERIC_DIMS:
                n = K.SHADER_NUMERIC_DIMS[prm.type]
                _vec_prop(col, prm, "default_vec", n, "Default")
                col.prop(prm, "animatable")
                for use, attr in (("use_minimum", "minimum"), ("use_maximum", "maximum")):
                    r = col.row(align=True)
                    r.prop(prm, use)
                    sub = r.row(align=True)
                    sub.enabled = getattr(prm, use)
                    _vec_prop(sub, prm, attr, n)
            elif prm.type == "BOOL":
                col.prop(prm, "default_bool")
            elif prm.type == "ENUM":
                col.prop(prm, "enum_values")
                col.prop(prm, "default_enum")
                from .materials import param_def_dict
                from ..core.validate import param_value_error
                definition = param_def_dict(prm, lambda _image, _uv: None)
                values = definition["values"]
                if (not values or any(not isinstance(value, str) or not value for value in values)
                        or len(values) != len(set(values)) or param_value_error(definition, definition["default"], None)):
                    col.label(text="Use unique nonempty JSON string values and a matching default", icon="ERROR")
            else:
                col.template_ID(prm, "default_image", open="image.open")
                col.prop(prm, "default_tex_coord")


# ==================================================================================================
# Add menu
# ==================================================================================================
class ADM_MT_add(bpy.types.Menu):
    bl_idname = "ADM_MT_add"
    bl_label = "ADM"

    def draw(self, context):
        lay = self.layout
        lay.operator("adm.create_model_root", icon="OUTLINER_OB_EMPTY")
        lay.operator("adm.create_scene", icon="SCENE_DATA")
        lay.separator()
        for shape, label, icon in (("BOX", "Box Collider", "MESH_CUBE"), ("SPHERE", "Sphere Collider", "MESH_UVSPHERE"),
                                   ("CAPSULE", "Capsule Collider", "MESH_CAPSULE")):
            op = lay.operator("adm.create_collider", text=label, icon=icon)
            op.shape, op.fit = shape, False
        lay.separator()
        lay.operator("adm.create_lod_group", icon="MOD_DECIM")
        lay.operator("adm.generate_lods", icon="MOD_DECIM")
        lay.operator("adm.create_attachment", icon="EMPTY_ARROWS")


def menu_add(self, context):
    self.layout.menu(ADM_MT_add.bl_idname, icon="MOD_BUILD")


SIDEBAR_PANELS = (ADM_PT_tools, ADM_PT_terrain_tools, ADM_PT_object, ADM_PT_vertex_colors,
                  ADM_PT_skeleton, ADM_PT_skel_roles, ADM_PT_skel_reference, ADM_PT_ik,
                  ADM_PT_skel_sockets, ADM_PT_skel_skin, ADM_PT_skel_anim, ADM_PT_skel_report,
                  ADM_PT_face, ADM_PT_expressions, ADM_PT_shaders, ADM_PT_animation, ADM_PT_validation)

CLASSES = (
    ADM_UL_lod_levels, ADM_UL_tint_palette, ADM_UL_face_bindings, ADM_UL_expressions,
    ADM_UL_expression_bindings, ADM_UL_ik_chains,
    ADM_UL_bone_roles, ADM_UL_libraries, ADM_UL_clips, ADM_UL_events, ADM_UL_report,
    ADM_UL_shader_defs, ADM_UL_shader_params,
    *SIDEBAR_PANELS,
    ADM_PT_object_properties, ADM_PT_bone_properties, ADM_PT_armature_properties, ADM_PT_material_properties,
    ADM_MT_add,
)


def set_sidebar_category(name):
    from .humanoid_wizard import SIDEBAR_PANELS as CHARACTER_PANELS

    brush_panel = getattr(bpy.types, "ADM_PT_channel_brush", None)
    brush_panels = (brush_panel,) if brush_panel is not None else ()
    panels = (*SIDEBAR_PANELS, *CHARACTER_PANELS, *brush_panels)
    children = [c for c in panels if getattr(c, "bl_parent_id", None)]
    parents = [c for c in panels if not getattr(c, "bl_parent_id", None)]
    for cls in children + parents:
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass
    for cls in parents + children:
        category = name or "ADM"
        if cls in CHARACTER_PANELS and category == "ADM":
            category = "ADM Character"
        cls.bl_category = category
        bpy.utils.register_class(cls)


def register():
    with ExitStack() as rollback:
        for c in CLASSES:
            bpy.utils.register_class(c)
            rollback.callback(bpy.utils.unregister_class, c)
        bpy.types.VIEW3D_MT_add.append(menu_add)
        rollback.callback(bpy.types.VIEW3D_MT_add.remove, menu_add)
        rollback.pop_all()


def unregister():
    bpy.types.VIEW3D_MT_add.remove(menu_add)
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
