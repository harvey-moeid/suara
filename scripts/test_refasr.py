"""Uji tahap refasr tanpa model: python scripts/test_refasr.py

Whisper diganti stub. Butuh ffmpeg/ffprobe untuk prep_stt; bila tidak ada, uji dilewati.
"""
import math
import os
import shutil
import struct
import sys
import tempfile
import wave
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import refasr  # noqa: E402
import render  # noqa: E402

if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
    print("ffmpeg tidak ada: uji refasr dilewati")
    sys.exit(0)

out = tempfile.mkdtemp()
os.environ["GITHUB_OUTPUT"] = os.path.join(out, "gh_output")


def sine(path, sec, sr=24000, hz=440):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * hz * i / sr)))
                               for i in range(int(sr * sec))))


ref = Path(out) / "ref.wav"
sine(ref, 3.0)


class FakeApi:
    def __init__(self, inp):
        self.inp = inp
        self.posts = []

    def json(self, method, path, obj=None):
        if method == "GET" and path.endswith("/input"):
            return self.inp
        if method == "POST" and path.endswith("/ref-text"):
            self.posts.append(obj)
            return {"ok": True}
        raise AssertionError((method, path))

    def download(self, path, dest):
        shutil.copy(ref, dest)


def gh():
    p = Path(os.environ["GITHUB_OUTPUT"])
    return p.read_text() if p.exists() else ""


def reset():
    Path(os.environ["GITHUB_OUTPUT"]).write_text("")


INP = {"text": "Halo dunia.", "mode": "clone", "language": "id", "ref_text": "", "ref_key": "refs/x/ref.wav"}
calls = []


def fake_whisper(wav, lang):
    calls.append(lang)
    return {"text": "  halo   ini  referensi ", "chunks": []}


render.run_whisper = fake_whisper

# clone tanpa ref_text -> Whisper sekali, transkrip dirapikan lalu dikirim
reset()
api = FakeApi(INP)
assert refasr.stage_refasr(api, "x") == 0
assert calls == ["id"], calls
assert api.posts == [{"ref_text": "halo ini referensi"}], api.posts
assert "ok=true" in gh()

# ref_text sudah ada -> Whisper tidak dijalankan, tidak ada POST
calls.clear()
reset()
api = FakeApi({**INP, "ref_text": "sudah ada"})
assert refasr.stage_refasr(api, "x") == 0
assert calls == [] and api.posts == [] and "ok=true" in gh()

# bukan clone -> tidak melakukan apa pun, tanpa ok
reset()
api = FakeApi({**INP, "mode": "auto"})
assert refasr.stage_refasr(api, "x") == 0 and calls == [] and api.posts == [] and "ok=true" not in gh()

# bahasa di luar daftar ASR -> auto
reset()
api = FakeApi({**INP, "language": "fr"})
assert refasr.stage_refasr(api, "x") == 0 and calls == ["auto"], calls

# transkrip kosong -> tanpa ok, shard memakai jalur lama
calls.clear()
reset()
render.run_whisper = lambda wav, lang: {"text": "   ", "chunks": []}
api = FakeApi(INP)
assert refasr.stage_refasr(api, "x") == 0 and api.posts == [] and "ok=true" not in gh()

# Whisper meledak -> kode keluar 1 (langkah workflow continue-on-error), tanpa ok
reset()


def boom(wav, lang):
    raise RuntimeError("gagal unduh model")


render.run_whisper = boom
api = FakeApi(INP)
assert refasr.stage_refasr(api, "x") == 1 and api.posts == [] and "ok=true" not in gh()

# transkrip dipotong ke batas Worker
reset()
render.run_whisper = lambda wav, lang: {"text": "a " * 2000, "chunks": []}
api = FakeApi(INP)
assert refasr.stage_refasr(api, "x") == 0
assert len(api.posts[0]["ref_text"]) <= refasr.MAX_AUTO_REF_TEXT

shutil.rmtree(out, ignore_errors=True)
print("OK: uji refasr lulus")
