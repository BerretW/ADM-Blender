"""Unreal FBX import wizard: review detected results, adjust them and batch export ADM / ADM_ANIM."""

import json
import os

import bpy
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, IntProperty, PointerProperty,
                       StringProperty)
from bpy_extras.io_utils import ImportHelper

from . import unreal_intake as intake
from . import unreal_materials as um

CATEGORY = "ADM Unreal"
STEPS = (
    ("SELECT", "1. Models", "Choose FBX files and directories"),
    ("TEXTURES", "2. Textures", "Review detected textures and materials"),
    ("SKELETON", "3. Skeleton", "Review skeleton analysis and animation targets"),
    ("SETTINGS", "4. Conversion", "Conversion settings"),
    ("VALIDATE", "5. Validate", "Dry run with full validation"),
    ("EXPORT", "6. Export", "Batch export ADM and ADM_ANIM"),
)
MATERIAL_CHANNELS = um.CHANNELS
_OVERRIDE = [("DEFAULT", "Default", "Use the global conversion setting")]


def _items(*values):
    return [(v, v.replace("_", " ").title(), "") for v in values]


class ADMUnrealSource(bpy.types.PropertyGroup):
    path: StringProperty(name="Path")


class ADMUnrealMaterial(bpy.types.PropertyGroup):
    asset: StringProperty()
    name: StringProperty(name="Material")
    set_name: StringProperty(name="Texture Set")
    note: StringProperty()
    packed_layout: StringProperty(
        name="Packed Channels", description="R,G,B meaning of the ORM/Packed texture, e.g. AO,ROUGHNESS,METALLIC")


for _channel in MATERIAL_CHANNELS:
    ADMUnrealMaterial.__annotations__[_channel.lower()] = StringProperty(name=_channel.title(),
                                                                         subtype="FILE_PATH")


class ADMUnrealAsset(bpy.types.PropertyGroup):
    path: StringProperty()
    root: StringProperty()
    stem: StringProperty()
    kind: StringProperty()
    include: BoolProperty(name="Include", default=True)
    status: StringProperty()
    skeleton: StringProperty()
    details: StringProperty()
    pose: EnumProperty(name="Pose", items=_OVERRIDE + _items("KEEP", "TPOSE"))
    facing: EnumProperty(name="Facing", items=_OVERRIDE + _items("AUTO", "KEEP", "ROTATE_180"))
    profile: EnumProperty(name="Profile", items=_OVERRIDE + _items("AUTO", "GENERIC"))
    anim_target: StringProperty(name="Animation Target", description="Model file name (without extension)")


class ADMUnrealState(bpy.types.PropertyGroup):
    step: EnumProperty(name="Step", items=STEPS)
    sources: CollectionProperty(type=ADMUnrealSource)
    source_index: IntProperty()
    assets: CollectionProperty(type=ADMUnrealAsset)
    asset_index: IntProperty()
    materials: CollectionProperty(type=ADMUnrealMaterial)
    output_dir: StringProperty(name="Output", subtype="DIR_PATH")
    texture_dir: StringProperty(name="Extra Textures", subtype="DIR_PATH",
                                description="Additional directory searched for textures")
    pose: EnumProperty(name="Pose", items=[
        ("KEEP", "Keep Bind Pose", "Keep the authored pose; A-pose characters use generic.v1"),
        ("TPOSE", "Convert to T-Pose", "Convert A-pose humanoids to the ADM T reference pose")])
    facing: EnumProperty(name="Facing", items=_items("AUTO", "KEEP", "ROTATE_180"))
    profile: EnumProperty(name="Profile", items=[("AUTO", "Auto", "humanoid.vrm1 when valid"),
                                                 ("GENERIC", "Generic", "Always generic.v1")])
    normal_convention: EnumProperty(name="Normal Maps", items=[("DIRECTX", "DirectX (Unreal)", ""),
                                                               ("OPENGL", "OpenGL", "")])
    animations: BoolProperty(name="Animations", default=True)
    binding: EnumProperty(name="Binding", items=_items("AUTO", "EXACT", "SEMANTIC", "BOTH"))
    root_motion: EnumProperty(name="Root Motion", items=_items("AUTO", "EXTRACT", "IN_PLACE", "IGNORE"))
    image_format: EnumProperty(name="Texture Format", items=_items("PRESERVE", "PNG", "AUTO", "KTX2", "DDS"))
    weight_limit: IntProperty(name="Weights per Vertex", default=4, min=1, max=8)
    display_bones: BoolProperty(name="Readable Bone Display", default=True)
    strict_textures: BoolProperty(name="Strict Textures", description="Fail on missing or ambiguous textures")
    overwrite: BoolProperty(name="Overwrite Outputs", default=True)
    report: StringProperty()


