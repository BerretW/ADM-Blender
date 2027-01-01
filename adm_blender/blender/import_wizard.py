"""Guided model import: pick files, read what will happen, press Convert.

Written for users who know neither Blender nor ADM: analysis, settings and the output folder are
automatic, every step is explained and problems come with a one-click fix. All manual settings stay
available under "All Settings".
"""

import json
import os

import bpy
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty,
                       StringProperty)
from bpy_extras.io_utils import ImportHelper

from . import import_advice as advice
from . import unreal_intake as intake
from . import unreal_materials as um
from . import unreal_rules as rules

CATEGORY = "ADM Import"
MODEL_EXTENSIONS = tuple(ext for extensions in intake.FORMATS.values() for ext in extensions)
_OVERRIDE = [("DEFAULT", "Default", "Use the setting for all models")]
_FIXES = ("TURN", "FLIP_NORMALS", "KEEP_POSE", "TPOSE", "SCALE_DOWN", "SCALE_UP")


def _items(*values):
    return [(v, v.replace("_", " ").title(), "") for v in values]


def _state(context):
    return context.scene.adm_import


# --------------------------------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------------------------------
_updates_blocked = 0


class _quiet:
    """Suppress property update callbacks while the wizard fills its own lists."""

    def __enter__(self):
        global _updates_blocked
        _updates_blocked += 1

    def __exit__(self, *_exc):
        global _updates_blocked
        _updates_blocked -= 1


def _changed(_self, context):
    if not _updates_blocked:
        refresh(_state(context))


def _material_changed(self, context):
    if not _updates_blocked:
        self.edited = True
        refresh(_state(context))


class ADMImportSource(bpy.types.PropertyGroup):
    path: StringProperty(name="Path")
    analyzed: BoolProperty()


class ADMImportMaterial(bpy.types.PropertyGroup):
    asset: StringProperty()
    name: StringProperty(name="Material")
    edited: BoolProperty(description="Changed by the user; otherwise textures are detected again on export")
    packed_layout: StringProperty(
        name="Packed Channels", update=_material_changed,
        description="R,G,B meaning of the ORM/Packed texture, e.g. AO,ROUGHNESS,METALLIC")


for _channel in um.CHANNELS:
    ADMImportMaterial.__annotations__[_channel.lower()] = StringProperty(
        name=_channel.title(), subtype="FILE_PATH", update=_material_changed)


class ADMImportAsset(bpy.types.PropertyGroup):
    path: StringProperty()
    root: StringProperty()
    stem: StringProperty()
    include: BoolProperty(name="Convert", description="Convert this file", default=True, update=_changed)
    kind: StringProperty()
    state: StringProperty()
    info: StringProperty(description="Analysis result (JSON)")
    error: StringProperty()
    advice: StringProperty(description="Explanation shown in the wizard (JSON)")
    output: StringProperty()
    converted: BoolProperty()
    pose: EnumProperty(name="Pose", items=_OVERRIDE + _items("KEEP", "TPOSE"), update=_changed)
    facing: EnumProperty(name="Facing", items=_OVERRIDE + _items("AUTO", "KEEP", "ROTATE_180"), update=_changed)
    profile: EnumProperty(name="Profile", items=_OVERRIDE + _items("AUTO", "GENERIC"), update=_changed)
    normal_convention: EnumProperty(name="Normal Maps", items=_OVERRIDE + _items("DIRECTX", "OPENGL"),
                                    update=_changed)
    scale: FloatProperty(name="Size Factor", description="0 corrects obvious unit mistakes automatically",
                         min=0.0, precision=4, update=_changed)
    anim_target: StringProperty(name="Model", description="Model this animation belongs to", update=_changed)


class ADMImportState(bpy.types.PropertyGroup):
    sources: CollectionProperty(type=ADMImportSource)
    texture_dirs: CollectionProperty(type=ADMImportSource)
    assets: CollectionProperty(type=ADMImportAsset)
    asset_index: IntProperty()
    materials: CollectionProperty(type=ADMImportMaterial)
    notes: StringProperty()
    existing: IntProperty()
    report: StringProperty()
    show_advanced: BoolProperty(name="All Settings", description="Show every setting. Not needed normally")
    output_dir: StringProperty(name="Save To", subtype="DIR_PATH", update=_changed,
                               description="Folder for the converted files. Your original files are never changed")
    pose: EnumProperty(name="Pose", default="TPOSE", update=_changed, items=[
        ("KEEP", "Keep Bind Pose", "Keep the authored pose; A-pose characters use generic.v1"),
        ("TPOSE", "Convert to T-Pose", "Convert A-pose humanoids to the ADM T reference pose")])
    facing: EnumProperty(name="Facing", items=_items("AUTO", "KEEP", "ROTATE_180"), update=_changed)
    profile: EnumProperty(name="Profile", update=_changed, items=[
        ("AUTO", "Auto", "humanoid.vrm1 when valid"), ("GENERIC", "Generic", "Always generic.v1")])
    normal_convention: EnumProperty(name="Normal Maps", update=_changed, items=[
        ("AUTO", "Detect", "File name, image content, then the usual type of the file format"),
        ("DIRECTX", "DirectX", "Green channel points down (Unreal)"),
        ("OPENGL", "OpenGL", "Green channel points up (glTF, ADM)")])
    animations: BoolProperty(name="Animations", default=True, update=_changed)
    binding: EnumProperty(name="Binding", items=_items("AUTO", "EXACT", "SEMANTIC", "BOTH"))
    root_motion: EnumProperty(name="Root Motion", items=_items("AUTO", "EXTRACT", "IN_PLACE", "IGNORE"))
    image_format: EnumProperty(name="Texture Format", items=_items("PRESERVE", "PNG", "AUTO", "KTX2", "DDS"))
    weight_limit: IntProperty(name="Weights per Vertex", default=4, min=1, max=8)
    display_bones: BoolProperty(name="Readable Bone Display", default=True)
    strict_textures: BoolProperty(name="Strict Textures", description="Fail on missing or ambiguous textures")
    overwrite: BoolProperty(name="Replace Earlier Results", default=True, update=_changed)


