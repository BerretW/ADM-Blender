"""Shader profile selection, groups, textures and value controls."""

from ..core import constants as K
from .material_texture_ui import _draw_image_file

def _vec_prop(layout, owner, attr, n, text=""):
    if n == 1:
        layout.prop(owner, attr, index=0, text=text)
        return
    row = layout.row(align=True)
    for i in range(n):
        row.prop(owner, attr, index=i, text=text if i == 0 else "")


# Short how-to shown under the shader selector (what the masks do and which UV they use).
PROFILE_HINTS = {
    "BRICK": ("Base Color texture = bricks. mortar_mask: white = mortar joint, black = brick",
              "(red channel, sampled at UV × uv_scale like Base Color). Mortar uses mortar_color",
              "and mortar_roughness. dirt_mask (plain UV): white darkens to 35 %."),
    "CONCRETE": ("detail_texture/detail_normal tile at UV × detail_scale and multiply the base.",
                 "dirt_mask red × dirt_amount darkens towards 35 %."),
    "ROOF": ("detail_mask red × weather_amount blends Base Color towards weather_tint.",),
    "BARK": ("uv_scale tiles every bark texture. moss_mask red × moss_amount darkens to 45 %.",),
    "ROCK": ("detail_texture/detail_normal: object-space triplanar (no UVs needed),",
             "frequency = triplanar_scale × detail_scale. moss_mask (UV) darkens to 40 %."),
    "TERRAIN_4": ("blend_mask RGBA = weights of layers 0-3 (normalized).",
                  "Set layer0_texture below; the PBR Base Color is only a fallback.",
                  "Metallic/roughness maps multiply their layer factors; use metallic 1 for full map."),
    "TWO_LAYER": ("blend_mask red: black = layer 0, white = layer 1; absent = layer 0.",
                  "Each layer has independent color, normal, metallic and roughness maps."),
    "GLASS": ("Color = mix(glass_tint, reflection_tint, Fresnel); alpha from transparency.",),
    "WATER": ("Color = mix(water_tint, white, Fresnel); uv_velocity scrolls core textures.",),
}


def _draw_param_row(box, v, prm, typ, label=None, *, custom=False):
    r = box.row(align=True)
    r.prop(v, "use", text="")
    sub = r.row(align=True)
    sub.active = v.use
    sub.label(text=v.name if label is None else label)
    if typ == "F32":
        sub.prop(v, "value_f", text="")
    elif typ in ("VEC2", "VEC3", "VEC4"):
        _vec_prop(sub, v, "value_vec", K.SHADER_NUMERIC_DIMS[typ])
    elif typ == "BOOL":
        sub.prop(v, "value_bool", text="")
    elif typ == "ENUM":
        sub.prop(v, "value_enum_custom" if custom else "value_enum", text="")
        if custom and v.use and v.value_enum_custom not in prm.get("values", []):
            box.label(text="Value must match an entry in the shader definition", icon="ERROR")
    if prm.get("animatable"):
        r.operator("adm.material_key_param", icon="KEYFRAME", text="").name = v.name


def _shader_param_groups(shader, version, names):
    """Partition known official layers and COLOR_1 effects without changing custom schemas."""
    remaining = list(names)
    groups = []

    def add_group(identifier, label, prefix):
        order = ("strength", "texture", "base_color", "color", "normal",
                 "metallic_texture", "metallic", "metallic_channel", "metallic_invert",
                 "roughness_texture", "roughness", "roughness_channel", "roughness_invert",
                 "emissive", "value")
        selected = [prefix + suffix for suffix in order if prefix + suffix in remaining]
        selected.extend(name for name in remaining if name.startswith(prefix) and name not in selected)
        if selected:
            groups.append((identifier, label, prefix, selected))
            remaining[:] = [name for name in remaining if name not in selected]

    if shader in ("TERRAIN_4", "TWO_LAYER") or (
            shader == "LAYERED" and (version == K.SHADER_PROFILE_V2
                                     or (K.OFFICIAL_SHADER_IDS.get(shader), version)
                                     in K.SHADER_LAYERED_HEIGHT_COUNTS)):
        for i in range(2 if shader == "TWO_LAYER" else 4):
            add_group(f"layer_{i}", f"Layer {i}", f"layer{i}_")
    if K.has_color1_profile(shader, version):
        for channel, effect in zip(K.SHADER_MASK_CHANNELS, K.COLOR1_CONTRACTS.get(shader, ())):
            add_group(f"color1_{channel.lower()}", f"COLOR_1 {channel} - {effect['label']}",
                      f"color1_{channel.lower()}_")
    return groups, remaining