def _state(context):
    return context.scene.adm_unreal


def build_settings(state):
    """Wizard state -> intake.Settings, including per-asset and per-material edits."""
    overrides = {}
    for asset in state.assets:
        data = {k: getattr(asset, k) for k in ("pose", "facing", "profile") if getattr(asset, k) != "DEFAULT"}
        if asset.anim_target.strip():
            data["anim_target"] = asset.anim_target.strip()
        materials = {}
        for item in state.materials:
            if item.asset != asset.path:
                continue
            entry = {c: bpy.path.abspath(getattr(item, c.lower())) if getattr(item, c.lower()) else ""
                     for c in MATERIAL_CHANNELS}
            if item.packed_layout.strip():
                channel = "ORM" if entry["ORM"] and not entry["PACKED"] else "PACKED"
                entry["layouts"] = {channel: item.packed_layout.strip()}
            materials[item.name] = entry
        if materials:
            data["materials"] = materials
        if data:
            overrides[asset.stem] = data
    return intake.Settings(
        pose=state.pose, facing=state.facing, profile=state.profile, normal_convention=state.normal_convention,
        animations=state.animations, binding=state.binding, root_motion=state.root_motion,
        image_format=state.image_format, weight_limit=state.weight_limit, display_bones=state.display_bones,
        strict_textures=state.strict_textures, overwrite=state.overwrite,
        texture_dirs=[bpy.path.abspath(state.texture_dir)] if state.texture_dir else [], overrides=overrides)


def selected_files(state):
    return [(a.path, a.root) for a in state.assets if a.include and a.kind != "ERROR"]


def _skeleton_summary(info):
    if not info["skeletons"]:
        return "no skeleton"
    s = info["skeletons"][0]
    angle = "" if s["arm_angle"] is None else f", {s['pose']}-pose {s['arm_angle']}°"
    facing = {True: ", faces backwards (rotated 180°)", False: "", None: ""}[s["mirrored"]]
    return f"{s['variant']} · {s['bones']} bones · {s['mapped_roles']} roles{angle}{facing}"


def analyze(context, state):
    """Discover and inspect all sources; fills the asset and material lists."""
    paths = [bpy.path.abspath(s.path) for s in state.sources]
    files = intake.discover_fbx(paths)
    settings = build_settings(state)
    previous = {a.path: (a.include, a.pose, a.facing, a.profile, a.anim_target) for a in state.assets}
    state.assets.clear()
    state.materials.clear()
    wm = context.window_manager
    wm.progress_begin(0, max(len(files), 1))
    analyses = []
    for index, (path, root) in enumerate(files):
        wm.progress_update(index)
        asset = state.assets.add()
        asset.path, asset.root = path, root
        asset.stem = asset.name = os.path.splitext(os.path.basename(path))[0]
        if path in previous:
            asset.include, asset.pose, asset.facing, asset.profile, asset.anim_target = previous[path]
        try:
            info = intake.analyze_file(context, path, settings)
        except Exception as exc:
            asset.kind, asset.status, asset.details = "ERROR", "ERROR", str(exc)
            continue
        analyses.append(info)
        asset.kind = info["kind"]
        asset.skeleton = _skeleton_summary(info)
        asset.status = "OK"
        for name, found in info["materials"].items():
            item = state.materials.add()
            item.asset, item.name, item.set_name = path, name, found["set"] or ""
            notes = list(found["ambiguous"])
            if found["missing"]:
                notes.append("missing " + ", ".join(found["missing"]))
                asset.status = "REVIEW"
            if found["ambiguous"]:
                asset.status = "REVIEW"
            item.note = "; ".join(notes)
            for channel, value in found["maps"].items():
                setattr(item, channel.lower(), value)
            for channel, layout in found["layouts"].items():
                item.packed_layout = ",".join(layout) if not isinstance(layout, str) else layout
    wm.progress_end()
    report = {"unassigned_animations": []}
    models = [a for a in analyses if a["kind"] == "MODEL"]
    animations = [a for a in analyses if a["kind"] == "ANIMATION"]
    assigned = intake.assign_animations(models, animations, settings, report)
    by_path = {a.path: a for a in state.assets}
    for model_path, clips in assigned.items():
        by_path[model_path].details = f"{len(clips)} animation(s): " + ", ".join(c for _a, c in clips)
        for anim, clip_id in clips:
            by_path[anim["path"]].details = f"→ {by_path[model_path].stem} as '{clip_id}'"
    for item in report["unassigned_animations"]:
        by_path[item["source"]].status = "REVIEW"
        by_path[item["source"]].details = item["reason"]
    state.asset_index = 0
    return len(files)


