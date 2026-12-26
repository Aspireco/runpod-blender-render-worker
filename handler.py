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

import nvgl

BLENDER = os.environ.get("BLENDER", "/opt/blender/blender")
HERE = Path(__file__).parent
VOLUME = Path("/runpod-volume")
MAX_RETURN_BYTES = 18 * 1024 * 1024     # stay under RunPod's response size; ask for smaller chunks beyond it


def run_blender(args, timeout):
    """Run Blender headless. Try EGL first (no display); fall back to Xvfb + GLX if EGL is refused."""
    env = {**os.environ, **nvgl.ensure()}     # the host's NVIDIA EGL, fetched if the platform left it out
    t0 = time.time()
    p = subprocess.run([BLENDER, "-b", *args], capture_output=True, text=True, timeout=timeout, env=env)
    log = p.stdout + p.stderr
    if p.returncode != 0 and ("EGL" in log or "GHOST" in log or "OpenGL" in log):
        p = subprocess.run(["xvfb-run", "-a", "-s", "-screen 0 1920x1080x24", BLENDER, "-b", *args],
                           capture_output=True, text=True, timeout=timeout, env=env)
        log += "\n--- retried under xvfb ---\n" + p.stdout + p.stderr
    return p.returncode, log, time.time() - t0


def gpu_info():
    try:
        return subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                               "--format=csv,noheader"], capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception as e:  # noqa: BLE001 - informational only
        return f"nvidia-smi failed: {e}"


MAX_BLEND_BYTES = 4 * 1024 ** 3


def fetch_url(url, dest):
    """Download to dest: https only, to a public address. The replica holds a managed identity, so the
    metadata endpoint (169.254.169.254) and private hosts must be unreachable through a job's URL. The
    connection goes to the address that was checked (no second DNS lookup to rebind), with the hostname kept
    for SNI, certificate check and Host. No redirects. Streamed with a running 4 GiB cap. Same code as
    Aspireco/runpod-diffusers-worker blender5-render (2026-11-24); this worker used plain urlopen until 2026-12-26."""
    import http.client
    import ipaddress
    import socket
    import ssl
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname:
        raise ValueError("blend_url must be https")
    port = u.port or 443
    addrs = [i[4][0] for i in socket.getaddrinfo(u.hostname, port, proto=socket.IPPROTO_TCP)]
    if not addrs or any(not ipaddress.ip_address(a).is_global for a in addrs):
        raise ValueError("blend_url resolves to a non-public address")
    ip, ctx = addrs[0], ssl.create_default_context()

    class Pinned(http.client.HTTPSConnection):
        def connect(self):
            sock = socket.create_connection((ip, port), timeout=self.timeout)
            self.sock = ctx.wrap_socket(sock, server_hostname=u.hostname)

    conn = Pinned(u.hostname, port, timeout=600, context=ctx)
    try:
        conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""))
        r = conn.getresponse()
        if r.status != 200:
            raise ValueError(f"blend_url returned HTTP {r.status} (redirects are not followed)")
        total = 0
        with open(dest, "wb") as f:
            while chunk := r.read(8 * 1024 * 1024):
                total += len(chunk)
                if total > MAX_BLEND_BYTES:
                    raise ValueError("blend_url is over 4 GiB")
                f.write(chunk)
    finally:
        conn.close()