def _draw_shader_texture(box, p, v, prm, label=None, show_channel_options=False):
    c = box.column(align=True)
    r = c.row(align=True)
    r.prop(v, "use", text="")
    r.label(text=v.name if label is None else label)
    r.prop(v, "tex_coord", text="UV")
    r.operator("adm.material_shader_texture_open", text="", icon="FILE_FOLDER").name = v.name
    c.template_ID(v, "image", new="image.new", open="image.open")
    if v.image is not None:
        _draw_image_file(c, v.image)
    if show_channel_options:
        prefix = v.name[:-len("_texture")]
        channel = p.params.get(prefix + "_channel")
        invert = p.params.get(prefix + "_invert")
        if channel is not None and invert is not None:
            options = c.row(align=True)
            options.prop(channel, "texture_channel", text="Channel")
            options.prop(invert, "texture_invert", text="Invert")
    if label is None and prm.get("description"):
        c.label(text=prm["description"])
    if v.name == "mortar_mask":
        c.operator("adm.material_generate_mortar_mask", icon="MOD_BUILD")


def _draw_shader_params(layout, p, params, page="ALL"):
    available = {v.name: v for v in p.params if v.name in params}
    groups, remaining = _shader_param_groups(p.shader, p.shader_version, available)
    paired_options = set()
    if p.shader != "CUSTOM":
        for name in available:
            if name.endswith(("_metallic_texture", "_roughness_texture",
                              "_ao_texture", "_height_texture")):
                prefix = name[:-len("_texture")]
                options = (prefix + "_channel", prefix + "_invert")
                if all(option in available and option in params for option in options):
                    paired_options.update(options)

    labels = {
        "strength": "Strength", "texture": "Albedo", "base_color": "Color factor",
        "color": "Color factor", "normal": "Normal", "metallic_texture": "Metallic",
        "metallic": "Metallic factor", "roughness_texture": "Roughness",
        "roughness": "Roughness factor", "ao_texture": "Ambient occlusion",
        "ao_strength": "AO strength", "height_texture": "Height",
        "height_scale": "Height scale", "height_bias": "Height bias",
        "parallax_scale": "Parallax scale", "emissive": "Emissive", "value": "Value",
    }

    def belongs(name):
        if name in paired_options:
            return False
        texture = params[name].get("type") == "TEXTURE"
        return page == "ALL" or (texture if page == "TEXTURES" else not texture)

    def draw_names(layout, names, prefix=""):
        for name in names:
            if not belongs(name):
                continue
            v, prm = available[name], params[name]
            label = labels.get(name[len(prefix):], name) if prefix else None
            if prm.get("type") == "TEXTURE":
                _draw_shader_texture(layout, p, v, prm, label,
                                     name[:-len("_texture")] + "_channel" in paired_options)
                if prefix and name.endswith(("_metallic_texture", "_roughness_texture")):
                    factor_name = name[:-len("_texture")]
                    factor = available.get(factor_name)
                    default = params.get(factor_name, {}).get("default")
                    if factor is not None and v.use and v.image is not None \
                            and (factor.value_f if factor.use else default) == 0:
                        warning = layout.row(align=True)
                        warning.label(text="Map has zero effect", icon="ERROR")
                        warning.operator("adm.material_set_map_factor", text="Set Factor to 1").name = factor_name
            else:
                _draw_param_row(layout, v, prm, prm.get("type"), label, custom=p.shader == "CUSTOM")

    if p.shader in ("TERRAIN_4", "TWO_LAYER") and any(name in available and belongs(name) for name in ("blend_mask", "uv_scale")):
        header, body = layout.panel("adm_shader_blend_tiling", default_closed=False)
        header.label(text="Blend & Tiling")
        if body is not None:
            if "blend_mask" in available and belongs("blend_mask"):
                body.label(text=("RGBA: R/G/B/A = Layers 0/1/2/3" if p.shader == "TERRAIN_4"
                                 else "Red: black = Layer 0; white = Layer 1"))
                if p.shader == "TERRAIN_4" and p.shader_version == K.SHADER_PROFILE_V2:
                    body.label(text="Mask multiplies COLOR_1; zero weights select Layer 0", icon="INFO")
                else:
                    body.label(text="No mask: Layer 0", icon="INFO")
                _draw_shader_texture(body, p, available["blend_mask"], params["blend_mask"], "Blend mask")
            if "uv_scale" in available and belongs("uv_scale"):
                scale = available["uv_scale"]
                row = body.row(align=True)
                row.prop(scale, "use", text="")
                row.label(text="UV tiling")
                for i in range(4 if p.shader == "TERRAIN_4" else 2):
                    row = body.row(align=True)
                    row.active = scale.use
                    row.prop(scale, "value_vec", index=i, text=f"Layer {i}")
        remaining = [name for name in remaining if name not in ("blend_mask", "uv_scale")]

    groups = [(i, t, pfx, [n for n in names if belongs(n)]) for i, t, pfx, names in groups]
    groups = [g for g in groups if g[3]]
    if groups:
        layout.label(text="Shader layers and effects", icon="TEXTURE")
        layout.label(text="Checkboxes enable overrides", icon="INFO")
        for index, (identifier, title, prefix, names) in enumerate(groups):
            header, body = layout.panel(f"adm_shader_{identifier}", default_closed=index != 0)
            header.label(text=title)
            if body is not None:
                if prefix + "metallic_texture" in names:
                    body.label(text="Maps multiply factors; metallic defaults to 0", icon="INFO")
                draw_names(body, names, prefix)

    tex = [name for name in remaining if belongs(name) and params[name].get("type") == "TEXTURE"]
    val = [name for name in remaining if belongs(name) and params[name].get("type") != "TEXTURE"]
    if tex:
        tb = layout.box()
        tb.label(text="Shader Texture Parameters", icon="TEXTURE")
        draw_names(tb, tex)
    if val:
        vb = layout.box()
        vb.label(text="Shader Value Parameters", icon="PROPERTIES")
        vb.label(text="Editing a value enables its Override checkbox", icon="INFO")
        draw_names(vb, val)


