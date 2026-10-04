"""RunPod Serverless handler: render a frame range of a .blend with Blender 4.5.14.

Input (one of blend_b64 / blend_url / volume_path is required, unless selftest):
  {"selftest": true}                                   one EEVEE frame of a test scene + GPU report
  {"blend_b64": "<gzip+base64 .blend>",                a self-contained (packed) .blend, inline
   "blend_url": "https://...",                         or fetched from a URL
   "volume_path": "longform/jobs/EP01/SC02.blend",     or read from the network volume (/runpod-volume)
   "start": 1, "end": 24, "step": 1,
   "scene": null, "resolution": null, "percent": null, "engine": null,
   "return": "zip_b64" | "volume",                     frames back inline (zip) or written to the volume
   "out_dir": "longform/renders/EP01/SC02"}            volume folder when return = volume

Output: {"frames": [...], "seconds": 12.3, "per_frame_s": 0.5, "zip_b64": ... | "volume_dir": ...,
         "blender_log_tail": "..."}; errors come back as {"error": "..."} with the log tail.
"""
import base64
import gzip
import io
import json
import os
import subprocess
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

import runpod

BLENDER = os.environ.get("BLENDER", "/opt/blender/blender")
HERE = Path(__file__).parent
VOLUME = Path("/runpod-volume")
MAX_RETURN_BYTES = 18 * 1024 * 1024     # stay under RunPod's response size; ask for smaller chunks beyond it


def run_blender(args, timeout):
    """Run Blender headless. Try EGL first (no display); fall back to Xvfb + GLX if EGL is refused."""
    t0 = time.time()
    p = subprocess.run([BLENDER, "-b", *args], capture_output=True, text=True, timeout=timeout)
    log = p.stdout + p.stderr
    if p.returncode != 0 and ("EGL" in log or "GHOST" in log or "OpenGL" in log):
        p = subprocess.run(["xvfb-run", "-a", "-s", "-screen 0 1920x1080x24", BLENDER, "-b", *args],
                           capture_output=True, text=True, timeout=timeout)
        log += "\n--- retried under xvfb ---\n" + p.stdout + p.stderr
    return p.returncode, log, time.time() - t0


def gpu_info():
    try:
        return subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                               "--format=csv,noheader"], capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception as e:  # noqa: BLE001 - informational only
        return f"nvidia-smi failed: {e}"


