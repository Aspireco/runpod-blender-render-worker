"""Checks of nvgl.py (NVIDIA EGL fetched to match the host driver), run at image build: no GPU, no network.

A fake libnvidia-gl .deb is built with dpkg-deb and served from memory, so the real download, hash check,
unpack and vendor file are exercised; a wrong hash, a non-NVIDIA URL, a missing package and a missing driver
must all leave Blender on its old path without raising. Also checks that run_blender passes the environment on.
"""
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.modules.setdefault("runpod", types.SimpleNamespace(serverless=types.SimpleNamespace(start=lambda c: None)))
sys.path.insert(0, str(HERE))
import nvgl  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + (f"  ({detail})" if detail and not cond else ""), flush=True)
    if not cond:
        FAILS.append(name)


V = "580.178.04"
OPEN_580 = ("NVRM version: NVIDIA UNIX Open Kernel Module for x86_64  580.178.04  Release Build  (root@gpu000AG4)"
            "  Sat Dec 26 08:50:50 UTC 2026\nGCC version:  gcc version 12.2.0\n")
PROP_550 = "NVRM version: NVIDIA UNIX x86_64 Kernel Module  550.54.15  Tue Mar  5 22:23:56 UTC 2024\n"
check("version: open kernel module line", nvgl.driver_version(OPEN_580) == V, nvgl.driver_version(OPEN_580))
check("version: proprietary module line", nvgl.driver_version(PROP_550) == "550.54.15")
check("version: nothing to read", nvgl.driver_version("no driver here") is None)
check("repo: ubuntu 22.04", nvgl.repo_url('NAME="Ubuntu"\nVERSION_ID="22.04"\n').endswith("/ubuntu2204/x86_64"))
check("repo: ubuntu 24.04", nvgl.repo_url('NAME="Ubuntu"\nVERSION_ID="24.04"\n').endswith("/ubuntu2404/x86_64"))
check("repo: unknown falls back to 22.04", nvgl.repo_url("").endswith("/ubuntu2204/x86_64"))

# a fake libnvidia-gl package, built the way NVIDIA's is laid out
build = Path(tempfile.mkdtemp(prefix="deb_"))
pkgroot = build / "pkg"
(pkgroot / "DEBIAN").mkdir(parents=True)
(pkgroot / "DEBIAN/control").write_text(
    f"Package: libnvidia-gl-580\nVersion: {V}-1ubuntu1\nArchitecture: amd64\nMaintainer: test\nDescription: test\n")
lib = pkgroot / "usr/lib/x86_64-linux-gnu"
lib.mkdir(parents=True)
(lib / f"libEGL_nvidia.so.{V}").write_bytes(b"\x7fELF fake")
os.symlink(f"libEGL_nvidia.so.{V}", lib / "libEGL_nvidia.so.0")
(lib / f"libnvidia-eglcore.so.{V}").write_bytes(b"\x7fELF fake")
deb = build / "gl.deb"
subprocess.run(["dpkg-deb", "--root-owner-group", "-b", str(pkgroot), str(deb)], check=True, capture_output=True)
DEB = deb.read_bytes()
SHA = hashlib.sha256(DEB).hexdigest()


def index(sha=SHA, size=len(DEB), version=f"{V}-1ubuntu1"):
    stanzas = [
        f"Package: libnvidia-gl-580\nVersion: {version}\nArchitecture: i386\nFilename: ./wrong-arch.deb\n"
        f"Size: 1\nSHA256: {'0' * 64}",
        f"Package: libnvidia-gl-580\nVersion: 580.177.01-1ubuntu1\nArchitecture: amd64\nFilename: ./wrong-ver.deb\n"
        f"Size: 1\nSHA256: {'0' * 64}",
        f"Package: libnvidia-gl-580\nVersion: {version}\nArchitecture: amd64\nDepends: libc6 (>= 2.10),\n"
        f" libx11-6\nFilename: ./libnvidia-gl-580_{V}-1ubuntu1_amd64.deb\nSize: {size}\nSHA256: {sha}",
    ]
    return "\n\n".join(stanzas) + "\n"


REPO = "https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2204/x86_64"
SERVED = {}
CALLS = []


def fake_get(url, timeout=120):
    CALLS.append(url)
    if url not in SERVED:
        raise OSError(f"404 {url}")
    return io.BytesIO(SERVED[url])


nvgl._get = fake_get
pkg = nvgl.find_package(index(), V)
check("index: picks the amd64 package of exactly this version",
      pkg and pkg["filename"] == f"libnvidia-gl-580_{V}-1ubuntu1_amd64.deb" and pkg["sha256"] == SHA, pkg)
check("index: no package for another driver", nvgl.find_package(index(), "999.1.2") is None)


def serve(idx):
    SERVED.clear()
    SERVED[f"{REPO}/Packages.gz"] = gzip.compress(idx.encode())
    SERVED[f"{REPO}/libnvidia-gl-580_{V}-1ubuntu1_amd64.deb"] = DEB