def _draw_overview(lay, context, mat):
    p = mat.adm
    col = lay.column()
    col.use_property_split = True
    col.use_property_decorate = False
    alpha_mode_row = col.row()
    alpha_mode_row.enabled = p.shader not in ("CUTOUT", "DECAL", "GLASS", "FOLIAGE", "WATER")
    alpha_mode_row.prop(p, "alpha_mode")
    if p.alpha_mode in {"MASK", "AUTO"}:
        col.prop(p, "alpha_cutoff")
    lay.operator("adm.convert_materials", icon="MATERIAL")

    box = lay.box()
    box.label(text="Shader", icon="NODE_MATERIAL")
    col = box.column()
    col.use_property_split = True
    col.use_property_decorate = False
    if p.shader == "CUTOUT":
        col.prop(p, "shader")
        col.label(text="Alpha Mode: Mask (required by this profile)", icon="INFO")
    elif p.shader == "DECAL":
        col.prop(p, "shader")
        col.label(text="Alpha Mode: Blend (required by this profile)", icon="INFO")
    elif p.shader in ("GLASS", "WATER"):
        col.prop(p, "shader")
        col.label(text="Alpha Mode: Blend (required by this profile)", icon="INFO")
    elif p.shader == "FOLIAGE":
        col.prop(p, "shader")
        col.label(text="Mask alpha and two-sided rendering are required", icon="INFO")
    else:
        col.prop(p, "shader")
    if p.shader not in ("CUSTOM", "INTERACTIVE"):
        col.prop(p, "shader_version")
    if p.shader_key() in K.SHADER_LAYERED_HEIGHT_COUNTS:
        col.label(text="AO is previewed as diffuse-color darkening; parallax/POM UV offsets are not previewed",
                  icon="INFO")
    if p.shader == "LAYERED" and p.shader_version == "1.0.0":
        col.label(text="Viewport: layered preview (ADM Preview nodes, not exported)", icon="INFO")
    elif p.shader == "EMISSIVE":
        col.label(text="Uses the portable PBR Emissive Factor and Texture", icon="INFO")
    elif p.shader == "DECAL":
        col.label(text="Mesh overlay; uses ADM straight-alpha compositing", icon="INFO")
    elif p.shader == "INTERACTIVE":
        col.label(text="Static PBR fallback preview; runtime image is supplied by the engine", icon="INFO")
        col.label(text="Assign surface ID and UV to selected faces in Object properties", icon="INFO")
    elif p.shader == "CUSTOM":
        col.label(text="SHADER_FALLBACK: portable PBR preview", icon="INFO")
    elif p.shader not in ("CORE", "LAYERED", "CUTOUT", "EMISSIVE", "DECAL"):
        from .materials import has_profile_preview
        from .shader_preview import APPROXIMATE
        if not has_profile_preview(p.shader):
            col.label(text="SHADER_FALLBACK: profile data retained; preview uses portable PBR", icon="INFO")
        else:
            col.label(text="Viewport: ADM profile preview (ADM Preview nodes, not exported)", icon="INFO")
            if p.shader in APPROXIMATE:
                col.label(text="Light-dependent lobe is approximated with Principled BSDF", icon="ERROR")
            col.label(text="Export: portable PBR fallback + shader parameters", icon="EXPORT")
        for line in PROFILE_HINTS.get(p.shader, ()):
            col.label(text=line)
        if p.shader == "TERRAIN_4":
            col.operator("adm.terrain_guide", icon="INFO")
            col.operator("adm.material_terrain_from_pbr", icon="IMPORT")
        col.operator("adm.material_refresh_preview", icon="FILE_REFRESH")
    if p.shader == "CUSTOM":
        col.prop_search(p, "custom_shader", context.scene.adm_anim, "shaders", icon="SCRIPT")
    row = col.row(align=True)
    row.prop(p, "animation_id")
    row.operator("adm.material_auto_animation_id", icon="FILE_REFRESH", text="")
    if p.shader != "CORE" and not p.animation_id.strip():
        col.label(text="Shader materials need an Animation ID", icon="ERROR")

    from . import materials as M
    bsdf = M.principled_of(mat)
    if bsdf is not None:
        box = lay.box()
        box.label(text="Portable PBR factors", icon="MATERIAL")
        for key in ("Base Color", "Metallic", "Roughness", "Emission Color", "Emission Strength", "Alpha"):
            socket = bsdf.inputs.get(key)
            if socket is None:
                continue
            row = box.row()
            if socket.is_linked:
                row.label(text=f"{key}: connected", icon="LINKED")
            else:
                row.prop(socket, "default_value", text=key)


