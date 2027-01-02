"""ADM scalar face-corner brush: never route masks through Blender RGB painting."""

import math

import bpy
import numpy as np
from bpy.props import FloatProperty, PointerProperty
from bpy_extras import view3d_utils
from mathutils import Vector
from mathutils.bvhtree import BVHTree


class BrushError(ValueError):
    pass


def brush_weights(distances, radius, hardness):
    """Flat center, smooth falloff towards the edge of a pixel-radius stamp."""
    t = np.asarray(distances, dtype=np.float64) / radius
    if hardness >= 1.0:
        return (t <= 1.0).astype(np.float64)
    t = np.clip((t - hardness) / (1.0 - hardness), 0.0, 1.0)
    return 1.0 - t * t * (3.0 - 2.0 * t)


def scalar_layer(mesh, name):
    attr = mesh.color_attributes.get(name)
    if name not in ("COLOR_0", "COLOR_1") or attr is None or (
            attr.domain, attr.data_type) != ("CORNER", "FLOAT_COLOR"):
        raise BrushError("Initialize the selected ADM layer as FLOAT_COLOR / CORNER first")
    return attr


def paint_dab(mesh, layer, channel, loops, weights, value, strength):
    """Apply one stamp in scene-linear values; untouched channels stay bit-identical."""
    if channel not in ("R", "G", "B", "A"):
        raise BrushError("Select exactly one channel (R, G, B or A)")
    if any(not math.isfinite(v) or not 0 <= v <= 1 for v in (value, strength)):
        raise BrushError("Value and strength must be in [0, 1]")
    component = "RGBA".index(channel)
    attr = scalar_layer(mesh, layer)
    updated = 0
    for index, weight in zip(loops, weights):
        if weight <= 0 or strength == 0:
            continue
        item = attr.data[int(index)]
        color = list(item.color)
        old = color[component]
        color[component] = old + (value - old) * min(1.0, float(weight) * strength)
        if color[component] != old:
            item.color = color
            updated += 1
    if updated:
        mesh.update()
    return updated


def read_channel(mesh, layer, channel):
    attr = scalar_layer(mesh, layer)
    values = np.empty((len(attr.data), 4), dtype=np.float32)
    attr.data.foreach_get("color", values.ravel())
    return values[:, "RGBA".index(channel)].copy()


def restore_channel(mesh, layer, channel, values):
    attr = scalar_layer(mesh, layer)
    if len(attr.data) != len(values):
        raise BrushError("Mesh topology changed during the brush session")
    data = np.empty((len(attr.data), 4), dtype=np.float32)
    attr.data.foreach_get("color", data.ravel())
    data[:, "RGBA".index(channel)] = values
    attr.data.foreach_set("color", data.ravel())
    mesh.update()


