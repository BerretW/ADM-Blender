"""Scene isolation for guided import, analysis, preview and animation baking."""

from uuid import uuid4

import bpy


_COLLECTIONS = ("objects", "meshes", "armatures", "materials", "images", "textures", "actions",
                "node_groups", "collections", "cameras", "lights", "curves", "worlds")
_NAME_COLLECTIONS = ("objects", "meshes", "armatures", "materials", "actions")


class Transaction:
    """Remove created datablocks unless kept; restore the caller's scene context."""

    def __init__(self, context):
        self.context = context
        self.kept = False

    def __enter__(self):
        self.before = {name: {i.as_pointer() for i in getattr(bpy.data, name)} for name in _COLLECTIONS}
        scene = self.context.scene
        self.world = scene.world
        self.frame = (scene.frame_start, scene.frame_end, scene.frame_current, scene.frame_subframe,
                      scene.render.fps, scene.render.fps_base)
        layer = self.context.view_layer
        active = layer.objects.active
        self.active = active.as_pointer() if active is not None else None
        self.mode = active.mode if active is not None else "OBJECT"
        self.selected = {o.as_pointer() for o in layer.objects if o.select_get(view_layer=layer)}
        return self

    def keep(self):
        self.kept = True

    def created(self, name):
        return [i for i in getattr(bpy.data, name) if i.as_pointer() not in self.before[name]]

    def __exit__(self, exc_type, exc, tb):
        layer = self.context.view_layer
        active = layer.objects.active
        if active is not None and active.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        scene = self.context.scene
        start, end, frame, subframe, fps, fps_base = self.frame
        # Blender clamps one endpoint against the other. Restore the end
        # first if the import shortened the range below the original start.
        if start > scene.frame_end:
            scene.frame_end = end
        scene.frame_start, scene.frame_end = start, end
        scene.render.fps, scene.render.fps_base = fps, fps_base
        scene.world = self.world
        rollback = not self.kept or exc_type is not None
        if rollback:
            ids = [i for name in _COLLECTIONS for i in self.created(name)]
            if ids:
                bpy.data.batch_remove(ids)
        scene.frame_set(frame, subframe=subframe)
        active = None
        for obj in layer.objects:
            pointer = obj.as_pointer()
            selected = pointer in self.selected
            if obj.select_get(view_layer=layer) != selected:
                obj.select_set(selected, view_layer=layer)
            if pointer == self.active:
                active = obj
        layer.objects.active = active
        # A kept preview intentionally goes on to display/select its new model
        # in Object Mode. Analysis and failed imports return to the old mode.
        if rollback and active is not None and self.mode != "OBJECT":
            bpy.ops.object.mode_set(mode=self.mode)
        return False


class IsolatedNames:
    """Let importers see original source names without renaming existing scene assets."""

    def __enter__(self):
        self.renamed = []
        for name in _NAME_COLLECTIONS:
            collection = getattr(bpy.data, name)
            for item in list(collection):
                if item.library is None:
                    self.renamed.append((collection, item, item.name))
                    item.name = "__adm_hold_" + uuid4().hex
        return self

    def __exit__(self, exc_type, exc, tb):
        displaced = []
        for collection, item, original in self.renamed:
            try:
                # A kept preview can have the same name as an existing object,
                # material, etc. Park the newcomer before restoring the old name.
                other = collection.get((original, None))
                if other is not None and other != item:
                    displaced.append((other, original))
                    other.name = "__adm_hold_" + uuid4().hex
                item.name = original
            except ReferenceError:
                pass
        for item, original in displaced:
            # Blender allocates a unique suffix for the newly imported datablock.
            item.name = original
        return False
