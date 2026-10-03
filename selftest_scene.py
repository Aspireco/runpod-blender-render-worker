"""Build a tiny EEVEE scene, render one frame, report which GPU backend actually drew it.

blender -b --factory-startup --python selftest_scene.py -- OUT.png
"""
import json
import sys

import bpy
import gpu

out = sys.argv[sys.argv.index("--") + 1]
scene = bpy.context.scene
scene.render.engine = "BLENDER_EEVEE_NEXT" if "BLENDER_EEVEE_NEXT" in {
    e.identifier for e in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items} else "BLENDER_EEVEE"
scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage = 640, 360, 100
scene.render.filepath = out
scene.render.image_settings.file_format = "PNG"
bpy.ops.render.render(write_still=True)
print("SELFTEST " + json.dumps({
    "engine": scene.render.engine,
    "gpu_backend": gpu.platform.backend_type_get(),
    "gpu_vendor": gpu.platform.vendor_get(),
    "gpu_renderer": gpu.platform.renderer_get(),
    "gpu_version": gpu.platform.version_get(),
}))