class BrushSurface:
    """Map evaluated surface positions to the original face corners.

    Topology-changing modifiers are not painted against: an arbitrary evaluated
    corner cannot safely be written back to a source corner.
    """

    def __init__(self, obj, depsgraph, scope):
        source = obj.data
        evaluated = obj.evaluated_get(depsgraph)
        mesh = evaluated.to_mesh()
        try:
            if (len(mesh.vertices), len(mesh.loops), len(mesh.polygons)) != (
                    len(source.vertices), len(source.loops), len(source.polygons)):
                raise BrushError("Disable topology-changing modifiers before painting")
            original_loops = np.empty(len(source.loops), dtype=np.int32)
            evaluated_loops = np.empty_like(original_loops)
            source.loops.foreach_get("vertex_index", original_loops)
            mesh.loops.foreach_get("vertex_index", evaluated_loops)
            if not np.array_equal(original_loops, evaluated_loops):
                raise BrushError("Evaluated mesh corners differ from source mesh")
            self.vertices = [evaluated.matrix_world @ v.co for v in mesh.vertices]
            self.loop_vertices = original_loops
            self.face_of_loop = np.full(len(source.loops), -1, dtype=np.int32)
            self.centers = {}
            polygons, self.face_ids = [], []
            slots = {i for i, slot in enumerate(obj.material_slots)
                     if obj.active_material is not None and slot.material == obj.active_material}
            for face, actual in zip(source.polygons, mesh.polygons):
                if tuple(face.loop_indices) != tuple(actual.loop_indices):
                    raise BrushError("Evaluated face order differs from source mesh")
                if face.hide:
                    continue
                polygons.append(tuple(face.vertices))
                self.face_ids.append(face.index)
                if scope == "SELECTED" and not face.select:
                    continue
                if scope == "MATERIAL" and face.material_index not in slots:
                    continue
                self.face_of_loop[list(face.loop_indices)] = face.index
                points = [self.vertices[i] for i in face.vertices]
                self.centers[face.index] = sum(points, Vector()) / len(points)
            if not polygons or not self.centers:
                raise BrushError("No visible faces match the brush scope")
            self.bvh = BVHTree.FromPolygons(self.vertices, polygons)
            self.points = np.asarray(self.vertices, dtype=np.float64)
            self.homogeneous = np.column_stack((self.points, np.ones(len(self.points))))
            self.extent = max(1.0, float(np.linalg.norm(np.ptp(self.points, axis=0))))
            self.eligible = np.flatnonzero(self.face_of_loop >= 0)
            self._projection_key = None
        finally:
            evaluated.to_mesh_clear()

    def projected(self, region, rv3d):
        matrix = np.asarray(rv3d.perspective_matrix, dtype=np.float64)
        key = (matrix.tobytes(), region.width, region.height)
        if key != self._projection_key:
            clip = self.homogeneous @ matrix.T
            w = clip[:, 3]
            valid = w > 1e-8
            xy = np.full((len(w), 2), np.inf)
            ndc = clip[valid, :3] / w[valid, None]
            xy[valid] = (ndc[:, :2] + 1.0) * (region.width / 2.0, region.height / 2.0)
            xy[np.flatnonzero(valid)[np.abs(ndc[:, 2]) > 1.0]] = np.inf
            self._screen = xy
            self._projection_key = key
        return self._screen

    def stamp(self, region, rv3d, mouse, radius, hardness):
        xy = self.projected(region, rv3d)[self.loop_vertices[self.eligible]]
        distances = np.linalg.norm(xy - np.asarray(mouse), axis=1)
        nearby = np.flatnonzero(distances < radius)
        loops, weights = [], []
        falloff = brush_weights(distances[nearby], radius, hardness)
        for candidate, weight in zip(nearby, falloff):
            index = self.eligible[candidate]
            face = self.face_of_loop[index]
            vertex = self.vertices[self.loop_vertices[index]]
            # Test a point just inside the corner to avoid ambiguous shared edges.
            sample = vertex.lerp(self.centers[face], 0.005)
            screen = view3d_utils.location_3d_to_region_2d(region, rv3d, sample)
            if screen is None:
                continue
            clamp = None if rv3d.is_perspective else (sample - rv3d.view_location).length + self.extent * 2.0
            origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, screen, clamp=clamp)
            direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, screen)
            _hit, _normal, hit_face, _distance = self.bvh.ray_cast(origin, direction)
            if hit_face is not None and self.face_ids[hit_face] == face:
                loops.append(index)
                weights.append(weight)
        return loops, weights


class ADMChannelBrushSettings(bpy.types.PropertyGroup):
    radius: FloatProperty(name="Radius (px)", default=45, min=5, max=500)
    hardness: FloatProperty(name="Hardness", default=0.25, min=0, max=1, subtype="FACTOR")


_active = None


