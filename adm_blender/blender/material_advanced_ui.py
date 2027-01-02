"""Advanced material extension and animation authoring controls."""

import json

from ..core import constants as K
from .operators import _active_clip

def draw_material_system_authoring(layout, mat):
    from .materials import MATERIAL_SYSTEM_DATA
    from ..core.material_system import evaluate_material_system_capabilities

    header, body = layout.panel("adm_material_system_authoring", default_closed=True)
    header.label(text="Material System (ADM_material_system_v1)", icon="MATERIAL")
    if body is None:
        return

    row = body.row(align=True)
    row.prop(mat.adm, "material_system_preset", text="Preset")
    row.operator("adm.material_system_apply_preset", text="Apply", icon="PRESET")

    row = body.row(align=True)
    row.prop(mat.adm, "material_system_family", text="Family")
    row.operator("adm.material_system_init_family", text="Init", icon="ADD")

    if MATERIAL_SYSTEM_DATA not in mat:
        body.label(text="No ADM_material_system_v1 payload attached.", icon="INFO")
        return

    try:
        payload = json.loads(mat[MATERIAL_SYSTEM_DATA])
        fam = payload.get("family", {})
        box = body.box()
        top = box.row(align=True)
        top.label(text=f"Family: {fam.get('id', '?')}@{fam.get('version', '?')}", icon="SHADING_RENDERED")
        top.operator("adm.material_system_clear", text="", icon="X")

        cap = evaluate_material_system_capabilities(payload)
        box.label(text=f"Capability: {cap['overallStatus']}", icon="CHECKMARK" if cap["overallStatus"] == "FULLY_IMPLEMENTED" else "INFO")

        if "layers" in fam:
            box.label(text=f"Active Layers: {len(fam['layers'])} ({', '.join(l['id'] for l in fam['layers'])})")

        add_row = box.row(align=True)
        add_row.prop(mat.adm, "material_system_add_feature", text="Feature")
        add_row.operator("adm.material_system_add_feature", text="Add", icon="ADD")

        for feat in payload.get("features", ()):
            frow = box.row(align=True)
            frow.label(text=f"{feat['instanceId']} · {feat['id'].replace('adm.feature.', '')}")
            op = frow.operator("adm.material_system_remove_feature", text="", icon="TRASH")
            op.instance_id = feat["instanceId"]

        diag = mat.get("_adm_material_system_preview_diagnostic", "")
        if diag:
            dbox = body.box()
            dbox.label(text=f"Preview note: {diag[:120]}", icon="INFO")
    except Exception as exc:
        err = body.row()
        err.alert = True
        err.label(text=f"Invalid material-system data: {exc}", icon="ERROR")


def draw_material_system_animation(layout, mat):
    from .materials import MATERIAL_SYSTEM_DATA

    if MATERIAL_SYSTEM_DATA not in mat:
        return
    header, body = layout.panel("adm_material_system_animation", default_closed=True)
    header.label(text="Material-System Animation", icon="ANIM")
    if body is None:
        return
    body.label(text="These values drive the preview; key them to export animation.")
    if not mat.adm.animation_id.strip():
        body.label(text="Set an Animation ID before creating stable parameter targets", icon="ERROR")
        body.operator("adm.material_auto_animation_id", icon="FILE_REFRESH")
        return
    from . import material_anim
    try:
        targets = material_anim.material_system_animation_targets(mat)
        for target, definition, _authored in targets:
            entry, definition = material_anim.ensure_material_system_animation_value(mat, target)
            scope = target["scope"]
            if scope == "family":
                owner = "family"
            elif scope == "layer":
                owner = "layer:" + target["layerId"]
            else:
                owner = "feature:" + target["instanceId"]
            row = body.row(align=True)
            row.label(text=f"{owner} · {target['parameterId']}")
            kind = definition["type"]
            if kind == "F32":
                row.prop(entry, "value_f", text="")
            elif kind in ("VEC2", "VEC3", "VEC4"):
                for index in range(K.SHADER_NUMERIC_DIMS[kind]):
                    row.prop(entry, "value_vec", index=index, text="" if index else "")
            elif kind == "BOOL":
                row.prop(entry, "value_bool", text="")
            elif kind == "ENUM":
                row.prop(entry, "value_enum", text="")
            key = row.operator("adm.material_key_system_param", text="", icon="KEYFRAME")
            key.target_json = json.dumps(target, sort_keys=True, separators=(",", ":"))
        if not targets:
            body.label(text="No registry-declared animatable parameters for this material.")
    except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        warning = body.row()
        warning.alert = True
        warning.label(text=f"Material-system controls unavailable: {exc}", icon="ERROR")



