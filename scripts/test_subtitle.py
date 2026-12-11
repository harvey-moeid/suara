"""Uji subtitle dan alur suara ke teks tanpa model: python scripts/test_subtitle.py"""
import os
import shutil
import sys
import tempfile
import wave
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import render  # noqa: E402
import subtitle  # noqa: E402

assert subtitle.timestamp(0) == "00:00:00,000"
assert subtitle.timestamp(3661.5) == "01:01:01,500"

# baris pendek, tanpa kata hilang
long = "Ini kalimat yang cukup panjang untuk dipecah menjadi beberapa baris subtitle yang nyaman dibaca."
lines = subtitle.wrap(long)
assert len(lines) > 1 and all(len(x) <= subtitle.MAX_CUE_CHARS for x in lines), lines
assert " ".join(lines) == long

# tag non-verbal disembunyikan
assert subtitle.strip_tags("Halo [laughter] semua.") == "Halo semua."

# teks asli dipakai bila bisa dipetakan: angka tampil seperti diketik
src = "Harganya Rp5.000 saja. Stok tinggal 3 buah."
chunks = render.make_chunks({"text": src, "mode": "auto", "language": "id"})
assert " ".join(subtitle.display_texts(src, chunks, "id")) == src, (chunks, subtitle.display_texts(src, chunks, "id"))
# pemetaan tidak pasti -> teks yang diucapkan
assert subtitle.display_texts("lain sama sekali", chunks, "id") == chunks

# waktu antarpotongan mengikuti durasi + jeda
srt = subtitle.tts_srt("Satu. Dua.", ["Satu.", "Dua."], [1.0, 2.0], 0.25, "en")
assert "00:00:00,000 --> 00:00:01,000\nSatu." in srt, srt
assert "00:00:01,250 --> 00:00:03,250\nDua." in srt, srt

# segmen Whisper: akhir kosong diisi durasi, waktu tidak melewati durasi
srt = subtitle.asr_srt([{"timestamp": (0.0, 2.0), "text": " Halo."}, {"timestamp": (2.0, None), "text": " Apa kabar."},
                        {"timestamp": (9.0, 12.0), "text": " "}], 4.0)
assert "00:00:02,000 --> 00:00:04,000\nApa kabar." in srt and srt.count("-->") == 2, srt


# alur stt lengkap dengan Whisper tiruan
class FakeApi:
    def __init__(self, src_audio):
        self.src, self.uploads, self.status = src_audio, {}, None

    def json(self, method, path, obj=None):
        if path.endswith("/input"):
            return {"mode": "stt", "language": "id", "filename": "a.wav", "ref_key": "refs/x/audio.wav"}
        if path.endswith("/status"):
            self.status = obj
        return {"ok": True}

    def download(self, path, dest):
        shutil.copy(self.src, dest)

    def upload(self, path, file):
        self.uploads[path.split("fmt=")[1]] = Path(file).read_text(encoding="utf-8")


if shutil.which("ffmpeg") and shutil.which("ffprobe"):
    tmp = Path(tempfile.mkdtemp())
    src_wav = tmp / "a.wav"
    render.write_silence(src_wav, 24000, 3.0)
    render.run_whisper = lambda wav, lang: {"text": " Halo dunia.", "chunks": [{"timestamp": (0.0, 1.5), "text": " Halo dunia."}]}
    api = FakeApi(src_wav)
    assert render.stage_stt(api, "x") == 0
    assert list(api.uploads) == ["srt", "txt"] and api.uploads["txt"] == "Halo dunia.\n", api.uploads
    assert "Halo dunia." in api.uploads["srt"] and api.status["status"] == "done"

    render.run_whisper = lambda wav, lang: {"text": "  ", "chunks": []}
    api = FakeApi(src_wav)
    assert render.stage_stt(api, "x") == 1 and api.status["status"] == "failed" and not api.uploads

    # SRT hasil TTS dari WAV potongan
    p = tmp / "c0000.wav"
    render.write_silence(p, 24000, 2.0)
    out = render.write_srt({"text": "Halo.", "mode": "auto", "language": "id"}, [p], tmp)
    assert out and "00:00:00,000 --> 00:00:02,000" in out.read_text()
    shutil.rmtree(tmp)
else:
    print("ffmpeg tidak ada: uji alur stt dilewati")

print("OK: uji subtitle lulus")