def build_settings(state):
    """Wizard state -> intake.Settings; only values the user changed become overrides."""
    paths = {a.name: a.path for a in state.assets}
    overrides = {}
    for asset in state.assets:
        data = {k: getattr(asset, k) for k in ("pose", "facing", "profile", "normal_convention")
                if getattr(asset, k) != "DEFAULT"}
        if asset.scale:
            data["scale"] = asset.scale
        if asset.anim_target in paths:
            data["anim_target"] = paths[asset.anim_target]
        materials = {}
        for item in state.materials:
            if item.asset != asset.path or not item.edited:
                continue
            entry = {c: bpy.path.abspath(getattr(item, c.lower())) if getattr(item, c.lower()) else ""
                     for c in um.CHANNELS}
            if item.packed_layout.strip():
                channel = "ORM" if entry["ORM"] and not entry["PACKED"] else "PACKED"
                entry["layouts"] = {channel: item.packed_layout.strip()}
            materials[item.name] = entry
        if materials:
            data["materials"] = materials
        if data:
            overrides[asset.path] = data
    return intake.Settings(
        pose=state.pose, facing=state.facing, profile=state.profile, normal_convention=state.normal_convention,
        animations=state.animations, binding=state.binding, root_motion=state.root_motion,
        image_format=state.image_format, weight_limit=state.weight_limit, display_bones=state.display_bones,
        strict_textures=state.strict_textures, overwrite=state.overwrite, auto_target=True,
        texture_dirs=[bpy.path.abspath(d.path) for d in state.texture_dirs], overrides=overrides)


def selected_assets(state):
    return [a for a in state.assets if a.include and a.state != advice.BLOCKED]


def active_asset(state):
    return state.assets[state.asset_index] if 0 <= state.asset_index < len(state.assets) else None


def _materials_of(state, asset, info, settings):
    """Detected materials with the user's edits."""
    result = dict(info["materials"])
    for item in state.materials:
        if item.asset != asset.path or not item.edited:
            continue
        maps = {c: bpy.path.abspath(getattr(item, c.lower())) for c in um.CHANNELS if getattr(item, c.lower())}
        entry = {"maps": maps, "ambiguous": [], "missing": [] if "BASE" in maps else ["BASE"], "embedded": False}
        if os.path.isfile(maps.get("NORMAL", "")):
            entry["normal"] = intake.resolve_normal(asset.path, entry, settings)
        result[item.name] = entry
    return result


def refresh(state):
    """Recompute explanations, states and output paths after any change (no files are imported)."""
    settings = build_settings(state)
    infos = {a.path: json.loads(a.info) for a in state.assets if a.info}
    usable = [infos[a.path] for a in state.assets if a.path in infos and a.include]
    models = [i for i in usable if i["kind"] == "MODEL"]
    animations = [i for i in usable if i["kind"] == "ANIMATION" or i["animated"]]
    problems = {"unassigned_animations": []}
    assigned = intake.assign_animations(models, animations, settings, problems)
    problem = {i["source"]: i["reason"] for i in problems["unassigned_animations"]}
    names = {a.path: a.name for a in state.assets}
    target = {anim["path"]: names[model] for model, clips in assigned.items() for anim, _clip, _take in clips}
    with _quiet():
        for asset in state.assets:
            info = infos.get(asset.path)
            if info is None:
                result = {"state": advice.BLOCKED, "title": "Can't be converted", "plan": [], "tweaks": [],
                          "issues": [{"text": advice.explain_error(asset.error), "fix": "", "button": "",
                                      "material": ""}]}
            elif info["kind"] == "ANIMATION" and not asset.include:
                result = {"state": advice.READY, "title": "Animation", "issues": [], "tweaks": [],
                          "plan": ["It isn't ticked, so it is left out."]}
            else:
                own = settings.for_asset(asset.path)
                materials = _materials_of(state, asset, info, own)
                if own.normal_convention != "AUTO":
                    materials = {k: {**m, "normal": {"convention": own.normal_convention, "certain": True}}
                                 if m.get("normal") else m for k, m in materials.items()}
                result = advice.describe(
                    info, pose=own.pose, facing=own.facing, profile=own.profile, scale=own.scale,
                    materials=materials, clips=[c for _a, c, _t in assigned.get(asset.path, ())],
                    target=target.get(asset.path, ""), problem=problem.get(asset.path, ""),
                    animations=state.animations)
            asset.state, asset.advice = result["state"], json.dumps(result)
        _refresh_outputs(state)


def _refresh_outputs(state):
    state.existing = 0
    if not state.output_dir:
        return
    chosen = selected_assets(state)
    directories = intake.output_directories([(a.path, a.root) for a in chosen], bpy.path.abspath(state.output_dir))
    for asset in chosen:
        asset.output = os.path.join(directories[asset.path], asset.stem + ".adm") if asset.kind == "MODEL" else ""
        state.existing += bool(asset.output) and os.path.isfile(asset.output)