# install: real download, hash, dpkg-deb unpack, vendor file
dest = Path(tempfile.mkdtemp(prefix="nvgl_"))
serve(index())
libdir, vendor = nvgl.install(V, repo=REPO, dest=dest)
data = json.loads(vendor.read_text())
check("install: vendor file names the unpacked libEGL_nvidia by absolute path",
      Path(data["ICD"]["library_path"]).is_absolute() and Path(data["ICD"]["library_path"]).exists(), data)
check("install: eglcore unpacked next to it", (libdir / f"libnvidia-eglcore.so.{V}").exists())
check("install: no download or work dir left", sorted(p.name for p in dest.iterdir()) == [V],
      sorted(p.name for p in dest.iterdir()))
env = nvgl.env_for(libdir, vendor)
check("env: NVIDIA vendor first, Mesa kept as fallback",
      env["__EGL_VENDOR_LIBRARY_FILENAMES"] == f"{vendor}:{nvgl.MESA_VENDOR}", env)
check("env: library dir first on LD_LIBRARY_PATH", env["LD_LIBRARY_PATH"].split(":")[0] == str(libdir))
CALLS.clear()
nvgl.install(V, repo=REPO, dest=dest)
check("install: second call reuses the unpacked copy", CALLS == [], CALLS)

# a wrong hash or size is refused and leaves nothing behind
dest2 = Path(tempfile.mkdtemp(prefix="nvgl_"))
serve(index(sha="f" * 64))
try:
    nvgl.install(V, repo=REPO, dest=dest2)
    check("install: wrong sha256 refused", False, "no error")
except ValueError as e:
    check("install: wrong sha256 refused", "sha256" in str(e), str(e))
check("install: nothing left after a refused download", list(dest2.iterdir()) == [], list(dest2.iterdir()))
serve(index(size=len(DEB) - 10))
try:
    nvgl.install(V, repo=REPO, dest=dest2)
    check("install: wrong size refused", False, "no error")
except ValueError as e:
    check("install: wrong size refused", "larger" in str(e) or "bytes" in str(e), str(e))
try:
    nvgl.download("https://example.com/x.deb", dest2 / "x", SHA, 0)
    check("download: only NVIDIA's repository", False, "no error")
except ValueError:
    check("download: only NVIDIA's repository", True)
serve(index())
try:
    nvgl.install("581.1.1", repo=REPO, dest=dest2)
    check("install: unknown driver version is a LookupError", False, "no error")
except LookupError:
    check("install: unknown driver version is a LookupError", True)


# ensure(): never raises, says why
def run_ensure(host=False, proc=OPEN_580, fail=None):
    nvgl._STATE = None
    nvgl.host_has_nvidia_egl = lambda: host
    pv = Path(tempfile.mkdtemp(prefix="proc_")) / "version"
    if proc is not None:
        pv.write_text(proc)
    nvgl.PROC_VERSION = pv
    real = nvgl.install
    nvgl.install = (lambda v: (_ for _ in ()).throw(fail)) if fail else (lambda v: real(v, repo=REPO, dest=dest))
    try:
        return nvgl.ensure(), nvgl.status()
    finally:
        nvgl.install = real


e, st = run_ensure(host=True)
check("ensure: host provides NVIDIA EGL -> nothing to do", e == {} and st.startswith("host"), (e, st))
e, st = run_ensure(proc=None)
check("ensure: no driver -> nothing, says so", e == {} and "no NVIDIA driver" in st, (e, st))
e, st = run_ensure(fail=OSError("network down"))
check("ensure: fetch failure -> nothing, no raise, says why", e == {} and "network down" in st, (e, st))
e, st = run_ensure()
check("ensure: missing EGL -> fetched environment",
      e.get("__EGL_VENDOR_LIBRARY_FILENAMES", "").startswith(str(dest)) and st.startswith("fetched"), (e, st))

# run_blender passes the environment to Blender (both the EGL try and the xvfb retry)
import handler as H  # noqa: E402

seen = []
H.nvgl.ensure = lambda: {"__EGL_VENDOR_LIBRARY_FILENAMES": "/x/10_nvidia.json", "LD_LIBRARY_PATH": "/x"}


def fake_run(cmd, **kw):
    seen.append(kw.get("env") or {})
    return types.SimpleNamespace(returncode=1 if len(seen) == 1 else 0, stdout="EGL Error", stderr="")


real_run = H.subprocess.run
H.subprocess.run = fake_run
try:
    H.run_blender(["--version"], timeout=5)
finally:
    H.subprocess.run = real_run
check("run_blender: both attempts get the NVIDIA vendor env",
      len(seen) == 2 and all(s.get("__EGL_VENDOR_LIBRARY_FILENAMES") == "/x/10_nvidia.json" for s in seen), seen)
check("run_blender: rest of the environment kept", all("PATH" in s for s in seen))

for d in (build, dest, dest2):
    shutil.rmtree(d, ignore_errors=True)
print(f"{len(FAILS)} failure(s)" if FAILS else "all nvgl checks passed", flush=True)
sys.exit(1 if FAILS else 0)
