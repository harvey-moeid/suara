"""Uji render paralel tanpa model: python scripts/test_shard.py

Memeriksa pembagian potongan, kontrak antar-tahap (plan -> shard -> finalize) dan penggabungan audio.
Butuh ffmpeg/ffprobe; bila tidak ada, bagian penggabungan dilewati.
"""
import json
import math
import os
import shutil
import struct
import sys
import tempfile
import wave
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import render  # noqa: E402

# ---- pembagian potongan: setiap potongan tepat satu runner, tanpa celah
for total in range(0, 40):
    for n in range(1, 9):
        got = sorted(i for idx in range(n) for i in render.shard_indices(total, idx, n))
        assert got == list(range(total)), (total, n, got)
assert render.shard_indices(10, 1, 4) == [1, 5, 9]

# ---- jumlah runner: hanya clone yang dibagi, satu potongan per runner sampai batas MAX_SHARDS
assert render.MIN_CHUNKS_PER_SHARD == 1
assert render.choose_shards("auto", 40) == 1
assert render.choose_shards("design", 40) == 1
assert render.choose_shards("clone", 1) == 1
assert render.choose_shards("clone", 3) == 3
assert render.choose_shards("clone", 4) == 4
assert render.choose_shards("clone", 8) == render.MAX_SHARDS
assert render.choose_shards("clone", 100) == render.MAX_SHARDS
assert render.choose_shards("clone", 100, 2) == 2
assert render.choose_shards("clone", 100, 1) == 1


class FakeApi:
    """Pengganti Worker: mencatat panggilan dan menyimpan unggahan."""

    def __init__(self, inp):
        self.inp = inp
        self.calls = []
        self.uploads = {}
        self.status = None
        self.progress = []

    def json(self, method, path, obj=None):
        self.calls.append((method, path))
        if path == "/api/internal/claim":
            return {"job_id": "x", "input": self.inp}
        if path.endswith("/input"):
            return self.inp
        if path.endswith("/progress"):
            self.progress.append((obj["done"], obj["total"]))
            return {"ok": True}
        if path.endswith("/status"):
            self.status = obj
            return {"ok": True}
        raise AssertionError(path)

    def download(self, path, dest):
        shutil.copy(self.ref, dest)

    def upload(self, path, file):
        self.uploads[path.split("fmt=")[1]] = Path(file).read_bytes()


def sine(path, sec, sr=24000, hz=440):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * hz * i / sr)))
                               for i in range(int(sr * sec))))


SENT = "Ini kalimat uji untuk memastikan pemecahan potongan berjalan dengan baik dan stabil di setiap runner paralel. "
TEXT = (SENT * 2).strip() + " " + " ".join(f"Kalimat nomor {i} dalam naskah panjang ini. " + SENT * 2 for i in range(9))
INP = {"text": TEXT, "mode": "clone", "language": "id", "num_step": 8, "ref_text": "halo", "speed": 1.0}
total = len(render.make_chunks(INP))
assert total >= 8, total

# ---- tahap plan
out = tempfile.mkdtemp()
os.environ["GITHUB_OUTPUT"] = os.path.join(out, "gh_output")
api = FakeApi(INP)
assert render.stage_plan(api, "x") == 0
o = dict(line.split("=", 1) for line in Path(os.environ["GITHUB_OUTPUT"]).read_text().splitlines())
n = int(o["nshards"])
assert n == render.choose_shards("clone", total) and json.loads(o["shards"]) == list(range(n)), o
assert o["whisper"] == "false" and int(o["chunks"]) == total, o

# clone tanpa transkrip -> Whisper dibutuhkan; mode auto -> satu runner
Path(os.environ["GITHUB_OUTPUT"]).write_text("")
render.stage_plan(FakeApi({**INP, "ref_text": ""}), "x")
assert "whisper=true" in Path(os.environ["GITHUB_OUTPUT"]).read_text()
Path(os.environ["GITHUB_OUTPUT"]).write_text("")
render.stage_plan(FakeApi({**INP, "mode": "auto"}), "x")
assert "nshards=1" in Path(os.environ["GITHUB_OUTPUT"]).read_text()

# teks kosong -> job dilaporkan gagal, tidak ada runner
Path(os.environ["GITHUB_OUTPUT"]).write_text("")
bad = FakeApi({**INP, "text": "   "})
render.stage_plan(bad, "x")
assert bad.status and bad.status["status"] == "failed" and "nshards=0" in Path(os.environ["GITHUB_OUTPUT"]).read_text()

# ---- shard -> finalize (generate_parts diganti nada sinus; durasi tiap potongan berbeda dan unik)
dur = {i: 0.4 + 0.1 * i for i in range(total)}


def fake_generate(inp, work, ref_wav, progress, shard=None):
    idx, nn = shard
    sel = render.shard_indices(total, idx, nn)
    progress(0, len(sel), total)
    parts = []
    for k, gi in enumerate(sel):
        p = Path(work) / f"c{gi:04d}.wav"
        sine(p, dur[gi])
        parts.append((gi, p))
        progress(k + 1, len(sel), total)
    return {"parts": parts, "sr": 24000, "gen_sec": 1.0 + idx, "load_sec": 0.5, "total": total}


render.generate_parts = fake_generate
ref = Path(out) / "ref.wav"
sine(ref, 3.0)
api = FakeApi(INP)
api.ref = ref
parts = Path(out) / "parts"
for i in range(n):
    assert render.stage_shard(api, "x", i, n, parts) == 0
assert all((parts / f"shard-{i}.json").exists() for i in range(n))
assert api.progress and all(0 <= d <= t == total for d, t in api.progress), api.progress

if shutil.which("ffmpeg") and shutil.which("ffprobe"):
    assert render.stage_finalize(api, "x", n, parts) == 0
    assert api.status["status"] == "done", api.status
    assert api.uploads["wav"][:4] == b"RIFF" and api.uploads["mp3"][:3] in (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    want = sum(dur.values()) + (total - 1) * render.PAUSE_SEC
    assert abs(api.status["audio_sec"] - want) < 0.6, (api.status["audio_sec"], want)
    assert api.status["elapsed_sec"] == float(n), api.status  # runner paling lambat = gen_sec 1.0 + (n-1)

    # satu bagian hilang -> gagal jelas, bukan audio terpotong
    (parts / f"c{total - 1:04d}.wav").unlink()
    broken = FakeApi(INP)
    assert render.stage_finalize(broken, "x", n, parts) == 1
    assert broken.status["status"] == "failed" and "tidak lengkap" in broken.status["error"], broken.status
    (parts / "shard-0.json").unlink()
    broken = FakeApi(INP)
    assert render.stage_finalize(broken, "x", n, parts) == 1 and "tidak lengkap" in broken.status["error"]
else:
    print("ffmpeg tidak ada: uji penggabungan dilewati")

shutil.rmtree(out, ignore_errors=True)
print(f"OK: {total} potongan, {n} runner, uji render paralel lulus")