# --------------------------------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------------------------------
class _Job:
    def __init__(self, title, steps):
        self.title, self.steps = title, steps
        self.done, self.total, self.text = 0, 1, ""


_job = None  # runtime only; never stored in the file


def _analysis(context, only):
    """Generator looking at new files (and again at the paths in ``only``) and filling the lists."""
    state = _state(context)
    found = intake.discover([bpy.path.abspath(s.path) for s in state.sources])
    settings = build_settings(state)
    analyses = {}
    for asset in state.assets:
        if asset.info and asset.path not in only:
            info = json.loads(asset.info)
            if os.path.isfile(asset.path) and info["modified"] == os.path.getmtime(asset.path):
                analyses[asset.path] = info
    failures = {}
    pending = [f for f in found.files if f[0] not in analyses]
    yield from intake.analyze_all(context, pending, settings, analyses, failures)
    _fill(_state(context), found, analyses, failures)


def _unique_name(path, names):
    stem = os.path.splitext(os.path.basename(path))[0]
    name, index = stem, 2
    if name in names:
        name = f"{stem} ({os.path.basename(os.path.dirname(path))})"
    while name in names:
        name, index = f"{stem} ({index})", index + 1
    return name


def _fill(state, found, analyses, failures):
    kept = ("include", "pose", "facing", "profile", "normal_convention", "scale", "anim_target")
    previous = {a.path: {k: getattr(a, k) for k in kept} for a in state.assets}
    fields = ("packed_layout", *(c.lower() for c in um.CHANNELS))
    edited = {(m.asset, m.name): {k: getattr(m, k) for k in fields} for m in state.materials if m.edited}
    notes = [list(note) for note in advice.unsupported(found.others)]
    if found.duplicates:
        used = ", ".join(os.path.basename(better) for _path, better in found.duplicates[:3])
        notes.append([advice.count(len(found.duplicates), "file") + " skipped",
                      "The same model is there in two formats. Used instead: " + used
                      + (" and more." if len(found.duplicates) > 3 else ".")])
    with _quiet():
        state.assets.clear()
        state.materials.clear()
        state.report = ""
        state.notes = json.dumps(notes)
        names = set()
        for path, root in found.files:
            asset = state.assets.add()
            asset.path, asset.root = path, root
            asset.stem = os.path.splitext(os.path.basename(path))[0]
            asset.name = _unique_name(path, names)
            names.add(asset.name)
            for key, value in previous.get(path, {}).items():
                setattr(asset, key, value)
            if path not in analyses:
                asset.kind, asset.error = "ERROR", failures.get(path, "")
                continue
            info = analyses[path]
            asset.kind, asset.info = info["kind"], json.dumps(info)
            for material, entry in info["materials"].items():
                item = state.materials.add()
                item.asset, item.name = path, material
                for channel, value in entry["maps"].items():
                    setattr(item, channel.lower(), value)
                for layout in entry["layouts"].values():
                    item.packed_layout = layout if isinstance(layout, str) else ",".join(layout)
                if (path, material) in edited:
                    item.edited = True
                    for key, value in edited[path, material].items():
                        setattr(item, key, value)
        for source in state.sources:
            source.analyzed = True
    refresh(state)
    state.asset_index = next((i for i, a in enumerate(state.assets) if a.state != advice.READY), 0)


def _drop_new_sources(state):
    for index in reversed(range(len(state.sources))):
        if not state.sources[index].analyzed:
            state.sources.remove(index)
    if not state.sources:
        with _quiet():
            state.output_dir = ""


def _conversion(context, write):
    """Generator converting the selected files and storing the report."""
    state = _state(context)
    chosen = selected_assets(state)
    if not any(a.kind == "MODEL" for a in chosen):
        raise intake.IntakeError("Nothing to convert. Tick at least one model in the list.")
    if not state.output_dir:
        raise intake.IntakeError("Choose the folder the converted files are saved to.")
    analyses = {a.path: json.loads(a.info) for a in chosen}
    report = yield from intake.batch(context, [(a.path, a.root) for a in chosen],
                                     bpy.path.abspath(state.output_dir), build_settings(state), write, analyses)
    state = _state(context)
    done = {a["source"] for a in report["assets"] if a["status"] != "FAILED"}
    done |= {clip["source"] for a in report["assets"] for clip in a.get("animations", ())}
    with _quiet():
        state.report = json.dumps(report, default=str)
        for asset in state.assets:
            asset.converted = asset.path in done
    _refresh_outputs(state)
    state.asset_index = next((i for i, a in enumerate(state.assets) if a.converted and a.kind == "MODEL"), 0)


def _redraw(context):
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


