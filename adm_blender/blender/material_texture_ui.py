"""Portable PBR texture slot UI and image file actions."""

def _uv_layer_names(context):
    ob = context.object
    return [layer.name for layer in ob.data.uv_layers] if ob is not None and ob.type == "MESH" else []


def _draw_image_file(layout, image):
    """Where the texture is stored, and the way to get it into (or back from) a file."""
    import os
    from .image_files import can_save, image_file_state, image_path
    state = image_file_state(image)
    if state is None:
        return
    row = layout.row(align=True)
    if state in ("EMBEDDED", "CHANGED"):
        row.label(text="Embedded in the scene" if state == "EMBEDDED" else "Has unsaved changes", icon="PACKAGE")
        button = row.row(align=True)
        button.enabled = can_save(image)
        button.operator("adm.image_save_file", text="Save as File", icon="FILE_TICK").image = image.name
        return
    path = image_path(image)
    if state == "MISSING":
        row.alert = True
        row.label(text=f"File not found: {os.path.basename(path)}", icon="ERROR")
        return
    row.label(text=os.path.basename(path), icon="FILE_IMAGE")
    if image.library is None:
        row.operator("adm.image_reload_file", text="Reload", icon="FILE_REFRESH").image = image.name
    row.operator("wm.path_open", text="", icon="FILEBROWSER").filepath = os.path.dirname(path)


def draw_texture_slots(lay, context, mat):
    """Sollumz-style texture parameter list for the portable PBR record."""
    from . import materials as M
    p = mat.adm
    box = lay
    title = "PBR textures" if p.shader == "CORE" else "Portable PBR fallback textures"
    box.label(text=title, icon="TEXTURE")
    if M.principled_of(mat) is None:
        box.label(text="No Principled BSDF: use Convert Materials To ADM", icon="ERROR")
        return
    uv_names = _uv_layer_names(context)
    for sid, label, key, _nc, icon in M.TEXTURE_SLOTS:
        state, node = M.slot_state(mat, sid)
        header, body = lay.panel(f"adm_texture_slot_{sid}", default_closed=sid != "BASE_COLOR")
        image = node.image if node is not None else None
        status = "Custom" if state == "CUSTOM" else "Assigned" if image is not None else "Empty"
        header.label(text=f"{label} · {status}", icon=icon)
        if body is None:
            continue
        col = body.column(align=True)
        head = col.row(align=True)
        head.label(text=label, icon=icon)
        head.operator("adm.material_texture_open", text="", icon="FILE_FOLDER").slot = sid
        if state == "CUSTOM":
            head.label(text="custom node setup", icon="NODETREE")
            for src in M.custom_source_candidates(mat, sid)[:3]:
                op = col.operator("adm.material_texture_adopt", icon="IMPORT",
                                  text=f"Use {src.label + ': ' if src.label else ''}{src.image.name}")
                op.slot, op.node = sid, src.name
            col.template_ID(p, "pick_" + sid.lower(), new="image.new", open="image.open")
            col.label(text="Picking a texture replaces the custom setup (nodes are kept)", icon="INFO")
            continue
        if node is None:
            col.template_ID(p, "pick_" + sid.lower(), new="image.new", open="image.open")
            continue
        head.operator("adm.material_texture_clear", text="", icon="X").slot = sid
        if node.image is not None:
            col.label(text=f"Current: {node.image.name}", icon="IMAGE_DATA")
            _draw_image_file(col, node.image)
        col.template_ID(p, "pick_" + sid.lower(), new="image.new", open="image.open")
        if node.image is None:
            col.label(text="Empty slot: pick an image or remove it", icon="ERROR")
        row = col.row(align=True)
        uvi = M.slot_uv_index(node, uv_names)
        for i in (0, 1):
            op = row.operator("adm.material_texture_uv", text=f"UV{i}", depress=uvi == i)
            op.slot, op.index = sid, i
        row.prop(node, "interpolation", text="")
        row.prop(node, "extension", text="")
        sub = col.column(align=True)
        sub.use_property_split = True
        sub.use_property_decorate = False
        bsdf = M.principled_of(mat)
        if sid == "BASE_COLOR":
            linked = M.slot_alpha_linked(mat)
            r = sub.row(align=True)
            r.operator("adm.material_texture_alpha", text="Alpha From Texture", icon="IMAGE_RGB_ALPHA",
                       depress=linked).use = not linked
        elif sid == "METALLIC_ROUGHNESS":
            for target in ("roughness", "metallic"):
                r = sub.row(align=True)
                r.enabled = M.pbr_channel_settings(mat, target.title()) is not None
                r.prop(p, f"pbr_{target}_channel", text=target.title())
                r.prop(p, f"pbr_{target}_invert", text="Invert")
        elif sid == "NORMAL":
            nm = M.normal_map_node(mat)
            if nm is not None:
                sub.prop(nm.inputs["Strength"], "default_value", text="Scale")
        elif sid == "OCCLUSION":
            sub.prop(p, "occlusion_strength", text="Strength")
        elif sid == "EMISSIVE":
            sub.prop(bsdf.inputs["Emission Strength"], "default_value", text="Strength")
    if uv_names and len(uv_names) < 2:
        box.label(text="UV1 needs a second UV map on the mesh", icon="INFO")
    if any(M.is_preview_node(node) for node in mat.node_tree.nodes):
        box.operator("adm.material_refresh_preview", icon="FILE_REFRESH")
        box.label(text="Refresh after manual node or sampler changes", icon="INFO")
