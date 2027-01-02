"""Material authoring workspaces shared by the sidebar and Material Properties."""

from .material_shader_ui import _draw_overview, _draw_shader, _draw_shader_params, _shader_param_groups, _vec_prop
from .material_texture_ui import draw_texture_slots, _draw_image_file
from .material_advanced_ui import _draw_advanced

def _draw_textures(lay, context, mat):
    from .image_files import can_save, material_images, image_file_state
    from .materials import scene_shader_registry
    p = mat.adm
    images = material_images(mat)
    embedded = sum(can_save(image) for image in images)
    missing = sum(image_file_state(image) == "MISSING" for image in images)
    lay.label(text=f"{len(images)} textures · {embedded} embedded/edited · {missing} missing",
              icon="ERROR" if missing else "TEXTURE")
    if embedded:
        lay.operator("adm.material_save_textures", icon="FILE_TICK", text="Save All Embedded Textures as Files")
    if p.shader == "LAYERED" and p.shader_version == "1.0.0":
        lay.prop(p, "layer_mask")
        if p.layer_mask is not None:
            _draw_image_file(lay, p.layer_mask)
            lay.prop(p, "layer_mask_uv")
    params = scene_shader_registry(context.scene).get(p.shader_key())
    if params and any(param.get("type") == "TEXTURE" for param in params.values()):
        lay.label(text="Shader textures / masks", icon="NODE_MATERIAL")
        _draw_shader_params(lay, p, params, page="TEXTURES")
    header, body = lay.panel("adm_material_portable_textures", default_closed=p.shader != "CORE")
    header.label(text="PBR texture slots" if p.shader == "CORE" else "PBR fallback slots", icon="TEXTURE")
    if body is not None:
        draw_texture_slots(body, context, mat)


def _draw_masks(lay, context, mat):
    p = mat.adm
    controls = lay.box()
    controls.label(text="ADM Vertex Control", icon="COLOR")
    controls.label(text="Serialized when Export > Vertex Controls is enabled", icon="INFO")
    controls.prop(p, "vertex_controls_enabled")
    controls.template_ID(p, "vertex_tint_palette", new="image.new", open="image.open")
    controls.prop(p, "vertex_tint_mode")
    for field in ("tint_offset", "normal_multiplier", "reflection_multiplier", "wetness_offset"):
        row = controls.row(align=True)
        row.prop(p, field)
        key = row.operator("adm.material_key_param", text="", icon="KEYFRAME_HLT")
        key.name = {
            "tint_offset": "tintOffset",
            "normal_multiplier": "normalMultiplier",
            "reflection_multiplier": "reflectionMultiplier",
            "wetness_offset": "wetnessOffset",
        }[field]
    obj = context.object
    if obj is not None and obj.type == "MESH" and obj.adm.adm_type != "COLLIDER" \
            and obj.active_material == mat:
        from .ui import draw_vertex_colors
        draw_vertex_colors(controls, context, show_palette_picker=False, show_shader_picker=False)
        if context.area is not None and context.area.type == "VIEW_3D" and hasattr(context.window_manager, "adm_channel_brush"):
            controls.operator("adm.channel_brush", icon="BRUSH_DATA")
        else:
            controls.label(text="Paint in 3D View > ADM > Vertex Channel Brush", icon="INFO")


def draw_material(lay, context, mat):
    """Show one focused authoring workspace at a time; model data is untouched."""
    wm = context.window_manager.adm
    p = mat.adm
    missing_images = mat.get("adm_incomplete_textures", ())
    if missing_images:
        warning = lay.box()
        warning.alert = True
        warning.label(text="Material is incomplete: external textures are unavailable", icon="ERROR")
        for uri in missing_images:
            warning.label(text=str(uri), icon="IMAGE_DATA")
    lay.label(text=f"{mat.name} · {p.shader_key()[0]}@{p.shader_key()[1]}", icon="MATERIAL")
    for group in (("OVERVIEW", "TEXTURES", "SHADER"), ("MASKS", "ADVANCED")):
        row = lay.row(align=True)
        for tab in group:
            row.prop_enum(wm, "material_workflow_tab", tab)
    page = wm.material_workflow_tab
    if page == "OVERVIEW":
        _draw_overview(lay, context, mat)
    elif page == "TEXTURES":
        _draw_textures(lay, context, mat)
    elif page == "SHADER":
        _draw_shader(lay, context, mat)
    elif page == "MASKS":
        _draw_masks(lay, context, mat)
    elif page == "ADVANCED":
        _draw_advanced(lay, context, mat)