class _Operator:
    bl_options = {"REGISTER", "INTERNAL"}

    def execute(self, context):
        try:
            return self.run(context, _state(context))
        except (intake.IntakeError, OSError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


class _JobOperator:
    """Runs a generator step by step with a progress bar and Esc; synchronous without a window.

    UNDO keeps the importers called inside from pushing their own undo steps.
    """
    bl_options = {"REGISTER", "UNDO"}
    title = ""

    def finished(self, context):
        return None

    def cancelled(self, context):
        return None

    @classmethod
    def poll(cls, _context):
        return _job is None

    def execute(self, context):
        try:
            for _step in self.steps(context):
                pass
        except (intake.IntakeError, OSError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            self.cancelled(context)
            return {"CANCELLED"}
        self.finished(context)
        return {"FINISHED"}

    def invoke(self, context, _event):
        global _job
        if bpy.app.background or context.window is None:
            return self.execute(context)
        _job = _Job(self.title, self.steps(context))
        self._timer = context.window_manager.event_timer_add(0.01, window=context.window)
        context.window_manager.modal_handler_add(self)
        show_wizard(context)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type == "ESC":
            _job.steps.close()
            self._end(context)
            self.cancelled(context)
            self.report({"INFO"}, "Stopped")
            return {"CANCELLED"}
        if event.type != "TIMER":
            return {"RUNNING_MODAL"}
        try:
            _job.done, _job.total, _job.text = next(_job.steps)
        except StopIteration:
            self._end(context)
            self.finished(context)
            return {"FINISHED"}
        except Exception as exc:
            self._end(context)
            self.cancelled(context)
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        _redraw(context)
        return {"RUNNING_MODAL"}

    def _end(self, context):
        global _job
        _job = None
        context.window_manager.event_timer_remove(self._timer)
        _redraw(context)

    def cancel(self, context):
        self._end(context)


class ADM_OT_import_analyze(_JobOperator, bpy.types.Operator):
    bl_idname = "adm.import_analyze"
    bl_label = "Look Again"
    bl_description = "Look at the chosen files again, for example after you changed or added textures"
    title = "Looking at your files"

    scope: EnumProperty(items=_items("NEW", "PROBLEMS", "ALL"), default="ALL", options={"HIDDEN", "SKIP_SAVE"})

    def steps(self, context):
        again = {a.path for a in _state(context).assets
                 if self.scope == "ALL" or (self.scope == "PROBLEMS" and a.state != advice.READY)}
        return _analysis(context, again)

    def finished(self, context):
        state = _state(context)
        if not state.assets and not json.loads(state.notes or "[]"):
            self.report({"WARNING"}, "No 3D models were found there")
            state.sources.clear()
            with _quiet():
                state.output_dir = ""

    def cancelled(self, context):
        _drop_new_sources(_state(context))


class ADM_OT_import_convert(_JobOperator, bpy.types.Operator):
    bl_idname = "adm.import_convert"
    bl_label = "Convert"
    bl_description = "Convert the ticked files and save them to the output folder"
    title = "Converting"

    dry_run: BoolProperty(name="Only Test", options={"HIDDEN", "SKIP_SAVE"})

    def steps(self, context):
        return _conversion(context, not self.dry_run)

    def finished(self, context):
        summary = advice.summarize(json.loads(_state(context).report))
        self.report({"WARNING" if summary["failed"] else "INFO"}, summary["title"])


# --------------------------------------------------------------------------------------------------
# choosing files
# --------------------------------------------------------------------------------------------------
def add_sources(state, paths):
    """Add files or folders; the output folder is set next to the first one."""
    existing = {os.path.normcase(s.path) for s in state.sources}
    paths = [os.path.normpath(p) for p in paths]
    for path in paths:
        if os.path.normcase(path) not in existing:
            existing.add(os.path.normcase(path))
            item = state.sources.add()
            item.path = item.name = path
    if not state.output_dir and paths:
        folder = paths[0] if os.path.isdir(paths[0]) else os.path.dirname(paths[0])
        parent, name = os.path.split(folder)
        with _quiet():
            state.output_dir = os.path.join(parent, (name or "Models") + "_ADM") + os.sep


def _start_analysis(scope):
    bpy.ops.adm.import_analyze("EXEC_DEFAULT" if bpy.app.background else "INVOKE_DEFAULT", scope=scope)


class ADM_OT_import_files(_Operator, bpy.types.Operator, ImportHelper):
    bl_idname = "adm.import_files"
    bl_label = "Choose Models"
    bl_description = ("Choose one or more 3D models (FBX, GLB, glTF, OBJ, STL, PLY, USD), with their animation "
                      "files if they have any. Everything else is done for you")

    filter_glob: StringProperty(default=";".join("*" + e for e in (*MODEL_EXTENSIONS, *advice.UNSUPPORTED)),
                                options={"HIDDEN"})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={"HIDDEN", "SKIP_SAVE"})
    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        if any(f.name for f in self.files):  # dropped into the window
            return self.execute(context)
        return super().invoke(context, event)

    def draw(self, _context):
        column = self.layout.column()
        for line in ("Select your 3D models.", "Hold Ctrl or Shift to select more.", "",
                     "Select animation files too,", "they are matched to the models.", "",
                     "Textures are found by themselves."):
            column.label(text=line)

    def run(self, context, state):
        paths = [os.path.join(self.directory, f.name) for f in self.files if f.name] or [self.filepath]
        if not all(map(os.path.exists, paths)):
            raise intake.IntakeError("Select at least one file in the file browser.")
        add_sources(state, paths)
        _start_analysis("NEW")
        return {"FINISHED"}


class ADM_OT_import_folder(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_folder"
    bl_label = "Use This Folder"
    bl_description = "Choose a folder; every model and animation in it and its subfolders is used"

    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})
    filter_folder: BoolProperty(default=True, options={"HIDDEN"})

    def invoke(self, context, _event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def draw(self, _context):
        column = self.layout.column()
        for line in ("Open the folder with your models", "and press Use This Folder.", "",
                     "Subfolders are included."):
            column.label(text=line)

    def run(self, context, state):
        if not os.path.isdir(self.directory):
            raise intake.IntakeError("Choose a folder.")
        add_sources(state, [self.directory])
        _start_analysis("NEW")
        return {"FINISHED"}


class ADM_OT_import_reset(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_reset"
    bl_label = "Start Over"
    bl_description = "Clear the list and start with other files. Files on your disk are not touched"

    def run(self, context, state):
        for collection in (state.sources, state.texture_dirs, state.assets, state.materials):
            collection.clear()
        with _quiet():
            state.report = state.notes = state.output_dir = ""
        return {"FINISHED"}


class ADM_OT_import_back(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_back"
    bl_label = "Back to the List"
    bl_description = "Return to the chosen files to change something and convert again"

    def run(self, context, state):
        state.report = ""
        refresh(state)
        return {"FINISHED"}


# --------------------------------------------------------------------------------------------------
# fixes
# --------------------------------------------------------------------------------------------------
def _apply_fix(asset, fix, state):
    info = json.loads(asset.info)
    own = build_settings(state).for_asset(asset.path)
    if fix == "TURN":
        mirrored = any(s["mirrored"] for s in info["skeletons"])
        turned = own.facing == "ROTATE_180" or (own.facing == "AUTO" and mirrored)
        asset.facing = "KEEP" if turned else "ROTATE_180"
    elif fix == "FLIP_NORMALS":
        found = [m["normal"]["convention"] for m in _materials_of(state, asset, info, own).values()
                 if m.get("normal")]
        current = own.normal_convention if own.normal_convention != "AUTO" else (found or ["DIRECTX"])[0]
        asset.normal_convention = "OPENGL" if current == "DIRECTX" else "DIRECTX"
    elif fix in ("KEEP_POSE", "TPOSE"):
        asset.pose = "KEEP" if fix == "KEEP_POSE" else "TPOSE"
    elif fix in ("SCALE_DOWN", "SCALE_UP"):
        asset.scale = (own.scale or info["auto_scale"]) * (0.01 if fix == "SCALE_DOWN" else 100.0)


def _with_fix(state, fix):
    """Assets with a note offering this fix."""
    return [a for a in state.assets
            if any(i["fix"] == fix for i in json.loads(a.advice or "{}").get("issues", ()))]


class ADM_OT_import_fix(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_fix"
    bl_label = "Fix"

    fix: EnumProperty(items=_items(*_FIXES), options={"HIDDEN"})
    everywhere: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, _context, properties):
        return {
            "TURN": "Turn the model by half a turn, so its front is at the front",
            "FLIP_NORMALS": "Use this when dents look like bumps",
            "KEEP_POSE": "Leave the arms as they are in the file. Shared animations won't fit then",
            "TPOSE": "Raise the arms to the sides, so shared animations fit",
            "SCALE_DOWN": "Make the model 100 times smaller",
            "SCALE_UP": "Make the model 100 times larger",
        }[properties.fix] + (". Applies to every model with this note" if properties.everywhere else "")

    def run(self, context, state):
        asset = active_asset(state)
        targets = _with_fix(state, self.fix) if self.everywhere else [asset] if asset and asset.info else []
        if not targets:
            raise intake.IntakeError("Select a model in the list first.")
        with _quiet():
            for item in targets:
                _apply_fix(item, self.fix, state)
        refresh(state)
        return {"FINISHED"}


class ADM_OT_import_pick_texture(_Operator, bpy.types.Operator, ImportHelper):
    bl_idname = "adm.import_pick_texture"
    bl_label = "Use This Texture"
    bl_description = ("Choose the main colour texture of this material. Its other textures (relief, roughness, "
                      "metal) are added by themselves when they have a matching name")

    filter_glob: StringProperty(default=";".join("*" + e for e in rules.IMAGE_EXTENSIONS), options={"HIDDEN"})
    material: StringProperty(options={"HIDDEN"})

    def run(self, context, state):
        asset = active_asset(state)
        item = next((m for m in state.materials if asset and m.asset == asset.path and m.name == self.material), None)
        if item is None or not os.path.isfile(self.filepath):
            raise intake.IntakeError("Choose a texture file.")
        found = um.maps_for_texture(self.filepath)
        with _quiet():
            for channel in um.CHANNELS:
                setattr(item, channel.lower(), found["maps"].get(channel, ""))
            item.packed_layout = next((",".join(v) for v in found["layouts"].values()), "")
            item.edited = True
        refresh(state)
        return {"FINISHED"}


class ADM_OT_import_texture_folder(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_texture_folder"
    bl_label = "Search Here"
    bl_description = "Choose the folder that holds the textures. Missing ones are searched there by name"

    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})
    filter_folder: BoolProperty(default=True, options={"HIDDEN"})
    filter_image: BoolProperty(default=True, options={"HIDDEN"})

    def invoke(self, context, _event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def run(self, context, state):
        if not os.path.isdir(self.directory):
            raise intake.IntakeError("Choose a folder.")
        state.texture_dirs.add().path = os.path.normpath(self.directory)
        _start_analysis("PROBLEMS")
        return {"FINISHED"}


class ADM_OT_import_next_problem(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_next_problem"
    bl_label = "Next One to Check"
    bl_description = "Select the next file in the list that needs your attention"

    def run(self, context, state):
        total = len(state.assets)
        for step in range(1, total + 1):
            index = (state.asset_index + step) % total
            if state.assets[index].state != advice.READY:
                state.asset_index = index
                break
        return {"FINISHED"}


# --------------------------------------------------------------------------------------------------
# results
# --------------------------------------------------------------------------------------------------
def _present(context, objects):
    """Show only these objects, textured and filling the 3D view."""
    for obj in context.view_layer.objects:
        if obj in objects:
            obj.select_set(obj.type == "MESH")
        elif not obj.hide_get():
            obj.hide_set(True)
    for area in context.screen.areas if context.screen and not bpy.app.background else ():
        region = next((r for r in area.regions if r.type == "WINDOW"), None)
        if area.type == "VIEW_3D" and region is not None:
            area.spaces.active.shading.type = "MATERIAL"
            with context.temp_override(area=area, region=region):
                bpy.ops.view3d.view_selected()
            break


class ADM_OT_import_show(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_show"
    bl_label = "Show in Scene"
    bl_description = "Open the converted model in Blender, exactly as it was saved. Other objects are hidden meanwhile"
    bl_options = {"REGISTER", "UNDO"}

    def run(self, context, state):
        asset = active_asset(state)
        if asset is None or not os.path.isfile(asset.output):
            raise intake.IntakeError("Select a converted model in the list first.")
        before = set(context.scene.objects)
        bpy.ops.import_scene.adm(filepath=asset.output)
        _present(context, set(context.scene.objects) - before)
        return {"FINISHED"}


class ADM_OT_import_open_folder(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_open_folder"
    bl_label = "Open Folder"
    bl_description = "Show the converted files in your file manager"

    def run(self, context, state):
        folder = bpy.path.abspath(state.output_dir)
        if not os.path.isdir(folder):
            raise intake.IntakeError("The folder doesn't exist yet. It is created when you convert.")
        bpy.ops.wm.path_open(filepath=folder)
        return {"FINISHED"}


class ADM_OT_import_preview(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_preview"
    bl_label = "Open Without Saving"
    bl_description = ("Convert the selected model into the current scene only, so it can be edited with the ADM "
                      "tools and exported with File > Export > ADM")
    bl_options = {"REGISTER", "UNDO"}

    def run(self, context, state):
        asset = active_asset(state)
        if asset is None or asset.kind != "MODEL":
            raise intake.IntakeError("Select a model in the list first.")
        with intake.IsolatedNames(), intake.Transaction(context) as transaction:
            converted = intake.convert_model(context, asset.path, build_settings(state))
            transaction.keep()
        _present(context, {converted.root, *converted.root.children_recursive})
        context.view_layer.objects.active = converted.root
        for message in converted.info["warnings"]:
            self.report({"WARNING"}, message)
        return {"FINISHED"}


def show_wizard(_context):
    """Open the sidebar of the 3D views on the wizard's tab."""
    attempts = 10

    def activate():
        nonlocal attempts
        attempts -= 1
        waiting = False
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type != "VIEW_3D":
                    continue
                area.spaces.active.show_region_ui = True
                region = next((r for r in area.regions if r.type == "UI"), None)
                try:
                    region.active_panel_category = CATEGORY
                except (AttributeError, TypeError):
                    waiting = True  # the tabs exist only after the sidebar was drawn
                area.tag_redraw()
        return 0.1 if waiting and attempts else None

    if not bpy.app.background and activate():
        bpy.app.timers.register(activate, first_interval=0.1)


class ADM_OT_import_open_wizard(_Operator, bpy.types.Operator):
    bl_idname = "adm.import_open_wizard"
    bl_label = "Import Any Model"
    bl_description = "Open the guided import: choose 3D models and have them converted to ADM"

    def run(self, context, state):
        show_wizard(context)
        return {"FINISHED"}


# --------------------------------------------------------------------------------------------------
# panel
# --------------------------------------------------------------------------------------------------
_STATE_ICONS = {advice.READY: "CHECKMARK", advice.CHECK: "QUESTION", advice.BLOCKED: "CANCEL"}


class ADM_UL_import_assets(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        row = layout.row(align=True)
        if self.list_id != "result":
            tick = row.row()
            tick.enabled = item.state != advice.BLOCKED
            tick.prop(item, "include", text="")
        row.label(text=item.name, icon={"MODEL": "MESH_DATA", "ANIMATION": "ACTION"}.get(item.kind, "FILE"))
        result = self.list_id == "result"
        row.label(text="", icon=("CHECKMARK" if item.converted else "CANCEL") if result
                  else _STATE_ICONS.get(item.state, "BLANK1"))


class _Writer:
    """Draws text wrapped to the sidebar width."""

    def __init__(self, context):
        scale = context.preferences.system.ui_scale or 1.0
        width = context.region.width / scale if context.region else 260
        self.width = max(20, int((width - 58) / 6.3))

    def text(self, layout, text, icon="NONE"):
        column = layout.column(align=True)
        column.scale_y = 0.85
        width, line = self.width - (4 if icon != "NONE" else 0), ""
        for word in text.split():
            if line and len(line) + len(word) + 1 > width:
                column.label(text=line, icon=icon)
                line, icon = word, "BLANK1" if icon != "NONE" else "NONE"
            else:
                line = f"{line} {word}".strip()
        if line:
            column.label(text=line, icon=icon)


class ADM_PT_import_wizard(bpy.types.Panel):
    bl_idname = "ADM_PT_import_wizard"
    bl_label = "Import Any Model"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = CATEGORY

    def draw(self, context):
        layout, state, writer = self.layout, _state(context), _Writer(context)
        if _job is not None:
            self.draw_job(layout, writer)
        elif state.report:
            self.draw_result(context, layout, state, writer)
        elif state.assets or state.notes not in ("", "[]"):
            self.draw_review(layout, state, writer)
        else:
            self.draw_start(layout, writer)

    def draw_job(self, layout, writer):
        layout.label(text=f"{_job.title}…", icon="SORTTIME")
        layout.progress(factor=_job.done / max(_job.total, 1), text=f"{_job.done} of {_job.total}")
        writer.text(layout, _job.text)
        writer.text(layout, "Press Esc to stop. Your scene and your original files stay as they are.")

    def draw_start(self, layout, writer):
        writer.text(layout, "Turns 3D models into files for Raven Engine. Choose your models and the rest is done "
                            "for you. Your original files are never changed.")
        column = layout.column(align=True)
        column.scale_y = 1.6
        column.operator("adm.import_files", text="Choose Files", icon="FILE_3D")
        column.operator("adm.import_folder", text="Choose a Whole Folder", icon="FILE_FOLDER")
        writer.text(layout, "You can also drag files into this window. Works with FBX, GLB, glTF, OBJ, STL, PLY "
                            "and USD.", "INFO")

    def draw_review(self, layout, state, writer):
        for title, text in json.loads(state.notes or "[]"):
            box = layout.box()
            writer.text(box, title, "INFO")
            writer.text(box, text)
        if state.assets:
            self.draw_list(layout, state, writer)
        row = layout.row(align=True)
        row.operator("adm.import_files", text="Add Files", icon="ADD")
        row.operator("adm.import_folder", text="Add Folder", icon="FILE_FOLDER")
        row.operator("adm.import_reset", text="", icon="TRASH")
        if not state.assets:
            return
        layout.separator()
        layout.label(text="Converted files are saved to:")
        layout.prop(state, "output_dir", text="")
        if state.existing:
            writer.text(layout, f"{advice.count(state.existing, 'earlier result')} there will be "
                        + ("replaced." if state.overwrite else "kept and not converted again."), "INFO")
        models = sum(a.kind == "MODEL" for a in selected_assets(state))
        column = layout.column()
        column.scale_y = 1.8
        column.enabled = models > 0
        column.operator("adm.import_convert", icon="PLAY",
                        text=f"Convert {advice.count(models, 'Model')}" if models else "Nothing to Convert")
        self.draw_advanced(layout, state)

    def draw_list(self, layout, state, writer):
        checks = sum(a.state == advice.CHECK for a in state.assets)
        blocked = sum(a.state == advice.BLOCKED for a in state.assets)
        if not checks and not blocked:
            writer.text(layout, "Everything is ready. Press Convert.", "CHECKMARK")
        else:
            parts = [f"{len(state.assets) - checks - blocked} ready"]
            if checks:
                parts.append(f"{checks} worth a look")
            if blocked:
                parts.append(f"{blocked} can't be converted")
            writer.text(layout, ", ".join(parts) + "."
                        + (" You can convert now, or look at the ones marked “?” first." if checks else ""))
        layout.template_list("ADM_UL_import_assets", "", state, "assets", state, "asset_index",
                             rows=min(max(len(state.assets), 2), 7))
        if checks + blocked > 1:
            layout.operator("adm.import_next_problem", icon="FORWARD")
        asset = active_asset(state)
        if asset is not None:
            self.draw_asset(layout, state, asset, writer)

    def draw_asset(self, layout, state, asset, writer):
        data = json.loads(asset.advice or "{}")
        box = layout.box()
        writer.text(box, data.get("title", asset.name), _STATE_ICONS.get(asset.state, "NONE"))
        for issue in data.get("issues", ()):
            sub = box.box()
            writer.text(sub, issue["text"], "QUESTION" if asset.state == advice.CHECK else "ERROR")
            fix = issue["fix"]
            if fix == "PICK_TEXTURE":
                button = sub.operator("adm.import_pick_texture", text=issue["button"], icon="TEXTURE")
                button.material = issue["material"]
                sub.operator("adm.import_texture_folder", text="Search Another Folder", icon="VIEWZOOM")
            elif fix == "ADD_FILES":
                sub.operator("adm.import_files", text=issue["button"], icon="ADD")
            elif fix:
                sub.operator("adm.import_fix", text=issue["button"], icon="MODIFIER").fix = fix
                same = len(_with_fix(state, fix))
                if same > 1:
                    button = sub.operator("adm.import_fix", text=f"Same for All {same}")
                    button.fix, button.everywhere = fix, True
        if asset.kind == "ANIMATION" and (asset.state == advice.BLOCKED or asset.anim_target
                                          or sum(a.kind == "MODEL" for a in state.assets) > 1):
            box.prop_search(asset, "anim_target", state, "assets", text="Model")
        if data.get("plan"):
            column = box.column()
            column.label(text="What will happen:")
            for line in data["plan"]:
                writer.text(column, line, "DOT")
        if data.get("tweaks"):
            grid = box.grid_flow(row_major=True, columns=2, even_columns=True, align=True)
            for fix, label in data["tweaks"]:
                grid.operator("adm.import_fix", text=label).fix = fix

    def draw_result(self, context, layout, state, writer):
        report = json.loads(state.report)
        summary = advice.summarize(report)
        box = layout.box()
        writer.text(box, summary["title"], "CHECKMARK" if summary["done"] else "ERROR")
        if report["dry_run"]:
            writer.text(box, "This was only a test, nothing was saved.")
        elif summary["done"]:
            writer.text(box, f"Saved to {bpy.path.abspath(state.output_dir)}")
            row = box.row()
            row.scale_y = 1.4
            row.operator("adm.import_open_folder", icon="FILE_FOLDER")
        left_out = [(a.name, json.loads(a.advice)["issues"][0]["text"]) for a in state.assets
                    if a.state == advice.BLOCKED]
        for title, icon, entries in (("Not converted:", "ERROR", summary["failed"] + left_out),
                                     ("Good to know:", "INFO", summary["notes"])):
            if entries:
                box = layout.box()
                box.label(text=title, icon=icon)
                for name, text in entries[:8]:
                    writer.text(box, f"{name}: {text}", "DOT")
                if len(entries) > 8:
                    writer.text(box, f"{len(entries) - 8} more are listed in {intake.REPORT_NAME} in the "
                                     "output folder.")
        if summary["done"] and not report["dry_run"]:
            layout.label(text="Look at a result:")
            layout.template_list("ADM_UL_import_assets", "result", state, "assets", state, "asset_index", rows=4)
            asset = active_asset(state)
            column = layout.column()
            column.enabled = asset is not None and asset.kind == "MODEL" and asset.converted
            column.operator("adm.import_show", icon="HIDE_OFF")
            if any(o.hide_get() for o in context.view_layer.objects):
                layout.operator("object.hide_view_clear", text="Show All My Objects Again", icon="HIDE_OFF")
        row = layout.row(align=True)
        row.operator("adm.import_back", icon="BACK")
        row.operator("adm.import_reset", icon="FILE_NEW")

    def draw_advanced(self, layout, state):
        layout.prop(state, "show_advanced", icon="TRIA_DOWN" if state.show_advanced else "TRIA_RIGHT", emboss=False)
        if not state.show_advanced:
            return
        box = layout.box()
        box.label(text="For All Models")
        column = box.column()
        column.use_property_split = True
        column.use_property_decorate = False
        for name in ("pose", "facing", "profile", "normal_convention", "weight_limit", "display_bones",
                     "animations"):
            column.prop(state, name)
        sub = column.column()
        sub.enabled = state.animations
        sub.prop(state, "binding")
        sub.prop(state, "root_motion")
        for name in ("image_format", "strict_textures", "overwrite"):
            column.prop(state, name)
        for item in state.texture_dirs:
            box.label(text=item.path, icon="FILE_FOLDER")
        box.operator("adm.import_texture_folder", text="Add Texture Folder", icon="ADD")
        box.operator("adm.import_analyze", icon="FILE_REFRESH")
        box.operator("adm.import_convert", text="Test Without Saving", icon="CHECKMARK").dry_run = True

        asset = active_asset(state)
        if asset is None or asset.kind != "MODEL":
            return
        box = layout.box()
        box.label(text=f"Only {asset.name}")
        column = box.column()
        column.use_property_split = True
        column.use_property_decorate = False
        for name in ("pose", "facing", "profile", "normal_convention", "scale"):
            column.prop(asset, name)
        box.operator("adm.import_preview", icon="IMPORT")
        for item in state.materials:
            if item.asset == asset.path:
                sub = box.box()
                sub.label(text=item.name, icon="MATERIAL")
                for channel in um.CHANNELS:
                    sub.prop(item, channel.lower())
                sub.prop(item, "packed_layout")


class ADM_FH_any_model(bpy.types.FileHandler):
    bl_idname = "ADM_FH_any_model"
    bl_label = "Convert to ADM (guided)"
    bl_import_operator = "adm.import_files"
    bl_file_extensions = ";".join(MODEL_EXTENSIONS)

    @classmethod
    def poll_drop(cls, context):
        return context.area is not None and context.area.type == "VIEW_3D"


CLASSES = (ADMImportSource, ADMImportMaterial, ADMImportAsset, ADMImportState, ADM_OT_import_analyze,
           ADM_OT_import_convert, ADM_OT_import_files, ADM_OT_import_folder, ADM_OT_import_reset,
           ADM_OT_import_back, ADM_OT_import_fix, ADM_OT_import_pick_texture, ADM_OT_import_texture_folder,
           ADM_OT_import_next_problem, ADM_OT_import_show, ADM_OT_import_open_folder, ADM_OT_import_preview,
           ADM_OT_import_open_wizard, ADM_UL_import_assets, ADM_PT_import_wizard, ADM_FH_any_model)

_command_handle = None


def _menu_import(self, _context):
    self.layout.operator("adm.import_files", text="Any Model to ADM (guided)")


def _command(argv):
    from . import unreal_cli
    return unreal_cli.main(argv)


def _unregister_command():
    global _command_handle
    if _command_handle is not None:
        bpy.utils.unregister_cli_command(_command_handle)
        _command_handle = None


def register():
    global _command_handle
    from contextlib import ExitStack
    with ExitStack() as rollback:
        for cls in CLASSES:
            bpy.utils.register_class(cls)
            rollback.callback(bpy.utils.unregister_class, cls)
        bpy.types.Scene.adm_import = PointerProperty(type=ADMImportState)
        rollback.callback(delattr, bpy.types.Scene, "adm_import")
        bpy.types.TOPBAR_MT_file_import.append(_menu_import)
        rollback.callback(bpy.types.TOPBAR_MT_file_import.remove, _menu_import)
        _command_handle = bpy.utils.register_cli_command("adm_unreal_convert", _command)
        rollback.callback(_unregister_command)
        rollback.pop_all()


def unregister():
    _unregister_command()
    bpy.types.TOPBAR_MT_file_import.remove(_menu_import)
    del bpy.types.Scene.adm_import
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