def _draw_terrain(lay, mat):
    p = mat.adm
    if p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES or p.control_map_enabled:
        control_map = lay.box()
        control_map.label(text="Terrain Control Map", icon="TEXTURE")
        control_map.prop(p, "control_map_enabled")
        if p.control_map_enabled:
            control_map.template_ID(p, "control_map_image", new="image.new", open="image.open")
            control_map.prop(p, "control_map_mode")
            control_map.prop(p, "control_map_mapping")
            control_map.prop(p, "control_map_strength")
            control_map.prop(p, "control_map_channel_order")
            for index in range(4):
                control_map.prop(p, f"control_map_surface_{index}")
            control_map.prop(p, "control_map_scale")
            control_map.prop(p, "control_map_offset")
            if p.control_map_mapping == "UV":
                control_map.prop(p, "control_map_tex_coord")
            else:
                control_map.prop(p, "control_map_origin")
            if p.control_map_mode == "VERTEX_OVERRIDE":
                control_map.prop(p, "control_map_override_mask")
            if p.control_map_mode != "VERTEX_ONLY" and p.control_map_image is None:
                control_map.label(text="Choose an image to render and export this mode", icon="ERROR")
            if p.shader_key() not in K.TERRAIN_CONTROL_MAP_PROFILES:
                control_map.label(text="The active shader profile cannot use Control Maps", icon="ERROR")
            control_map.label(text="Linear weights affect visual blending only, not collider assignments",
                              icon="INFO")

    if p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES or p.terrain_triplanar_preview_enabled:
        triplanar = lay.box()
        triplanar.label(text="Terrain Triplanar", icon="MOD_UVPROJECT")
        triplanar.prop(p, "terrain_triplanar_preview_enabled")
        if p.terrain_triplanar_preview_enabled:
            triplanar.prop(p, "terrain_triplanar_preview_scale")
            triplanar.prop(p, "terrain_triplanar_preview_blend_power")
            triplanar.prop(p, "terrain_triplanar_preview_layer_scale")
            triplanar.prop(p, "terrain_triplanar_preview_offset")
            if p.shader_key() not in K.TERRAIN_CONTROL_MAP_PROFILES:
                triplanar.label(text="The active shader profile cannot use Terrain Triplanar", icon="ERROR")
            triplanar.label(text="Exports required ADM_terrain_triplanar_v1; per-axis POM is not previewed",
                            icon="INFO")
            triplanar.label(text="Does not change Control Map weights or collider assignments",
                            icon="INFO")

    if p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES or p.terrain_anti_tiling_enabled:
        anti_tiling = lay.box()
        anti_tiling.label(text="Terrain Anti-Tiling", icon="MOD_ARRAY")
        anti_tiling.prop(p, "terrain_anti_tiling_enabled")
        if p.terrain_anti_tiling_enabled:
            anti_tiling.prop(p, "terrain_anti_tiling_seed")
            anti_tiling.prop(p, "terrain_anti_tiling_cell_size")
            if p.shader_key() not in K.TERRAIN_CONTROL_MAP_PROFILES:
                anti_tiling.label(text="The active shader profile cannot use Terrain Anti-Tiling", icon="ERROR")
            if p.terrain_stochastic_sampling_enabled:
                anti_tiling.label(text="Mutually exclusive with Terrain Stochastic Sampling", icon="ERROR")
            anti_tiling.label(text="Preview limitation: Cycles SVM lacks uint32 XOR/shift hash; previews base UVs",
                              icon="INFO")
            anti_tiling.label(text="Exports required ADM_terrain_anti_tiling_v1; does not change colliders",
                              icon="INFO")

    if p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES or p.terrain_stochastic_sampling_enabled:
        stochastic = lay.box()
        stochastic.label(text="Terrain Stochastic Sampling", icon="TEXTURE_DATA")
        stochastic.prop(p, "terrain_stochastic_sampling_enabled")
        if p.terrain_stochastic_sampling_enabled:
            stochastic.prop(p, "terrain_stochastic_sampling_seed")
            stochastic.prop(p, "terrain_stochastic_sampling_cell_size")
            stochastic.prop(p, "terrain_stochastic_sampling_offset_strength")
            stochastic.prop(p, "terrain_stochastic_sampling_blend_sharpness")
            stochastic.prop(p, "terrain_stochastic_sampling_variation_strength")
            if p.shader_key() not in K.TERRAIN_CONTROL_MAP_PROFILES:
                stochastic.label(text="The active shader profile cannot use Stochastic Sampling", icon="ERROR")
            if p.terrain_anti_tiling_enabled:
                stochastic.label(text="Mutually exclusive with Terrain Anti-Tiling", icon="ERROR")
            stochastic.label(text="Preview limitation: Cycles SVM lacks uint32 XOR/shift hash; previews base UVs",
                             icon="INFO")
            stochastic.label(text="Exports required ADM_terrain_stochastic_sampling_v1; does not change colliders",
                             icon="INFO")

    if p.shader_key() in K.TERRAIN_MACRO_COLOR_PROFILES or p.macro_color_enabled:
        macro_color = lay.box()
        macro_color.label(text="Terrain Macro Color", icon="IMAGE_DATA")
        macro_color.prop(p, "macro_color_enabled")
        if p.macro_color_enabled:
            macro_color.template_ID(p, "macro_color_image", new="image.new", open="image.open")
            macro_color.prop(p, "macro_color_projection")
            macro_color.prop(p, "macro_color_blend_mode")
            macro_color.prop(p, "macro_color_strength")
            macro_color.prop(p, "macro_color_layer_influence")
            macro_color.prop(p, "macro_color_scale")
            macro_color.prop(p, "macro_color_offset")
            if p.macro_color_projection == "LOCAL_UV":
                macro_color.prop(p, "macro_color_tex_coord")
            else:
                macro_color.prop(p, "macro_color_origin")
            if p.macro_color_image is None:
                macro_color.label(text="Choose an sRGB image to render and export Macro Color", icon="ERROR")
            if "_adm_macro_color_preview_fallback" in mat:
                macro_color.label(text=mat["_adm_macro_color_preview_fallback"], icon="ERROR")
            if p.shader_key() not in K.TERRAIN_MACRO_COLOR_PROFILES:
                macro_color.label(text="The active shader profile cannot preview Macro Color", icon="ERROR")
            macro_color.label(text="Changes albedo only; weights and collider assignments stay unchanged",
                              icon="INFO")

    if p.shader_key() in K.TERRAIN_MACRO_NORMAL_PROFILES or p.macro_normal_enabled:
        macro_normal = lay.box()
        macro_normal.label(text="Terrain Macro Normal", icon="NORMALS_FACE")
        macro_normal.prop(p, "macro_normal_enabled")
        if p.macro_normal_enabled:
            macro_normal.template_ID(p, "macro_normal_image", new="image.new", open="image.open")
            macro_normal.prop(p, "macro_normal_projection")
            macro_normal.prop(p, "macro_normal_strength")
            macro_normal.prop(p, "macro_normal_layer_influence")
            macro_normal.prop(p, "macro_normal_scale")
            macro_normal.prop(p, "macro_normal_offset")
            if p.macro_normal_projection == "LOCAL_UV":
                macro_normal.prop(p, "macro_normal_tex_coord")
            else:
                macro_normal.prop(p, "macro_normal_origin")
            if p.macro_normal_image is None:
                macro_normal.label(text="Choose a linear PNG or BC5 UNORM image", icon="ERROR")
            if "_adm_macro_normal_preview_fallback" in mat:
                macro_normal.label(text=mat["_adm_macro_normal_preview_fallback"], icon="ERROR")
            if p.shader_key() not in K.TERRAIN_MACRO_NORMAL_PROFILES:
                macro_normal.label(text="The active shader profile cannot preview Macro Normal", icon="ERROR")
            macro_normal.label(text="Changes normals only; terrain weights and collider assignments stay unchanged",
                               icon="INFO")

    if (p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES or p.terrain_detail_preview_enabled
            or len(p.terrain_detail_layers)):
        details = lay.box()
        details.label(text="Terrain Detail Maps", icon="TEXTURE")
        details.prop(p, "terrain_detail_preview_enabled")
        if "_adm_terrain_detail_preview_fallback" in mat:
            details.label(text=mat["_adm_terrain_detail_preview_fallback"], icon="ERROR")
        supported = p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES
        if not supported:
            details.label(text="The active shader profile cannot preview Terrain Detail Maps", icon="ERROR")
        if p.terrain_detail_preview_enabled:
            editor = details.column()
            editor.enabled = supported
            for index, detail in enumerate(p.terrain_detail_layers):
                layer = editor.box()
                layer.label(text=f"Layer {index + 1}: {detail.surface_id or 'unassigned'}")
                for role in ("albedo", "normal", "roughness"):
                    layer.template_ID(detail, f"{role}_image", new="image.new", open="image.open")
                    row = layer.row(align=True)
                    row.prop(detail, f"{role}_scale")
                    row.prop(detail, f"{role}_offset")
                    row.prop(detail, f"{role}_tex_coord")
                    row = layer.row(align=True)
                    row.prop(detail, f"{role}_strength")
                    if role != "normal":
                        row.prop(detail, f"{role}_blend_mode")
                layer.prop(detail, "fade_enabled")
                if detail.fade_enabled:
                    row = layer.row(align=True)
                    row.prop(detail, "fade_start_distance")
                    row.prop(detail, "fade_end_distance")
                if not any(getattr(detail, f"{role}_image") is not None
                           for role in ("albedo", "normal", "roughness")):
                    layer.label(text="Assign at least one map to this or another layer", icon="INFO")
            details.label(text="Changes visual maps only; Control Map weights and collider assignments stay unchanged",
                          icon="INFO")

    if (p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES
            or p.terrain_layer_normal_strength_enabled):
        normal_strength = lay.box()
        normal_strength.label(text="Terrain Layer Normal Strength", icon="NORMALS_FACE")
        normal_strength.prop(p, "terrain_layer_normal_strength_enabled")
        if p.terrain_layer_normal_strength_enabled:
            supported = p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES
            editor = normal_strength.column()
            editor.enabled = supported
            for index in range(4):
                editor.prop(
                    p, "terrain_layer_normal_strengths", index=index,
                    text=f"Layer {index + 1}",
                )
            if not supported:
                normal_strength.label(
                    text="The active shader profile cannot preview per-layer Normal Strength",
                    icon="ERROR",
                )
            normal_strength.label(
                text="Changes base normals only; weights and collider assignments stay unchanged",
                icon="INFO",
            )

    if (p.shader_key() in K.TERRAIN_BLEND_SOFTNESS_PROFILES
            or p.terrain_layer_blend_softness_enabled):
        blend_softness = lay.box()
        blend_softness.label(text="Terrain Layer Blend Softness", icon="MOD_SMOOTH")
        blend_softness.prop(p, "terrain_layer_blend_softness_enabled")
        supported = p.shader_key() in K.TERRAIN_BLEND_SOFTNESS_PROFILES
        if p.terrain_layer_blend_softness_enabled:
            editor = blend_softness.column()
            editor.enabled = supported
            for index in range(4):
                editor.prop(
                    p, "terrain_layer_blend_softnesses", index=index,
                    text=f"Layer {index + 1}",
                )
            if not supported:
                blend_softness.label(
                    text="Select terrain profile 2.2.0 to author Blend Softness",
                    icon="ERROR",
                )
            blend_softness.label(
                text="0 preserves linear weights; 1 applies a square root before normalization",
                icon="INFO",
            )
            blend_softness.label(
                text="Applied after height blending; visual only, physical assignments stay unchanged",
                icon="INFO",
            )

    if (p.shader_key() in K.TERRAIN_CONTROL_MAP_PROFILES
            or p.terrain_layer_porosity_enabled):
        porosity = lay.box()
        porosity.label(text="Terrain Layer Porosity", icon="INFO")
        porosity.prop(p, "terrain_layer_porosity_enabled")
        if p.terrain_layer_porosity_enabled:
            for index in range(4):
                porosity.prop(
                    p, "terrain_layer_porosities", index=index,
                    text=f"Layer {index + 1}",
                )
            porosity.label(
                text="Descriptive fraction only; no rendering, moisture response, or physics effect",
                icon="INFO",
            )