def run(context, state, write):
    files = selected_files(state)
    if not files:
        raise intake.IntakeError("no assets selected; analyze the sources first")
    if not state.output_dir:
        raise intake.IntakeError("choose an output directory")
    settings = build_settings(state)
    output = bpy.path.abspath(state.output_dir)
    wm = context.window_manager
    wm.progress_begin(0, 100)
    try:
        report = intake.run_batch(context, [], output, settings, write=write, files=files,
                                  progress=lambda i, n, _t: wm.progress_update(int(100 * i / n)))
    finally:
        wm.progress_end()
    state.report = json.dumps(report, default=str)
    return report


class _Operator(bpy.types.Operator):
    bl_options = {"REGISTER", "INTERNAL"}

    def execute(self, context):
        try:
            return self.run(context, _state(context))
        except (intake.IntakeError, OSError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


class ADM_OT_unreal_add_sources(_Operator, ImportHelper):
    bl_idname = "adm.unreal_add_sources"
    bl_label = "Add FBX Files or Folder"
    bl_description = "Add Unreal FBX files; with nothing selected the current folder is added"

    filter_glob: StringProperty(default="*.fbx", options={"HIDDEN"})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={"HIDDEN", "SKIP_SAVE"})
    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})

    def run(self, context, state):
        names = [f.name for f in self.files if f.name]
        paths = [os.path.join(self.directory, n) for n in names] or [self.directory or self.filepath]
        existing = {os.path.normcase(s.path) for s in state.sources}
        for path in paths:
            path = os.path.normpath(path)
            if os.path.normcase(path) not in existing:
                item = state.sources.add()
                item.path = item.name = path
        if not state.output_dir:
            base = paths[0] if os.path.isdir(paths[0]) else os.path.dirname(paths[0])
            state.output_dir = os.path.join(os.path.dirname(os.path.normpath(base)),
                                            os.path.basename(os.path.normpath(base)) + "_ADM") + os.sep
        return {"FINISHED"}


class ADM_OT_unreal_clear_sources(_Operator):
    bl_idname = "adm.unreal_clear_sources"
    bl_label = "Clear"
    bl_description = "Remove sources and analysis results (files on disk are not touched)"

    def run(self, context, state):
        state.sources.clear()
        state.assets.clear()
        state.materials.clear()
        state.report = ""
        return {"FINISHED"}


class ADM_OT_unreal_analyze(_Operator):
    bl_idname = "adm.unreal_analyze"
    bl_label = "Analyze"
    bl_description = "Detect skeletons, textures and animation targets without changing the scene"

    def run(self, context, state):
        count = analyze(context, state)
        review = sum(1 for a in state.assets if a.status != "OK")
        self.report({"INFO"}, f"Analyzed {count} FBX file(s), {review} need review")
        if state.step == "SELECT":
            state.step = "TEXTURES"
        return {"FINISHED"}


class ADM_OT_unreal_step(_Operator):
    bl_idname = "adm.unreal_step"
    bl_label = "Wizard Step"

    delta: IntProperty()

    def run(self, context, state):
        keys = [s[0] for s in STEPS]
        state.step = keys[min(max(keys.index(state.step) + self.delta, 0), len(keys) - 1)]
        return {"FINISHED"}


class ADM_OT_unreal_review_import(_Operator):
    bl_idname = "adm.unreal_review_import"
    bl_label = "Import for Review"
    bl_description = ("Convert the selected model into the current scene so it can be inspected, edited with the "
                      "ADM tools and exported with File > Export > ADM")
    bl_options = {"REGISTER", "UNDO"}

    def run(self, context, state):
        if not 0 <= state.asset_index < len(state.assets) or state.assets[state.asset_index].kind != "MODEL":
            self.report({"ERROR"}, "Select a model")
            return {"CANCELLED"}
        asset = state.assets[state.asset_index]
        settings = build_settings(state)
        with intake.IsolatedNames(), intake.Transaction(context) as transaction:
            converted = intake.convert_model(context, asset.path, settings)
            transaction.keep()
        for obj in context.selected_objects:
            obj.select_set(False)
        converted.root.select_set(True)
        context.view_layer.objects.active = converted.root
        for message in converted.info["warnings"]:
            self.report({"WARNING"}, message)
        return {"FINISHED"}


