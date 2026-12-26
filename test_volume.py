"""Volume and input checks of handler.py, run at image build (and locally): no Blender, no GPU, no network.

Every job field that names a path on the network volume stays under longform/ (absolute paths, '..', a bare
"longform" and symlinks that lead out are refused); delete only takes a job folder (longform/jobs/<id>); gzip is
unpacked in pieces with a cap, inline and after assemble; out_dir is checked before any render time is spent;
blend_url refuses http and private addresses. Security review of 2026-12-26 (blender5-render, same contract here).
"""
import base64
import gzip
import hashlib
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.modules.setdefault("runpod", types.SimpleNamespace(serverless=types.SimpleNamespace(start=lambda c: None)))
sys.path.insert(0, str(HERE))
import handler as H  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + (f"  ({detail})" if detail and not cond else ""), flush=True)
    if not cond:
        FAILS.append(name)


def fresh_volume():
    root = Path(tempfile.mkdtemp(prefix="vol_"))
    H.VOLUME = root
    (root / "longform" / "jobs" / "abc").mkdir(parents=True)
    (root / "longform" / "jobs" / "abc" / "scene.blend").write_bytes(b"BLENDER-v405")
    (root / "longform" / "renders" / "EP01").mkdir(parents=True)
    (root / "outside.txt").write_text("keep")
    return root


def run(job):
    return H.handler({"input": {"allow_software_gl": True, **job}})


root = fresh_volume()

# delete: only a job folder
for bad in ("longform", "longform/", "longform/jobs", "longform/renders", "longform/renders/EP01", "", None,
            "/longform/jobs/abc", "longform/../longform/jobs/abc", "longform/jobs/../renders/EP01"):
    r = run({"op": "delete", "path": bad})
    check(f"delete {bad!r} refused", "error" in r, r)
check("longform/ still there after the refused deletes",
      (root / "longform" / "jobs" / "abc" / "scene.blend").exists() and (root / "longform" / "renders" / "EP01").exists())
r = run({"op": "delete", "path": "longform/jobs/abc"})
check("delete longform/jobs/abc works", r.get("ok") is True and not (root / "longform" / "jobs" / "abc").exists(), r)

# put_chunk / assemble paths
root = fresh_volume()
for bad in ("", "longform", "/etc/x.blend", "longform/../outside.txt", "jobs/abc/scene.blend", "../x"):
    r = run({"op": "put_chunk", "path": bad, "index": 0, "data_b64": base64.b64encode(b"x").decode()})
    check(f"put_chunk {bad!r} refused", "error" in r, r)
check("nothing written outside longform/", sorted(p.name for p in root.iterdir()) == ["longform", "outside.txt"],
      sorted(p.name for p in root.iterdir()))

# a symlink on the share that leads out of longform/
try:
    os.symlink(root, root / "longform" / "jobs" / "link", target_is_directory=True)
    linked = True
except (OSError, NotImplementedError):
    linked = False
if linked:
    r = run({"op": "put_chunk", "path": "longform/jobs/link/x.blend", "index": 0,
             "data_b64": base64.b64encode(b"x").decode()})
    check("put_chunk through a symlink out of longform/ refused", "error" in r, r)
    r = run({"op": "delete", "path": "longform/jobs/link/longform"})
    check("delete through a symlink out of longform/ refused", "error" in r and (root / "longform").exists(), r)
else:
    print("skip symlink checks (no symlink permission here)")


def upload(path, blob, size=1000):
    pieces = [blob[i:i + size] for i in range(0, len(blob), size)]
    for i, piece in enumerate(pieces):
        r = run({"op": "put_chunk", "path": path, "index": i, "data_b64": base64.b64encode(piece).decode()})
        assert r.get("ok"), r
    return run({"op": "assemble", "path": path, "total": len(pieces), "sha256": hashlib.sha256(blob).hexdigest()})


# assemble: gzip unpacked with a cap, the plain file kept
H.MAX_BLEND_BYTES = 1024 * 1024
plain = b"BLENDER-v405" + os.urandom(3000)
r = upload("longform/jobs/ok1/scene.blend", gzip.compress(plain))
target = root / "longform" / "jobs" / "ok1" / "scene.blend"
check("assemble of a gzip stores the plain .blend", r.get("ok") is True and target.read_bytes() == plain, r)
bomb = gzip.compress(b"\0" * (H.MAX_BLEND_BYTES * 3))
r = upload("longform/jobs/bomb/scene.blend", bomb, size=4000)
left = sorted(p.name for p in (root / "longform" / "jobs" / "bomb").iterdir()) if (root / "longform" / "jobs" / "bomb").exists() else []
check("assemble of a gzip bomb refused", "error" in r, r)
check("assemble of a gzip bomb leaves nothing behind", left == [], left)
good = gzip.compress(os.urandom(5000))
corrupt = good[:10] + bytes(b ^ 0x5A for b in good[10:-8]) + good[-8:]   # gzip header kept, deflate body broken
r = upload("longform/jobs/corrupt/scene.blend", corrupt)
d = root / "longform" / "jobs" / "corrupt"
left = sorted(p.name for p in d.iterdir()) if d.exists() else []
check("assemble of a corrupt gzip refused", "error" in r, r)
check("assemble of a corrupt gzip leaves nothing behind", left == [], left)

# blend_b64: gzip unpacked with a cap (no render reached: run_blender must not be called)
calls = []
H.run_blender = lambda *a, **k: calls.append(a) or (1, "not run in the test", 0.0)
calls.clear()
r = run({"blend_b64": base64.b64encode(bomb).decode(), "start": 1, "end": 1})
check("blend_b64 gzip bomb refused before Blender", "error" in r and "over" in r["error"] and not calls, r)
calls.clear()
r = run({"blend_b64": base64.b64encode(gzip.compress(plain)).decode(), "start": 1, "end": 1})
check("blend_b64 small gzip reaches Blender", len(calls) == 1, r)
calls.clear()

# volume_path and out_dir, checked before Blender runs
root = fresh_volume()
for bad in ("/etc/passwd", "longform/../outside.txt", "outside.txt", "longform"):
    r = run({"volume_path": bad, "start": 1, "end": 1})
    check(f"volume_path {bad!r} refused", "error" in r and not calls, r)
for bad in ("/tmp/x", "../x", "longform", "longform/../x", "", None):
    r = run({"volume_path": "longform/jobs/abc/scene.blend", "start": 1, "end": 1, "return": "volume",
             "out_dir": bad})
    check(f"out_dir {bad!r} refused before Blender", "error" in r and not calls, r)
calls.clear()
r = run({"volume_path": "longform/jobs/abc/scene.blend", "start": 1, "end": 1, "return": "volume",
         "out_dir": "longform/renders/EP01/SC02"})
check("a good out_dir reaches Blender", len(calls) == 1, r)

# blend_url: https to a public address only, refused before any connection is opened
import socket  # noqa: E402

dials = []


def no_dial(*a, **k):
    dials.append(a)
    raise OSError("the test opens no connections")


socket.create_connection = no_dial
for bad in ("http://example.com/x.blend", "https://169.254.169.254/metadata", "https://127.0.0.1/x.blend",
            "https://10.0.0.5/x.blend", "file:///etc/passwd"):
    calls.clear()
    dials.clear()
    r = run({"blend_url": bad, "start": 1, "end": 1})
    check(f"blend_url {bad} refused without connecting", "error" in r and not dials and not calls, (r, dials))

shutil.rmtree(root, ignore_errors=True)
print(f"{len(FAILS)} failed" if FAILS else "all volume and input checks passed")
sys.exit(1 if FAILS else 0)