def fetch_blend(job, work):
    path = work / "job.blend"
    if job.get("blend_b64"):
        raw = base64.b64decode(job["blend_b64"])
        path.write_bytes(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
    elif job.get("blend_url"):
        with urllib.request.urlopen(job["blend_url"], timeout=600) as r:
            path.write_bytes(r.read())
    elif job.get("volume_path"):
        src = VOLUME / job["volume_path"]
        if not src.exists():
            raise FileNotFoundError(f"{src} not on the network volume")
        return src
    else:
        raise ValueError("need blend_b64, blend_url or volume_path")
    return path


def volume_op(op, job):
    """Move a big .blend onto the network volume in pieces, with no storage credentials: every worker of the
    endpoint mounts the same volume, so parts written by different workers meet there.
      {"op": "put_chunk", "path": "longform/jobs/<id>/scene.blend", "index": 3, "data_b64": "..."}
      {"op": "assemble",  "path": "...", "total": 27, "sha256": "<of the whole file>"}
      {"op": "delete",    "path": "longform/jobs/<id>"}            (a folder under longform/ only)"""
    import hashlib
    import shutil
    if not VOLUME.exists():
        return {"error": "no network volume attached to this endpoint"}
    rel = Path(job["path"])
    if rel.is_absolute() or ".." in rel.parts or rel.parts[0] != "longform":
        return {"error": "volume paths must stay under longform/"}
    target = VOLUME / rel
    if op == "put_chunk":
        parts = target.parent / (target.name + ".parts")
        parts.mkdir(parents=True, exist_ok=True)
        data = base64.b64decode(job["data_b64"])
        (parts / f"{int(job['index']):05d}").write_bytes(data)
        return {"ok": True, "index": job["index"], "bytes": len(data)}
    if op == "assemble":
        parts = target.parent / (target.name + ".parts")
        files = sorted(parts.glob("*"))
        if len(files) != int(job["total"]):
            return {"error": f"{len(files)} of {job['total']} parts on the volume"}
        h = hashlib.sha256()
        with open(target, "wb") as out:
            for f in files:
                b = f.read_bytes()
                h.update(b)
                out.write(b)
        if job.get("sha256") and h.hexdigest() != job["sha256"]:
            target.unlink()
            return {"error": "checksum mismatch after assembly"}
        shutil.rmtree(parts)
        raw = target.read_bytes()[:2]
        if raw == b"\x1f\x8b":                      # gzip from the client: store the plain .blend
            data = gzip.decompress(target.read_bytes())
            target.write_bytes(data)
        return {"ok": True, "path": str(rel), "bytes": target.stat().st_size, "sha256": h.hexdigest()}
    if op == "delete":
        if target.exists():
            shutil.rmtree(target) if target.is_dir() else target.unlink()
        return {"ok": True}


_GL = None    # this worker's OpenGL renderer, probed once


def gl_renderer():
    """What Blender actually draws EEVEE with on this host. A host that grants CUDA but not the graphics
    capability gives Mesa llvmpipe (software): EEVEE then runs on the CPU, many times slower (seen 2026-10-03
    on an RTX PRO 6000 host)."""
    global _GL
    if _GL is None:
        with tempfile.TemporaryDirectory() as d:
            code, log, _ = run_blender(["--factory-startup", "--python", str(HERE / "selftest_scene.py"),
                                        "--", str(Path(d) / "probe.png")], timeout=600)
        rep = next((json.loads(l.split("SELFTEST ", 1)[1]) for l in log.splitlines() if l.startswith("SELFTEST ")), {})
        _GL = rep.get("gpu_renderer", "unknown")
    return _GL


def handler(event):
    job = event.get("input") or {}
    work = Path(tempfile.mkdtemp(prefix="render_"))
    try:
        if not job.get("selftest") and job.get("op") is None and not job.get("allow_software_gl"):
            r = gl_renderer()
            if "llvmpipe" in r.lower() or "softpipe" in r.lower() or r == "unknown":
                # refuse, and have RunPod replace this worker so a retry lands on a host with GPU OpenGL
                return {"error": f"NO_GPU_GL: Blender got '{r}' on {gpu_info()}; refusing to render on the CPU",
                        "refresh_worker": True}
        if job.get("selftest"):
            out = work / "selftest.png"
            code, log, secs = run_blender(["--factory-startup", "--python", str(HERE / "selftest_scene.py"),
                                           "--", str(out)], timeout=600)
            report = next((json.loads(l.split("SELFTEST ", 1)[1]) for l in log.splitlines()
                           if l.startswith("SELFTEST ")), None)
            return {"ok": code == 0 and out.exists(), "gpu": gpu_info(), "report": report, "seconds": round(secs, 1),
                    "png_b64": base64.b64encode(out.read_bytes()).decode() if out.exists() else None,
                    "blender_log_tail": log[-4000:]}

        op = job.get("op")
        if op in ("put_chunk", "assemble", "delete"):
            return volume_op(op, job)

        blend = fetch_blend(job, work)
        frames_dir = work / "frames"
        frames_dir.mkdir()
        args = {k: job.get(k) for k in ("scene", "resolution", "percent", "engine")}
        args.update(start=int(job["start"]), end=int(job["end"]), step=int(job.get("step", 1)),
                    out=str(frames_dir / "f_"))
        code, log, secs = run_blender([str(blend), "--python", str(HERE / "render_job.py"), "--", json.dumps(args)],
                                      timeout=int(job.get("timeout", 3000)))
        frames = sorted(frames_dir.glob("f_*.png"))
        expected = len(range(args["start"], args["end"] + 1, args["step"]))
        if code != 0 or len(frames) != expected:
            return {"error": f"blender exit {code}, {len(frames)}/{expected} frames", "gpu": gpu_info(),
                    "blender_log_tail": log[-6000:]}
        result = {"frames": [f.name for f in frames], "seconds": round(secs, 1),
                  "per_frame_s": round(secs / max(1, len(frames)), 3), "gpu": gpu_info(),
                  "blender_log_tail": log[-1500:]}
        if job.get("return", "zip_b64") == "volume":
            dest = VOLUME / job["out_dir"]
            dest.mkdir(parents=True, exist_ok=True)
            for f in frames:
                f.replace(dest / f.name)
            result["volume_dir"] = job["out_dir"]
            return result
        if job.get("return") == "mp4_b64":
            # 1080p PNG chunks are too big to return inline; a near-lossless H.264 chunk is a few MB.
            mp4 = work / "chunk.mp4"
            enc = subprocess.run(["ffmpeg", "-v", "error", "-y", "-framerate", str(job.get("fps", 24)),
                                  "-start_number", str(args["start"]), "-i", str(frames_dir / "f_%04d.png"),
                                  "-c:v", "libx264", "-crf", str(job.get("crf", 12)), "-preset", "medium",
                                  "-pix_fmt", "yuv420p", "-g", "24", str(mp4)], capture_output=True, text=True)
            if enc.returncode or not mp4.exists():
                return {"error": f"ffmpeg: {enc.stderr[-800:]}"}
            if mp4.stat().st_size > MAX_RETURN_BYTES:
                return {"error": f"chunk video is {mp4.stat().st_size / 1e6:.1f} MB: send fewer frames per job"}
            result["mp4_b64"] = base64.b64encode(mp4.read_bytes()).decode()
            return result
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:   # PNG is already compressed
            for f in frames:
                z.write(f, f.name)
        if buf.tell() > MAX_RETURN_BYTES:
            return {"error": f"frames are {buf.tell() / 1e6:.1f} MB, over the {MAX_RETURN_BYTES / 1e6:.0f} MB "
                             f"inline limit: send fewer frames per job or use return=volume"}
        result["zip_b64"] = base64.b64encode(buf.getvalue()).decode()
        return result
    except Exception as e:  # noqa: BLE001 - the error goes back to the caller instead of vanishing
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        for p in sorted(work.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        work.rmdir()


if __name__ == "__main__":
    runpod.serverless.start({"handler": handler})
