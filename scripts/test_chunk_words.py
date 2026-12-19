"""Uji timestamp kata per potongan tanpa model: python scripts/test_chunk_words.py

Whisper diganti pengganti palsu. Memeriksa bahwa tiap shard menulis timestamp kata untuk potongannya sendiri
dan finalize hanya menggabungkannya dengan offset yang benar (durasi potongan sebelumnya + jeda PAUSE_SEC).
Butuh ffmpeg/ffprobe; bila tidak ada, uji dilewati.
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

# ---- chunk_words: isi waktu yang kosong, buang kata kosong, batasi ke durasi potongan
cw = render.chunk_words([
    {"text": "halo", "timestamp": (None, 0.3)},
    {"text": "  ", "timestamp": (0.3, 0.4)},
    {"text": "dunia", "timestamp": (0.3, None)},
    {"text": "ini", "timestamp": (0.9, 5.0)},
], 1.0)
assert cw == [[0.0, 0.3, "halo"], [0.3, 0.9, "dunia"], [0.9, 1.0, "ini"]], cw
assert render.chunk_words([], 1.0) == []

if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
    print("ffmpeg tidak ada: uji timestamp kata per shard dilewati")
    sys.exit(0)


class FakeApi:
    """Pengganti Worker: mencatat unggahan dan status akhir."""

    def __init__(self, inp):
        self.inp = inp
        self.uploads = {}
        self.status = None

    def json(self, method, path, obj=None):
        if path.endswith("/input"):
            return self.inp
        if path.endswith("/progress"):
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
TEXT = (SENT * 2).strip() + " " + " ".join(f"Kalimat nomor {i} dalam naskah panjang ini. " + SENT * 2 for i in range(3))
INP = {"text": TEXT, "mode": "clone", "language": "id", "num_step": 8, "ref_text": "halo", "speed": 1.0,
       "word_timestamps": True}
total = len(render.make_chunks(INP))
assert total >= 4, total
n = render.choose_shards("clone", total)
assert n >= 2, n
dur = {i: 0.6 + 0.1 * i for i in range(total)}


def fake_generate(inp, work, ref_wav, progress, shard=None):
    idx, nn = shard
    sel = render.shard_indices(total, idx, nn)
    parts = []
    for gi in sel:
        p = Path(work) / f"c{gi:04d}.wav"
        sine(p, dur[gi])
        parts.append((gi, p))
    return {"parts": parts, "sr": 24000, "gen_sec": 1.0, "load_sec": 0.5, "total": total}


loads = {"n": 0}


def fake_load():
    loads["n"] += 1
    return object()


def fake_words(wav, lang, asr=None):
    assert asr is not None, "pipeline harus dipakai ulang, bukan dimuat per potongan"
    return [{"text": "halo", "timestamp": (0.0, 0.2)}, {"text": "dunia.", "timestamp": (0.2, None)}]


render.generate_parts = fake_generate
render.load_asr_words = fake_load
render.run_whisper_words = fake_words

out = tempfile.mkdtemp()
ref = Path(out) / "ref.wav"
sine(ref, 3.0)
api = FakeApi(INP)
api.ref = ref
parts = Path(out) / "parts"
for i in range(n):
    assert render.stage_shard(api, "x", i, n, parts) == 0
assert loads["n"] == n, loads  # Whisper dimuat sekali per shard
for i in range(total):
    assert (parts / f"w{i:04d}.json").exists(), i
for i in range(n):
    meta = json.loads((parts / f"shard-{i}.json").read_text())
    assert meta["words"] == meta["chunks"], meta

# ---- finalize: hanya menggabungkan, offset = durasi potongan sebelumnya + jeda
assert render.stage_finalize(api, "x", n, parts) == 0
assert api.status["status"] == "done", api.status
j = json.loads(api.uploads["json"].decode("utf-8"))
assert j["language"] == "indonesian", j["language"]
words = j["words"]
assert len(words) == 2 * total, len(words)
off = 0.0
for i in range(total):
    first, last = words[2 * i], words[2 * i + 1]
    assert first["word"] == "halo" and abs(first["start"] - off) < 0.1, (i, first, off)
    assert abs(last["end"] - (off + dur[i])) < 0.1, (i, last, off + dur[i])
    off += dur[i] + render.PAUSE_SEC
assert words[-1]["end"] <= j["duration"] + 1e-6

# ---- satu potongan tanpa timestamp kata -> JSON dilewati, audio tetap selesai
(parts / "w0001.json").unlink()
meta0 = json.loads((parts / "shard-1.json").read_text())
meta0["words"] = [c for c in meta0["words"] if c != 1]
(parts / "shard-1.json").write_text(json.dumps(meta0))
partial = FakeApi(INP)
assert render.stage_finalize(partial, "x", n, parts) == 0
assert partial.status["status"] == "done" and "json" not in partial.uploads and "wav" in partial.uploads

# ---- job tanpa word_timestamps: Whisper tidak disentuh sama sekali
loads["n"] = 0
plain = FakeApi({**INP, "word_timestamps": False})
plain.ref = ref
parts2 = Path(out) / "parts2"
for i in range(n):
    assert render.stage_shard(plain, "x", i, n, parts2) == 0
assert loads["n"] == 0 and not list(parts2.glob("w*.json"))
assert render.stage_finalize(plain, "x", n, parts2) == 0 and "json" not in plain.uploads

shutil.rmtree(out, ignore_errors=True)
print(f"OK: {total} potongan, {n} runner, uji timestamp kata per shard lulus")
