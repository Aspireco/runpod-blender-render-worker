"""NVIDIA OpenGL/EGL for EEVEE on hosts that no longer mount it.

Azure Container Apps serverless GPUs stopped mounting the driver's graphics libraries (libEGL_nvidia,
libnvidia-eglcore, libnvidia-glcore, libGLX_nvidia, libnvoptix) some time after 2026-10-19, although the job
still asks for NVIDIA_DRIVER_CAPABILITIES=graphics; CUDA and the video libraries still come. Without them glvnd
falls back to Mesa llvmpipe and EEVEE renders on the CPU (found 2026-12-26 on the Canada T4, driver 580.178.04,
the container running as uid 10000 since the platform's non-root change).

ensure() fetches the libnvidia-gl package of exactly the host driver's version from NVIDIA's CUDA apt repository,
checks its SHA256 against the repository index, unpacks it under /tmp (no root needed) and returns the environment
that points glvnd and the loader at it. Userspace and kernel module must be the same version, which is why this
runs at start-up instead of baking one version into the image: Azure changes the driver patch without notice.
It does nothing when the host provides NVIDIA EGL itself, and never raises: on any failure Blender falls back to
Mesa as before and the handler's GL gate refuses EEVEE jobs, with the reason from status().
"""
import ctypes
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

REPO_BASE = "https://developer.download.nvidia.com/compute/cuda/repos"
DEST = Path(os.environ.get("NVGL_DIR", "/tmp/nvgl"))
PROC_VERSION = Path("/proc/driver/nvidia/version")
OS_RELEASE = Path("/etc/os-release")
MESA_VENDOR = "/usr/share/glvnd/egl_vendor.d/50_mesa.json"
MAX_DEB_BYTES = 600 * 1024 ** 2
_STATE = None    # (env, status) once ensure() has run


def driver_version(text=None):
    """'580.178.04' from /proc/driver/nvidia/version, or None."""
    if text is None:
        try:
            text = PROC_VERSION.read_text()
        except OSError:
            return None
    m = re.search(r"Kernel Module(?: for \S+)?\s+(\d{3}\.\d+(?:\.\d+)?)\b", text) or \
        re.search(r"\b(\d{3}\.\d{2,3}(?:\.\d{2})?)\b", text)
    return m.group(1) if m else None


def repo_url(os_release=None):
    """The CUDA repository for this image's Ubuntu release (ubuntu2204 if unknown)."""
    if os_release is None:
        try:
            os_release = OS_RELEASE.read_text()
        except OSError:
            os_release = ""
    m = re.search(r'^VERSION_ID="?(\d+)\.(\d+)"?', os_release, re.M)
    rel = f"ubuntu{m.group(1)}{m.group(2)}" if m and "ubuntu" in os_release.lower() else "ubuntu2204"
    return f"{REPO_BASE}/{rel}/x86_64"


def find_package(index_text, version):
    """The libnvidia-gl-<major> amd64 stanza whose version is exactly `version` (any packaging suffix)."""
    want = f"libnvidia-gl-{version.split('.')[0]}"
    for stanza in index_text.split("\n\n"):
        f = dict(line.split(": ", 1) for line in stanza.splitlines() if ": " in line and not line.startswith(" "))
        if f.get("Package") == want and f.get("Architecture") == "amd64" and \
                f.get("Version", "").split("-", 1)[0] == version and f.get("Filename") and f.get("SHA256"):
            return {"filename": f["Filename"].lstrip("./"), "sha256": f["SHA256"].lower(),
                    "size": int(f.get("Size", "0") or 0), "version": f["Version"]}
    return None


def host_has_nvidia_egl():
    try:
        ctypes.CDLL("libEGL_nvidia.so.0")
        return True
    except OSError:
        return False


def _get(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": "blender-render-worker"})
    return urllib.request.urlopen(req, timeout=timeout)     # noqa: S310 - fixed https host below


def download(url, dest, sha256, size):
    """Stream to dest with a size cap; refuse a hash or size mismatch (the file is removed)."""
    if not url.startswith("https://developer.download.nvidia.com/"):
        raise ValueError(f"refusing {url}")
    h, n = hashlib.sha256(), 0
    try:
        with _get(url) as r, open(dest, "wb") as out:
            while chunk := r.read(8 << 20):
                n += len(chunk)
                if n > MAX_DEB_BYTES or (size and n > size):
                    raise ValueError(f"download larger than expected ({n} bytes)")
                h.update(chunk)
                out.write(chunk)
        if size and n != size:
            raise ValueError(f"download is {n} bytes, index says {size}")
        if h.hexdigest() != sha256:
            raise ValueError(f"sha256 mismatch: got {h.hexdigest()}, index says {sha256}")
    except BaseException:
        Path(dest).unlink(missing_ok=True)
        raise


def env_for(libdir, vendor_json):
    """Environment for Blender: the fetched NVIDIA vendor first, Mesa kept as the fallback the GL gate catches."""
    ld = os.environ.get("LD_LIBRARY_PATH", "")
    return {"__EGL_VENDOR_LIBRARY_FILENAMES": f"{vendor_json}:{MESA_VENDOR}",
            "LD_LIBRARY_PATH": f"{libdir}:{ld}" if ld else str(libdir)}


def install(version, repo=None, dest=DEST):
    """Fetch, verify and unpack libnvidia-gl for `version` into dest/version; return (libdir, vendor_json)."""
    target = dest / version
    vendor = target / "10_nvidia.json"
    libdir = target / "root/usr/lib/x86_64-linux-gnu"
    if vendor.exists() and (libdir / "libEGL_nvidia.so.0").exists():
        return libdir, vendor
    repo = repo or repo_url()
    with _get(f"{repo}/Packages.gz") as r:
        index = gzip.decompress(r.read()).decode("utf-8", "replace")
    pkg = find_package(index, version)
    if not pkg:
        raise LookupError(f"no libnvidia-gl package for driver {version} in {repo}")
    dest.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{version}.", dir=dest))
    try:
        deb = work / "gl.deb"
        download(f"{repo}/{pkg['filename']}", deb, pkg["sha256"], pkg["size"])
        subprocess.run(["dpkg-deb", "-x", str(deb), str(work / "root")], check=True, capture_output=True, timeout=600)
        deb.unlink()
        egl = work / "root/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so.0"
        if not egl.exists():
            raise FileNotFoundError("libEGL_nvidia.so.0 not in the package")
        (work / "10_nvidia.json").write_text(json.dumps(
            {"file_format_version": "1.0.0", "ICD": {"library_path": str(libdir / "libEGL_nvidia.so.0")}}))
        if target.exists():
            shutil.rmtree(target)
        os.replace(work, target)          # the vendor file names the final path, valid once this lands
    finally:
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
    return libdir, vendor


def ensure():
    """Extra environment for Blender (empty when not needed or not possible). Runs once; never raises."""
    global _STATE
    if _STATE is None:
        if host_has_nvidia_egl():
            _STATE = ({}, "host provides NVIDIA EGL")
        else:
            ver = driver_version()
            if not ver:
                _STATE = ({}, "no NVIDIA driver version in /proc")
            else:
                try:
                    libdir, vendor = install(ver)
                    _STATE = (env_for(libdir, vendor), f"fetched libnvidia-gl {ver}")
                except Exception as e:  # noqa: BLE001 - Mesa fallback, and the GL gate says why
                    _STATE = ({}, f"libnvidia-gl {ver} fetch failed: {type(e).__name__}: {e}")
        print(f"[nvgl] {_STATE[1]}", flush=True)
    return dict(_STATE[0])


def status():
    return _STATE[1] if _STATE else "not run"