def _draw_geometry(lay, mat):
    p = mat.adm
    from .materials import MATERIAL_HEIGHT_DATA
    if MATERIAL_HEIGHT_DATA in mat or p.parallax_self_shadow_enabled:
        pss = lay.box()
        pss.label(text="Parallax Self-Shadow", icon="LIGHT_SUN")
        pss.prop(p, "parallax_self_shadow_enabled")
        if p.parallax_self_shadow_enabled:
            pss.prop(p, "parallax_self_shadow_strength")
            pss.prop(p, "parallax_self_shadow_bias")
            pss.prop(p, "parallax_self_shadow_min_light_z")
            pss.prop(p, "parallax_self_shadow_min_steps")
            pss.prop(p, "parallax_self_shadow_max_steps")
            has_pom = False
            if MATERIAL_HEIGHT_DATA in mat:
                try:
                    import json as _json
                    height_meta = _json.loads(mat[MATERIAL_HEIGHT_DATA])
                    has_pom = isinstance(height_meta, dict) and height_meta.get("parallaxMode") == "PARALLAX_OCCLUSION"
                except (TypeError, ValueError):
                    has_pom = False
            if not has_pom:
                pss.label(text="Requires ADM_material_height_v1 with parallaxMode PARALLAX_OCCLUSION", icon="ERROR")
            if p.parallax_self_shadow_min_steps > p.parallax_self_shadow_max_steps:
                pss.label(text="Min Steps must be <= Max Steps", icon="ERROR")
            pss.label(
                text="Preview limitation: Cycles cannot evaluate direct-light POM self-shadowing",
                icon="INFO",
            )
            pss.label(
                text="Exports required ADM_parallax_self_shadow_v1; does not change colliders",
                icon="INFO",
            )

    disp = lay.box()
    disp.label(text="Material Displacement", icon="MOD_DISPLACE")
    disp.prop(p, "displacement_authored")
    if p.displacement_authored:
        disp.prop(p, "displacement_geometry_state")
        disp.prop(p, "displacement_enabled")
        disp.template_ID(p, "displacement_image", new="image.new", open="image.open")
        disp.prop(p, "displacement_tex_coord")
        disp.prop(p, "displacement_channel")
        disp.prop(p, "displacement_invert")
        disp.prop(p, "displacement_scale_meters")
        disp.prop(p, "displacement_reference_height")
        disp.prop(p, "displacement_max_meters")
        disp.prop(p, "displacement_direction")
        disp.prop(p, "displacement_subdivision_level")
        disp.prop(p, "displacement_lod_policy")
        if p.displacement_image is None:
            disp.label(text="Choose a linear displacement texture to export", icon="ERROR")
        if p.displacement_geometry_state == "DISPLACEMENT_BAKED" and p.displacement_enabled:
            disp.label(text="Enabled must be False when Geometry State is DISPLACEMENT_BAKED", icon="ERROR")
        if p.displacement_max_meters > p.displacement_scale_meters:
            disp.label(text="Max Displacement must not exceed Scale (m)", icon="ERROR")
        if p.displacement_enabled and p.displacement_geometry_state == "BASE":
            disp.label(
                text="Cycles preview wires ShaderNodeDisplacement; exports required ADM_material_displacement_v1",
                icon="INFO",
            )
        else:
            disp.label(
                text="Preview deformation skipped (baked or disabled); exported as optional extension",
                icon="INFO",
            )

    dlod = lay.box()
    dlod.label(text="Material Distance LOD (Advisory)", icon="DRIVER_DISTANCE")
    dlod.prop(p, "distance_lod_enabled")
    if p.distance_lod_enabled:
        row = dlod.row(align=True)
        row.operator("adm.material_distance_lod_band_add", icon="ADD")
        row.operator("adm.material_distance_lod_band_remove", icon="REMOVE")
        for index, band in enumerate(p.distance_lod_bands):
            box = dlod.box()
            box.label(text=f"Band {index + 1}")
            row = box.row(align=True)
            row.prop(band, "start_meters")
            row.prop(band, "end_meters")
            box.prop(band, "transition_meters")
            box.prop(band, "preferred_features")
        dlod.label(
            text="Advisory only (never listed in extensionsRequired); does not change colliders",
            icon="INFO",
        )