class ADM_OT_unreal_validate(_Operator):
    bl_idname = "adm.unreal_validate"
    bl_label = "Validate All"
    bl_description = "Convert and validate every included asset without writing ADM files"

    def run(self, context, state):
        report = run(context, state, write=False)
        self.report({"WARNING" if intake.report_failed(report) else "INFO"}, f"Validation: {report['summary']}")
        return {"FINISHED"}


class ADM_OT_unreal_export(_Operator):
    bl_idname = "adm.unreal_export"
    bl_label = "Batch Export ADM"
    bl_description = "Convert all included assets and write .adm / .adm_anim files plus a JSON report"

    def run(self, context, state):
        report = run(context, state, write=True)
        self.report({"WARNING" if intake.report_failed(report) else "INFO"}, f"Export: {report['summary']}")
        return {"FINISHED"}


class ADM_OT_unreal_open_wizard(bpy.types.Operator):
    bl_idname = "adm.unreal_open_wizard"
    bl_label = "Unreal FBX Wizard"
    bl_description = "Show the Unreal FBX import wizard in the 3D View sidebar"

    def execute(self, context):
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == "VIEW_3D":
                    area.spaces.active.show_region_ui = True
                    for region in area.regions:
                        if region.type == "UI":
                            try:
                                region.active_panel_category = CATEGORY
                            except (AttributeError, TypeError):
                                pass
                            region.tag_redraw()
        _state(context).step = "SELECT"
        self.report({"INFO"}, f"The wizard is in the 3D View sidebar (N), tab '{CATEGORY}'")
        return {"FINISHED"}


