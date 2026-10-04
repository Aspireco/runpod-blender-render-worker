# runpod-blender-render-worker

Headless **Blender 4.5.14 LTS** render worker for RunPod Serverless: a `.blend` and a frame range in,
PNG frames out. Built for the studio's long-form animation pipeline, so a shot renders the same here as
on the local RTX 3060 (same Blender, same EEVEE).

Image: `ghcr.io/aspireco/runpod-blender-render-worker:latest` (GitHub Actions, `.github/workflows/build.yml`).

## Requests

Check the GPU and EEVEE first:

```json
{"input": {"selftest": true}}
```

returns `ok`, the GPU, the OpenGL backend Blender actually used, one 640×360 frame and the log tail.

Render a chunk:

```json
{"input": {"blend_b64": "<gzip+base64 packed .blend>", "start": 1, "end": 24}}
```

- The `.blend` must be self-contained: images packed, libraries made local. The client
  (`longform/scripts/render_queue.py`) prepares a packed copy and never touches the source file.
- `blend_url` or `volume_path` (a file on the endpoint's network volume, `/runpod-volume/...`) instead of
  `blend_b64` for files over RunPod's 10 MB request limit.
- `scene`, `resolution`, `percent`, `engine` override the file; left out, the file's own settings render.
- `return`: `zip_b64` (default; refuses over 18 MB, so use smaller chunks) or `volume` with `out_dir`.

**Scenes over 10 MB** go through the network volume without storage keys: `{"op": "put_chunk", "path":
"longform/jobs/<id>/scene.blend", "index": i, "data_b64": ...}` for each piece (any worker; they share the volume),
then `{"op": "assemble", "path": ..., "total": n, "sha256": ...}`, then render with `"volume_path"` and
`"return": "mp4_b64"` (a near-lossless H.264 chunk instead of PNGs, which don't fit a response at 1080p), then
`{"op": "delete", "path": "longform/jobs/<id>"}`. Volume ops refuse any path outside `longform/`.

Output: `frames`, `seconds`, `per_frame_s`, `gpu`, and `zip_b64` or `volume_dir`; errors come back as
`{"error": ..., "blender_log_tail": ...}`.

## EEVEE on a headless GPU

EEVEE needs an OpenGL context. The image asks the NVIDIA runtime for the `graphics` capability and
registers the NVIDIA EGL vendor, so Blender renders on the GPU without a display. If a host only grants
`compute`, the handler retries under Xvfb and the selftest reports the renderer Blender ended up with; a
software renderer (llvmpipe) there means that host can't do EEVEE.

## Licence

The worker code is MIT. Blender is GPL-2.0-or-later and is downloaded unmodified from
download.blender.org at build time.