def _draw_animation(lay, context, mat):
    clip = _active_clip(context)
    box = lay.box()
    box.label(text="Material Animation", icon="ACTION")
    if clip is None or clip.action is None:
        box.label(text="Select a clip in ADM > Animation Libraries", icon="INFO")
        return
    from .material_anim import material_slots
    ms, ns = material_slots(clip.action, mat)
    linked = ms is not None or ns is not None
    box.label(text=f"Clip '{clip.clip_id}': {'linked' if linked else 'not linked'}",
              icon="LINKED" if linked else "UNLINKED")
    row = box.row(align=True)
    row.operator("adm.material_link_clip", icon="LINKED", text="Link / Bind" if not linked else "Rebind")
    if linked:
        row.operator("adm.material_link_clip", icon="UNLINKED", text="Unlink").unlink = True
        box.label(text="Key BSDF factors → pbrParameter, ADM params → shaderParameter")


def _draw_advanced(lay, context, mat):
    p = mat.adm
    header, body = lay.panel("adm_material_terrain", default_closed=True)
    header.label(text="Terrain effects", icon="MESH_GRID")
    if body is not None:
        _draw_terrain(body, mat)
        if p.shader_key() not in K.TERRAIN_CONTROL_MAP_PROFILES:
            body.label(text="Terrain controls appear for supported profiles or authored extensions", icon="INFO")
    header, body = lay.panel("adm_material_geometry", default_closed=True)
    header.label(text="Displacement, parallax and distance LOD", icon="MOD_DISPLACE")
    if body is not None:
        _draw_geometry(body, mat)
    draw_material_system_authoring(lay, mat)
    draw_material_system_animation(lay, mat)
    header, body = lay.panel("adm_material_clip", default_closed=True)
    header.label(text="Material animation", icon="ACTION")
    if body is not None:
        _draw_animation(body, context, mat)