class ADM_UL_unreal_assets(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        row = layout.row(align=True)
        row.prop(item, "include", text="")
        icons = {"MODEL": "MESH_DATA", "ANIMATION": "ACTION", "ERROR": "ERROR"}
        row.label(text=item.stem, icon=icons.get(item.kind, "QUESTION"))
        if item.status != "OK":
            row.label(text="", icon="ERROR")


def _draw_wrapped(layout, text, icon="NONE", width=48):
    words, line = text.split(), ""
    for word in words:
        if line and len(line) + len(word) + 1 > width:
            layout.label(text=line, icon=icon)
            line, icon = word, "BLANK1" if icon != "NONE" else "NONE"
        else:
            line = f"{line} {word}".strip()
    if line:
        layout.label(text=line, icon=icon)


def _draw_asset_list(layout, state):
    layout.template_list("ADM_UL_unreal_assets", "", state, "assets", state, "asset_index", rows=5)
    if 0 <= state.asset_index < len(state.assets):
        return state.assets[state.asset_index]
    return None


def _draw_report(layout, state):
    if not state.report:
        return
    report = json.loads(state.report)
    box = layout.box()
    box.label(text="Dry run" if report["dry_run"] else "Exported", icon="INFO")
    box.label(text=", ".join(f"{k}: {v}" for k, v in sorted(report["summary"].items())))
    for asset in report["assets"]:
        if asset["status"] == "OK" and not asset["warnings"]:
            continue
        column = box.column(align=True)
        column.label(text=f"{asset['status']}  {os.path.basename(asset['source'])}",
                     icon="ERROR" if asset["errors"] else "DOT")
        for message in asset["errors"]:
            _draw_wrapped(column, message, "CANCEL")
        for message in asset["warnings"][:4]:
            _draw_wrapped(column, message, "ERROR")
        if len(asset["warnings"]) > 4:
            column.label(text=f"+{len(asset['warnings']) - 4} warnings in the JSON report")
    for item in report["unassigned_animations"]:
        _draw_wrapped(box, f"{os.path.basename(item['source'])}: {item['reason']}", "ACTION")


class ADM_PT_unreal_wizard(bpy.types.Panel):
    bl_idname = "ADM_PT_unreal_wizard"
    bl_label = "Unreal FBX → ADM"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = CATEGORY

    def draw(self, context):
        layout, state = self.layout, _state(context)
        layout.prop(state, "step", text="")
        getattr(self, "draw_" + state.step.lower())(context, layout, state)
        row = layout.row(align=True)
        row.operator("adm.unreal_step", text="Back", icon="TRIA_LEFT").delta = -1
        row.operator("adm.unreal_step", text="Next", icon="TRIA_RIGHT").delta = 1

    def draw_select(self, context, layout, state):
        row = layout.row(align=True)
        row.operator("adm.unreal_add_sources", icon="FILE_FOLDER")
        row.operator("adm.unreal_clear_sources", text="", icon="TRASH")
        for source in state.sources:
            layout.label(text=source.path, icon="FILE_FOLDER" if os.path.isdir(source.path) else "FILE")
        layout.prop(state, "texture_dir")
        layout.prop(state, "output_dir")
        column = layout.column()
        column.enabled = bool(state.sources)
        column.operator("adm.unreal_analyze", icon="VIEWZOOM")

    def draw_textures(self, context, layout, state):
        asset = _draw_asset_list(layout, state)
        layout.prop(state, "normal_convention")
        layout.prop(state, "texture_dir")
        layout.operator("adm.unreal_analyze", text="Detect Again", icon="FILE_REFRESH")
        if asset is None:
            return
        materials = [m for m in state.materials if m.asset == asset.path]
        if not materials:
            layout.label(text="No materials")
        for item in materials:
            box = layout.box()
            box.label(text=item.name, icon="MATERIAL")
            if item.set_name:
                box.label(text=f"Texture set: {item.set_name}")
            if item.note:
                _draw_wrapped(box, item.note, "ERROR")
            for channel in MATERIAL_CHANNELS:
                box.prop(item, channel.lower())
            box.prop(item, "packed_layout")

    def draw_skeleton(self, context, layout, state):
        asset = _draw_asset_list(layout, state)
        if asset is None:
            layout.label(text="Analyze the sources first")
            return
        box = layout.box()
        _draw_wrapped(box, asset.skeleton or asset.kind.title())
        if asset.details:
            _draw_wrapped(box, asset.details)
        if asset.kind == "MODEL":
            if "A-pose" in asset.skeleton and state.pose == "KEEP" and asset.pose != "TPOSE":
                _draw_wrapped(box, "A-pose: choose pose TPOSE to export humanoid.vrm1", "INFO")
            for name in ("pose", "facing", "profile"):
                box.prop(asset, name)
            box.operator("adm.unreal_review_import", icon="IMPORT")
        elif asset.kind == "ANIMATION":
            box.prop(asset, "anim_target")

    def draw_settings(self, context, layout, state):
        column = layout.column()
        column.use_property_split = True
        column.use_property_decorate = False
        for name in ("pose", "facing", "profile", "weight_limit", "display_bones", "animations"):
            column.prop(state, name)
        sub = column.column()
        sub.enabled = state.animations
        sub.prop(state, "binding")
        sub.prop(state, "root_motion")
        for name in ("image_format", "strict_textures", "overwrite", "output_dir"):
            column.prop(state, name)

    def draw_validate(self, context, layout, state):
        layout.label(text=f"{len(selected_files(state))} file(s) selected")
        layout.operator("adm.unreal_validate", icon="CHECKMARK")
        _draw_report(layout, state)

    def draw_export(self, context, layout, state):
        layout.label(text=f"{len(selected_files(state))} file(s) selected")
        layout.prop(state, "output_dir")
        layout.operator("adm.unreal_export", icon="EXPORT")
        _draw_report(layout, state)


CLASSES = (ADMUnrealSource, ADMUnrealMaterial, ADMUnrealAsset, ADMUnrealState, ADM_OT_unreal_add_sources,
           ADM_OT_unreal_clear_sources, ADM_OT_unreal_analyze, ADM_OT_unreal_step, ADM_OT_unreal_review_import,
           ADM_OT_unreal_validate, ADM_OT_unreal_export, ADM_OT_unreal_open_wizard, ADM_UL_unreal_assets,
           ADM_PT_unreal_wizard)


def _menu_import(self, _context):
    self.layout.operator("adm.unreal_open_wizard", text="Unreal FBX → ADM Wizard")


def _command(argv):
    from . import unreal_cli
    return unreal_cli.main(argv)


def register():
    from contextlib import ExitStack
    with ExitStack() as rollback:
        for cls in CLASSES:
            bpy.utils.register_class(cls)
            rollback.callback(bpy.utils.unregister_class, cls)
        bpy.types.Scene.adm_unreal = PointerProperty(type=ADMUnrealState)
        rollback.callback(delattr, bpy.types.Scene, "adm_unreal")
        bpy.types.TOPBAR_MT_file_import.append(_menu_import)
        rollback.callback(bpy.types.TOPBAR_MT_file_import.remove, _menu_import)
        global _command_handle
        _command_handle = bpy.utils.register_cli_command("adm_unreal_convert", _command)
        rollback.callback(_unregister_command)
        rollback.pop_all()


_command_handle = None


def _unregister_command():
    global _command_handle
    if _command_handle is not None:
        bpy.utils.unregister_cli_command(_command_handle)
        _command_handle = None


def unregister():
    _unregister_command()
    bpy.types.TOPBAR_MT_file_import.remove(_menu_import)
    del bpy.types.Scene.adm_unreal
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
