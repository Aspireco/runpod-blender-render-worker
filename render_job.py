"""Render a frame range of the opened .blend. Runs inside Blender.

blender -b JOB.blend --python render_job.py -- JSON_ARGS
JSON_ARGS: {"start": 1, "end": 24, "step": 1, "out": "/tmp/out/f_", "scene": null,
            "resolution": [1920, 1080] or null, "percent": 100 or null, "engine": null or "EEVEE"}
Anything left null keeps the file's own setting, so a shot renders exactly as it was built.
"""
import json
import sys

import bpy

args = json.loads(sys.argv[sys.argv.index("--") + 1])
scene = bpy.data.scenes[args["scene"]] if args.get("scene") else bpy.context.scene
if args.get("engine"):
    scene.render.engine = {"EEVEE": "BLENDER_EEVEE_NEXT", "CYCLES": "CYCLES"}.get(args["engine"], args["engine"])
if args.get("resolution"):
    scene.render.resolution_x, scene.render.resolution_y = args["resolution"]
if args.get("percent"):
    scene.render.resolution_percentage = args["percent"]
scene.frame_start, scene.frame_end, scene.frame_step = args["start"], args["end"], args.get("step", 1)
scene.render.filepath = args["out"]
scene.render.image_settings.file_format = "PNG"
scene.render.image_settings.color_mode = "RGBA" if scene.render.film_transparent else "RGB"
scene.render.use_file_extension = True
bpy.ops.render.render(animation=True, scene=scene.name)
print("RENDER_DONE " + json.dumps({"scene": scene.name, "engine": scene.render.engine,
                                   "frames": [args["start"], args["end"]]}))