def _draw_shader(lay, context, mat):
    from .materials import scene_shader_registry
    p = mat.adm
    box = lay
    col = lay.column()
    col.label(text="Shader values and layer settings", icon="NODE_MATERIAL")
    if p.shader == "CORE":
        col.label(text="Core uses PBR factors in Material and maps in Textures", icon="INFO")
    registry = scene_shader_registry(context.scene)
    if p.shader == "LAYERED" and p.shader_version == "1.0.0":
        r = col.row(align=True)
        r.prop(p, "layer_factor")
        r.operator("adm.material_key_param", icon="KEYFRAME", text="").name = "layer_factor"
        col.prop(p, "layers_required")
        for label, rec in (("Base Layer", p.layer_base), ("Overlay Layer", p.layer_overlay)):
            hdr, body = lay.panel(f"adm_mat_{label.split()[0].lower()}", default_closed=label != "Base Layer")
            hdr.label(text=label)
            if body is not None:
                b = body.column()
                b.use_property_split = True
                for k in ("base_color", "metallic", "roughness", "emissive", "use_normal_factor"):
                    b.prop(rec, k)
                if rec.use_normal_factor:
                    b.prop(rec, "normal_factor")
        lay.operator("adm.material_layers_from_pbr", icon="IMPORT")
    elif p.shader == "CUSTOM" or K.has_color1_profile(p.shader, p.shader_version) \
            or p.shader not in ("CORE", "LAYERED", "CUTOUT", "EMISSIVE", "DECAL"):
        params = registry.get(p.shader_key())
        if params is None:
            if p.shader == "CUSTOM":
                col.label(text="Pick a shader definition (ADM > Shaders)", icon="ERROR")
        else:
            in_sync = sorted(v.name for v in p.params) == sorted(params)
            if p.shader == "CUSTOM" or not in_sync:
                r = box.row()
                r.alert = not in_sync
                r.operator("adm.material_sync_params", icon="FILE_REFRESH",
                           text="Sync Parameters" if in_sync else "Sync Parameters (out of date)")
            _draw_shader_params(lay, p, params, page="VALUES")