class ADM_OT_channel_brush(bpy.types.Operator):
    """Paint the selected ADM channel; Enter commits, Esc restores the whole session."""

    bl_idname = "adm.channel_brush"
    bl_label = "Start Channel Brush"
    bl_options = {"REGISTER", "UNDO", "BLOCKING"}

    @classmethod
    def poll(cls, context):
        obj = context.object
        return (_active is None and context.area is not None and context.area.type == "VIEW_3D"
                and obj is not None and obj.type == "MESH" and obj.mode == "OBJECT"
                and obj.data.is_editable and obj.adm.adm_type != "COLLIDER")

    def invoke(self, context, event):
        global _active
        wm = context.window_manager.adm
        config = context.window_manager.adm_channel_brush
        self.obj = context.object
        self.mesh = self.obj.data
        self.layer, self.channel = wm.vertex_color_layer, wm.vertex_color_channel
        try:
            if context.space_data.region_3d is None or len(context.space_data.region_quadviews):
                raise BrushError("Use a single 3D viewport for the channel brush")
            if self.channel not in ("R", "G", "B", "A"):
                raise BrushError("Select R, G, B or A, not All Channels")
            self.original = read_channel(self.mesh, self.layer, self.channel)
            self.surface = BrushSurface(self.obj, context.evaluated_depsgraph_get(), wm.vertex_color_scope)
        except (BrushError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.value = wm.vertex_color_values["RGBA".index(self.channel)]
        self.strength = wm.vertex_color_intensity
        self.radius, self.hardness = config.radius, config.hardness
        self.area = context.area
        self.region = next(r for r in self.area.regions if r.type == "WINDOW")
        self.rv3d = context.space_data.region_3d
        self.mouse = None
        self.previous = None
        self.dragging = False
        self.changed = False
        self.handle = bpy.types.SpaceView3D.draw_handler_add(self._draw, (), "WINDOW", "POST_PIXEL")
        self.area.header_text_set(f"ADM {self.layer}.{self.channel} | LMB paint | MMB orbit | Enter finish | Esc revert")
        context.window_manager.modal_handler_add(self)
        _active = self
        if self.mesh.users > 1:
            self.report({"WARNING"}, "Shared mesh: painting affects all users")
        return {"RUNNING_MODAL"}

    def _draw(self):
        if self.mouse is None or bpy.context.area != self.area or bpy.context.region != self.region:
            return
        import gpu
        from gpu_extras.batch import batch_for_shader
        x, y = self.mouse
        points = [(x + self.radius * math.cos(a * math.tau / 64),
                   y + self.radius * math.sin(a * math.tau / 64)) for a in range(65)]
        shader = gpu.shader.from_builtin("UNIFORM_COLOR")
        shader.bind()
        shader.uniform_float("color", (1.0, 0.8, 0.15, 1.0))
        batch_for_shader(shader, "LINE_STRIP", {"pos": points}).draw(shader)

    def _stamp(self, mouse):
        loops, weights = self.surface.stamp(self.region, self.rv3d, mouse, self.radius, self.hardness)
        self.changed |= bool(paint_dab(self.mesh, self.layer, self.channel, loops, weights,
                                       self.value, self.strength))

    def _stroke(self, mouse):
        if self.previous is None:
            self._stamp(mouse)
            self.previous = mouse
            return
        distance = math.dist(mouse, self.previous)
        spacing = max(1.0, self.radius * 0.2)
        if distance < spacing:
            return
        start = self.previous
        for step in range(1, int(distance / spacing) + 1):
            t = step * spacing / distance
            self.previous = tuple(a + (b - a) * t for a, b in zip(start, mouse))
            self._stamp(self.previous)

    def _close(self, revert):
        global _active
        try:
            if revert and self.changed:
                restore_channel(self.mesh, self.layer, self.channel, self.original)
        except (BrushError, ReferenceError, RuntimeError) as exc:
            self.report({"ERROR"}, f"Could not restore brush channel: {exc}")
        finally:
            if self.handle is not None:
                bpy.types.SpaceView3D.draw_handler_remove(self.handle, "WINDOW")
                self.handle = None
            try:
                self.area.header_text_set(None)
                self.area.tag_redraw()
            except ReferenceError:
                pass
            _active = None

    def modal(self, context, event):
        try:
            if context.object != self.obj or self.obj.mode != "OBJECT":
                self._close(True)
                return {"CANCELLED"}
            if event.type == "ESC":
                self._close(True)
                return {"CANCELLED"}
            if event.type in {"RET", "NUMPAD_ENTER"} and event.value == "PRESS":
                self._close(False)
                return {"FINISHED"} if self.changed else {"CANCELLED"}
            if event.type in {"MIDDLEMOUSE", "WHEELUPMOUSE", "WHEELDOWNMOUSE", "NDOF_MOTION"}:
                self.dragging, self.previous = False, None
                return {"PASS_THROUGH"}
            mouse = (event.mouse_x - self.region.x, event.mouse_y - self.region.y)
            inside = 0 <= mouse[0] < self.region.width and 0 <= mouse[1] < self.region.height
            self.mouse = mouse if inside else None
            if event.type == "LEFTMOUSE":
                self.dragging = inside and event.value == "PRESS"
                self.previous = None
                if self.dragging:
                    self._stroke(mouse)
            elif event.type == "MOUSEMOVE":
                if self.dragging and inside:
                    self._stroke(mouse)
                elif not inside:
                    self.previous = None
            self.area.tag_redraw()
        except (BrushError, ReferenceError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            self._close(True)
            return {"CANCELLED"}
        return {"RUNNING_MODAL"}

    def cancel(self, _context):
        self._close(True)


class ADM_PT_channel_brush(bpy.types.Panel):
    bl_label = "Vertex Channel Brush"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "ADM"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == "MESH"

    def draw(self, context):
        wm = context.window_manager.adm
        config = context.window_manager.adm_channel_brush
        lay = self.layout
        lay.prop(wm, "vertex_color_layer", expand=True)
        lay.prop(wm, "vertex_color_channel", expand=True)
        if wm.vertex_color_channel in ("R", "G", "B", "A"):
            i = "RGBA".index(wm.vertex_color_channel)
            label = ("Tint", "Normal", "Reflectivity", "Wetness")[i] if wm.vertex_color_layer == "COLOR_0" else "Mask"
            if wm.vertex_color_layer == "COLOR_1" and context.object.active_material is not None:
                from ..core import constants as K
                mat = context.object.active_material.adm
                if K.has_color1_profile(mat.shader, mat.shader_version) and mat.shader in K.COLOR1_CONTRACTS:
                    label = K.COLOR1_CONTRACTS[mat.shader][i]["label"]
            lay.prop(wm, "vertex_color_values", index=i, text=f"{wm.vertex_color_channel}: {label}")
        else:
            lay.label(text="Choose a single channel", icon="INFO")
        lay.prop(wm, "vertex_color_scope")
        lay.prop(wm, "vertex_color_intensity", text="Strength")
        lay.prop(config, "radius")
        lay.prop(config, "hardness")
        lay.prop(wm, "vertex_color_preview")
        try:
            scalar_layer(context.object.data, wm.vertex_color_layer)
        except BrushError:
            lay.operator("adm.vertex_colors", text="Initialize ADM Layers", icon="ADD").action = "INITIALIZE"
            return
        row = lay.row()
        row.enabled = wm.vertex_color_channel in ("R", "G", "B", "A")
        row.operator("adm.channel_brush", icon="BRUSH_DATA")
        if context.object.mode != "OBJECT":
            lay.label(text="Use Object Mode for this brush", icon="INFO")


CLASSES = (ADMChannelBrushSettings, ADM_OT_channel_brush, ADM_PT_channel_brush)


def register():
    from contextlib import ExitStack
    with ExitStack() as rollback:
        for cls in CLASSES:
            bpy.utils.register_class(cls)
            rollback.callback(bpy.utils.unregister_class, cls)
        bpy.types.WindowManager.adm_channel_brush = PointerProperty(type=ADMChannelBrushSettings)
        rollback.pop_all()


def unregister():
    if _active is not None:
        _active._close(True)
    del bpy.types.WindowManager.adm_channel_brush
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
