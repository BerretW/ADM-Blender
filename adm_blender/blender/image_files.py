"""Turn images embedded in the scene into ordinary files that other programs can edit."""

import itertools
import os
import re

import bpy

from .materials import is_preview_node, source_bytes
from .unreal_rules import IMAGE_EXTENSIONS

_SIGNATURES = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"DDS ", ".dds"),
               (b"\xabKTX 20\xbb", ".ktx2"), (b"v/1\x01", ".exr"), (b"II*\x00", ".tif"),
               (b"MM\x00*", ".tif"), (b"BM", ".bmp"), (b"#?", ".hdr"), (b"8BPS", ".psd"))
_EXTENSIONS = (*IMAGE_EXTENSIONS, ".webp", ".hdr", ".psd")


def image_file_state(image):
    """'EMBEDDED', 'CHANGED' (unsaved edits), 'FILE', 'MISSING', or None when it is not a single still image."""
    if image.source not in ("FILE", "GENERATED"):
        return None
    if image.packed_file is not None or image.source == "GENERATED":
        return "EMBEDDED"
    if image.is_dirty:
        return "CHANGED"
    return "FILE" if os.path.isfile(image_path(image)) else "MISSING"


def image_path(image):
    return os.path.normpath(bpy.path.abspath(image.filepath, library=image.library)) if image.filepath else ""


def can_save(image):
    return image.library is None and image_file_state(image) in ("EMBEDDED", "CHANGED")


def material_images(mat):
    """Images used by the material's own nodes and its ADM shader parameters, each once."""
    found = {}
    visited = set()

    def visit(tree):
        if tree is None or tree in visited:
            return
        visited.add(tree)
        for node in tree.nodes:
            if is_preview_node(node):
                continue
            if node.type == "GROUP":
                visit(node.node_tree)
            elif node.type == "TEX_IMAGE" and node.image is not None:
                found[node.image] = None

    visit(mat.node_tree)
    for param in mat.adm.params:
        if param.image is not None:
            found[param.image] = None
    return list(found)


def _extension(data, image):
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    for signature, ext in _SIGNATURES:
        if data.startswith(signature):
            return ext
    if image.file_format in ("TARGA", "TARGA_RAW"):
        return ".tga"
    raise ValueError(f"image '{image.name}' uses a file format that cannot be saved")


def _stem(name):
    base, ext = os.path.splitext(name)
    if ext.lower() in _EXTENSIONS:
        name = base
    else:
        # Blender numbers duplicates after the extension: "wood.png.001".
        inner, inner_ext = os.path.splitext(base)
        if inner_ext.lower() in _EXTENSIONS and re.fullmatch(r"\.\d{3,}", ext):
            name = inner + ext
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "texture"


def suggested_name(image):
    changed = image.is_dirty or image.packed_file is None
    ext = (".exr" if image.is_float else ".png") if changed else _extension(source_bytes(image), image)
    return _stem(image.name) + ext


def _current_bytes(image):
    """File bytes of what the image shows now; original bytes when nothing was changed."""
    if image.is_dirty or image.packed_file is None:
        if not image.is_dirty:
            # Blender skips packing a generated image until its pixels are touched.
            image.pixels[0] = image.pixels[0]
            image.update()
        image.pack()
        if image.packed_file is None:
            raise ValueError(f"image '{image.name}' has no readable pixels")
        data = bytes(image.packed_file.data)
        if data.startswith(b"v/1\x01") and not image.colorspace_settings.is_data:
            # Blender packs float colour as linear, premultiplied EXR but keeps the old settings.
            image.colorspace_settings.name = "scene_linear"
            image.alpha_mode = "PREMUL"
        return data
    return bytes(image.packed_file.data)


def _write_new(folder, stem, ext, data):
    """Write without replacing anything; an existing file with the same content is reused."""
    for number in itertools.count():
        path = os.path.join(folder, f"{stem}_{number}{ext}" if number else stem + ext)
        try:
            handle = open(path, "xb")
        except FileExistsError:
            if os.path.isfile(path) and os.path.getsize(path) == len(data):
                with open(path, "rb") as existing:
                    if existing.read() == data:
                        return path
            continue
        try:
            with handle:
                handle.write(data)
        except OSError:
            os.remove(path)
            raise
        return path


def save_image_file(image, folder, name=None):
    """Write an embedded or changed image into ``folder`` and make the image use that file."""
    if not can_save(image):
        raise ValueError(f"image '{image.name}' cannot be saved as a file")
    data = _current_bytes(image)
    path = _write_new(folder, _stem(name or image.name), _extension(data, image), data)
    stored = path
    if bpy.data.is_saved and bpy.context.preferences.filepaths.use_relative_paths:
        try:
            stored = bpy.path.relpath(path)
        except ValueError:
            pass  # another drive
    image.filepath_raw = stored
    image.source = "FILE"
    image.unpack(method="REMOVE")
    image.reload()
    return path