def volume_path(value, what, prefix=("longform",), min_parts=2):
    """`value` as a path on the network volume. Every job field that names one goes through here (volume_path,
    out_dir, the volume ops' path): relative, starting with `prefix`, no '..', at least min_parts components, and
    still under VOLUME/longform once resolved, so a symlink on the share cannot lead out either. Before 2026-12-26
    out_dir and volume_path were joined unchecked, and a bare "longform" passed the ops' check (delete took the lot)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} is required")
    rel = Path(value)
    if rel.is_absolute() or ".." in rel.parts or len(rel.parts) < min_parts or rel.parts[:len(prefix)] != prefix:
        raise ValueError(f"{what} must be a path under {'/'.join(prefix)}/ with at least {min_parts} parts, "
                         f"not {value!r}")
    root = (VOLUME / "longform").resolve()
    target = (VOLUME / rel).resolve()
    if root not in target.parents:
        raise ValueError(f"{what} resolves outside longform/")
    return target


def gunzip_capped(src, dest):
    """Unpack gzip from the open binary file src into dest in 8 MiB pieces, stopping past MAX_BLEND_BYTES:
    gzip.decompress would unpack a small gzip of zeros to any size, in memory and then onto the share."""
    total = 0
    with gzip.GzipFile(fileobj=src) as g, open(dest, "wb") as out:
        while chunk := g.read(8 * 1024 * 1024):
            total += len(chunk)
            if total > MAX_BLEND_BYTES:
                raise ValueError(f"the .blend unpacks to over {MAX_BLEND_BYTES:,} bytes")
            out.write(chunk)


def fetch_blend(job, work):
    path = work / "job.blend"
    if job.get("blend_b64"):
        raw = base64.b64decode(job["blend_b64"])
        if raw[:2] == b"\x1f\x8b":
            gunzip_capped(io.BytesIO(raw), path)    # a partial file is removed with the work dir
        else:
            path.write_bytes(raw)
    elif job.get("blend_url"):
        fetch_url(job["blend_url"], path)
    elif job.get("volume_path"):
        src = volume_path(job["volume_path"], "volume_path")
        if not src.exists():
            raise FileNotFoundError(f"{job['volume_path']} not on the network volume")
        return src
    else:
        raise ValueError("need blend_b64, blend_url or volume_path")
    return path


def volume_op(op, job):
    """Move a big .blend onto the network volume in pieces, with no storage credentials: every worker of the
    endpoint mounts the same volume, so parts written by different workers meet there.
      {"op": "put_chunk", "path": "longform/jobs/<id>/scene.blend", "index": 3, "data_b64": "..."}
      {"op": "assemble",  "path": "...", "total": 27, "sha256": "<of the whole file>"}
      {"op": "delete",    "path": "longform/jobs/<id>"}            (a job folder, longform/jobs/<id> or deeper)"""
    import hashlib
    import shutil
    if not VOLUME.exists():
        return {"error": "no network volume attached to this endpoint"}
    try:
        if op == "delete":
            target = volume_path(job.get("path"), "path", prefix=("longform", "jobs"), min_parts=3)
        else:
            target = volume_path(job.get("path"), "path")
    except ValueError as e:
        return {"error": str(e)}
    rel = Path(job["path"])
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
        h, total = hashlib.sha256(), 0
        try:
            with open(target, "wb") as out:
                for f in files:
                    b = f.read_bytes()
                    total += len(b)
                    if total > MAX_BLEND_BYTES:
                        raise ValueError(f"the assembled file is over {MAX_BLEND_BYTES:,} bytes")
                    h.update(b)
                    out.write(b)
        except ValueError as e:
            target.unlink(missing_ok=True)
            shutil.rmtree(parts, ignore_errors=True)
            return {"error": str(e)}
        if job.get("sha256") and h.hexdigest() != job["sha256"]:
            target.unlink()
            return {"error": "checksum mismatch after assembly"}
        shutil.rmtree(parts)
        with open(target, "rb") as f:
            gz = f.read(2) == b"\x1f\x8b"           # two bytes, not the whole file read into memory
        if gz:                                      # gzip from the client: store the plain .blend
            tmp = target.with_name(target.name + ".unpacking")
            try:
                with open(target, "rb") as f:
                    gunzip_capped(f, tmp)
            except Exception as e:  # noqa: BLE001 - a bomb, a broken body (zlib.error), a short file: nothing stays
                tmp.unlink(missing_ok=True)
                target.unlink(missing_ok=True)
                return {"error": f"{type(e).__name__}: {e}"}
            os.replace(tmp, target)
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
                return {"error": f"NO_GPU_GL: Blender got '{r}' on {gpu_info()}; refusing to render on the CPU"
                                 f" (nvgl: {nvgl.status()})",
                        "refresh_worker": True}
        if job.get("selftest"):
            out = work / "selftest.png"
            code, log, secs = run_blender(["--factory-startup", "--python", str(HERE / "selftest_scene.py"),
                                           "--", str(out)], timeout=600)
            report = next((json.loads(l.split("SELFTEST ", 1)[1]) for l in log.splitlines()
                           if l.startswith("SELFTEST ")), None)
            return {"ok": code == 0 and out.exists(), "gpu": gpu_info(), "report": report, "seconds": round(secs, 1),
                    "nvgl": nvgl.status(),
                    "png_b64": base64.b64encode(out.read_bytes()).decode() if out.exists() else None,
                    "blender_log_tail": log[-4000:]}

        op = job.get("op")
        if op in ("put_chunk", "assemble", "delete"):
            return volume_op(op, job)

        # checked before any download or render time is spent
        dest = volume_path(job.get("out_dir"), "out_dir") if job.get("return", "zip_b64") == "volume" else None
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
        if dest is not None:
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
