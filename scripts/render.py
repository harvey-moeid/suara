#!/usr/bin/env python3
"""OmniVoice Studio - render TTS di CPU runner GitHub Actions.

Mode Worker (default): klaim job dari Worker, render, unggah hasil.
   env: WORKER_URL, JOB_TOKEN, JOB_ID (opsional), HF_REV (opsional)
Mode lokal (uji/benchmark tanpa Worker):
   python scripts/render.py --local input.json --out out/
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
import traceback
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from idnorm import split_chunks  # noqa: E402
# normalize_expressive = normalize_text + tag non-verbal OmniVoice ([laughter], dll) dan elipsis tetap utuh.
from expressive import normalize_expressive  # noqa: E402
from subtitle import asr_srt, tts_srt, whisper_json  # noqa: E402

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MODEL_ID = "k2-fsa/OmniVoice"
PAUSE_SEC = 0.25
MAX_REF_SEC = 30.0
ASR_MODEL_ID = "openai/whisper-large-v3-turbo"
ASR_SR = 16000
MAX_STT_SEC = 600.0  # batas audio untuk menu suara ke teks
# Kode bahasa form -> bahasa Whisper. "auto" = Whisper menebak sendiri.
ASR_LANGS = {"id": "indonesian", "jv": "javanese", "ms": "malay", "en": "english", "auto": None}
UA = "omnivoice-studio-runner/1.0"
# Langkah difusi bawaan bila job tidak menyebutkannya. Harus sama dengan bawaan di worker/src/index.ts dan web/src/Studio.tsx.
DEFAULT_NUM_STEP = 12
# Render paralel (hanya mode clone): satu job dibagi ke beberapa runner, tiap runner memegang potongan selang-seling.
# Runner berjalan bersamaan, jadi waktu dinding = penyalaan + potongan terlama; membagi sampai satu potongan per runner
# tidak memperlambat. Batas atas bisa diubah lewat variabel repo RENDER_SHARDS (maks 8, lihat stage_plan).
MAX_SHARDS = 6
MIN_CHUNKS_PER_SHARD = 1


class JobError(Exception):
    """Kesalahan yang pesannya aman ditampilkan ke pengguna."""


def log(msg: str) -> None:
    print(msg, flush=True)


def mask(value: object) -> None:
    """Daftarkan nilai sensitif ke ::add-mask:: (per baris) agar tak muncul di log."""
    if not value:
        return
    for line in str(value).splitlines():
        line = line.strip()
        if len(line) >= 4:
            print(f"::add-mask::{line}", flush=True)


# ------------------------------------------------------------------ Worker API
class Api:
    def __init__(self, base: str, token: str):
        self.base = base.rstrip("/")
        self.token = token

    def _headers(self, extra: dict | None = None) -> dict:
        h = {"Authorization": f"Bearer {self.token}", "User-Agent": UA}
        if extra:
            h.update(extra)
        return h

    def _retry(self, fn, tries: int = 4):
        for attempt in range(tries):
            try:
                return fn()
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == tries - 1:
                    raise
            except urllib.error.URLError:
                if attempt == tries - 1:
                    raise
            time.sleep(2 * (attempt + 1))

    def json(self, method: str, path: str, obj: dict | None = None) -> dict:
        data = json.dumps(obj).encode() if obj is not None else None

        def go():
            req = urllib.request.Request(
                self.base + path, data=data, method=method,
                headers=self._headers({"Content-Type": "application/json"}),
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")

        return self._retry(go)

    def download(self, path: str, dest: Path) -> None:
        def go():
            req = urllib.request.Request(self.base + path, headers=self._headers())
            with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)

        self._retry(go)

    def upload(self, path: str, file: Path) -> None:
        size = file.stat().st_size

        def go():
            with open(file, "rb") as f:
                req = urllib.request.Request(
                    self.base + path, data=f, method="PUT",
                    headers=self._headers({"Content-Type": "application/octet-stream", "Content-Length": str(size)}),
                )
                with urllib.request.urlopen(req, timeout=300) as r:
                    r.read()

        self._retry(go)


# ------------------------------------------------------------------ audio util
def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def probe_duration(path: Path) -> float:
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)])
    try:
        return float(r.stdout.strip())
    except ValueError:
        raise JobError("File audio tidak bisa dibaca")


def prep_ref(raw: Path, wav: Path) -> Path:
    """Ubah referensi ke WAV mono 24 kHz. Dekode dulu agar durasi akurat (webm rekaman tanpa header durasi)."""
    r = run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-t", "60", "-i", str(raw), "-vn",
             "-ac", "1", "-ar", "24000", "-sample_fmt", "s16", str(wav)])
    if r.returncode != 0 or not wav.exists():
        raise JobError("Audio referensi tidak bisa dibaca (format tidak didukung?)")
    dur = probe_duration(wav)
    if dur > MAX_REF_SEC + 0.5:
        raise JobError(f"Audio referensi lebih dari {int(MAX_REF_SEC)} detik")
    if dur < 1.0:
        raise JobError("Audio referensi terlalu pendek (minimal 1 detik, ideal 3-10 detik)")
    return wav


# ------------------------------------------------------------------ model
_MODEL = None
_LOAD_SEC = 0.0


def get_model():
    global _MODEL, _LOAD_SEC
    if _MODEL is None:
        import torch
        from omnivoice import OmniVoice

        torch.set_num_threads(os.cpu_count() or 4)
        t0 = time.time()
        path = MODEL_ID
        try:
            from huggingface_hub import snapshot_download

            path = snapshot_download(MODEL_ID, revision=os.environ.get("HF_REV") or None)
        except Exception as e:  # noqa: BLE001
            log(f"snapshot_download gagal ({type(e).__name__}); pakai from_pretrained langsung")
        _MODEL = OmniVoice.from_pretrained(path, device_map="cpu", dtype=torch.float32)
        _LOAD_SEC = time.time() - t0
        log(f"Model dimuat dalam {_LOAD_SEC:.1f} dtk (threads={torch.get_num_threads()})")
    return _MODEL


def release_model() -> None:
    """Lepas model OmniVoice dari memori. Dipanggil sebelum Whisper per potongan di shard,
    karena potongan audio sudah jadi dan model TTS tidak dibutuhkan lagi (hemat RAM runner)."""
    global _MODEL
    _MODEL = None
    gc.collect()


# ------------------------------------------------------------------ render
def make_chunks(inp: dict) -> list[str]:
    """Validasi teks/mode lalu pecah jadi potongan. Murni Python (tanpa model) agar tahap plan ringan."""
    text = str(inp.get("text") or "")
    mode = str(inp.get("mode") or "auto")
    lang = str(inp.get("language") or "id")
    if not text.strip():
        raise JobError("Teks kosong")
    if mode not in ("auto", "clone", "design"):
        raise JobError("Mode tidak dikenal")
    chunks = split_chunks(normalize_expressive(text, indonesian=(lang == "id")))
    if not chunks:
        raise JobError("Teks kosong setelah dibersihkan")
    return chunks


def choose_shards(mode: str, total: int, max_shards: int = MAX_SHARDS) -> int:
    """Jumlah runner paralel. Hanya clone: potongannya berdiri sendiri (prompt referensi dipakai bersama).
    Auto bergantung pada potongan pertama dan design menjaga instruct berurutan, jadi tetap satu runner."""
    if mode != "clone":
        return 1
    return max(1, min(max_shards, total // MIN_CHUNKS_PER_SHARD))


def shard_indices(total: int, idx: int, n: int) -> list[int]:
    """Potongan selang-seling (idx, idx+n, ...) agar beban antar-runner seimbang walau panjang potongan beda."""
    return list(range(idx, total, n))


def write_silence(path: Path, sr: int, sec: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"\x00\x00" * int(sr * sec))


def generate_parts(inp: dict, work: Path, ref_wav: Path | None, progress, shard: tuple[int, int] | None = None) -> dict:
    """Hasilkan WAV per potongan ke `work` (c0000.wav, ...). shard=(idx, n) memproses potongan idx, idx+n, ...
    progress(done_di_shard, jumlah_potongan_shard, total_semua_potongan)."""
    mode = str(inp.get("mode") or "auto")
    lang = str(inp.get("language") or "id")
    num_step = int(inp.get("num_step") or DEFAULT_NUM_STEP)
    speed = float(inp.get("speed") or 1.0)
    instruct = str(inp.get("instruct") or "").strip()
    ref_text = str(inp.get("ref_text") or "").strip()

    chunks = make_chunks(inp)
    if mode == "clone" and ref_wav is None:
        raise JobError("Audio referensi tidak tersedia")
    if mode == "design" and not instruct:
        raise JobError("Atribut desain suara kosong")
    idx, n = shard if shard else (0, 1)
    if n > 1 and mode != "clone":
        raise JobError("Render paralel hanya untuk mode clone")
    total = len(chunks)
    sel = shard_indices(total, idx, n)
    progress(0, len(sel), total)
    if not sel:
        return {"parts": [], "sr": 0, "gen_sec": 0.0, "load_sec": 0.0, "total": total}

    model = get_model()
    import numpy as np
    import soundfile as sf

    ids = model.supported_language_ids()
    if lang not in ids:
        raise JobError(f"Bahasa tidak didukung: {lang}")
    sr = int(model.sampling_rate)

    kwargs: dict = {"num_step": num_step}
    if abs(speed - 1.0) > 1e-6:
        kwargs["speed"] = speed

    prompt = None
    if mode == "clone":
        t0 = time.time()
        if not ref_text:
            log("ref_text kosong -> Whisper ASR (large-v3-turbo) memuat dan menstranskripsi referensi")
        prompt = model.create_voice_clone_prompt(ref_audio=str(ref_wav), ref_text=ref_text or None)
        log(f"Prompt kloning siap dalam {time.time() - t0:.1f} dtk")

    parts: list[tuple[int, Path]] = []
    t_gen = time.time()
    for k, gi in enumerate(sel):
        t0 = time.time()
        chunk = chunks[gi]
        gk = dict(kwargs)
        if mode == "design":
            # Atribut desain (gender/usia/pitch/whisper) harus berlaku di SETIAP potongan.
            # Sengaja TIDAK beralih ke voice_clone_prompt seperti mode auto: cloning dari
            # audio sintetis hasil TTS sendiri (bukan rekaman manusia asli) memperkuat
            # artefak dan membuat karakter suara luntur pada potongan ke-2 dan seterusnya,
            # sehingga hasil render terdengar makin tidak jelas untuk teks yang panjang.
            gk["instruct"] = instruct
        elif prompt is not None:
            gk["voice_clone_prompt"] = prompt
        wav = np.ascontiguousarray(model.generate(text=chunk, language=lang, **gk)[0], dtype=np.float32)
        # Auto: pakai potongan pertama sebagai referensi suara agar konsisten antarpotongan.
        # (Tidak berlaku untuk design/clone - lihat komentar di atas.)
        if mode == "auto" and prompt is None and total > 1 and k == 0:
            try:
                prompt = model.create_voice_clone_prompt(ref_audio=(wav, sr), ref_text=chunk)
            except Exception as e:  # noqa: BLE001
                log(f"Gagal membuat prompt konsistensi ({type(e).__name__}); suara bisa bervariasi antarpotongan")
        p = work / f"c{gi:04d}.wav"
        sf.write(str(p), wav, sr, subtype="PCM_16")
        parts.append((gi, p))
        log(f"potongan {gi + 1}/{total}: {time.time() - t0:.1f} dtk -> audio {len(wav) / sr:.1f} dtk")
        progress(k + 1, len(sel), total)
    return {"parts": parts, "sr": sr, "gen_sec": time.time() - t_gen, "load_sec": _LOAD_SEC, "total": total}


def assemble(parts: list[Path], sr: int, work: Path) -> dict:
    """Gabungkan WAV berurutan (jeda PAUSE_SEC), loudnorm, lalu MP3. Hanya butuh ffmpeg, tanpa numpy/torch."""
    silence = work / "silence.wav"
    write_silence(silence, sr, PAUSE_SEC)
    lst = work / "list.txt"
    with open(lst, "w") as f:
        for i, p in enumerate(parts):
            if i:
                f.write(f"file '{silence}'\n")
            f.write(f"file '{p}'\n")
    out_wav, out_mp3 = work / "output.wav", work / "output.mp3"
    r = run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
             "-af", "loudnorm=I=-18:TP=-1.5:LRA=11", "-ar", str(sr), "-ac", "1", "-c:a", "pcm_s16le", str(out_wav)])
    if r.returncode != 0:
        raise JobError("Gagal menggabungkan audio (ffmpeg)")
    r = run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(out_wav), "-c:a", "libmp3lame", "-b:a", "128k", str(out_mp3)])
    if r.returncode != 0:
        raise JobError("Gagal membuat MP3 (ffmpeg)")
    return {"wav": out_wav, "mp3": out_mp3, "audio_sec": probe_duration(out_wav)}


def render_job(inp: dict, work: Path, ref_wav: Path | None, progress) -> dict:
    """Satu proses, semua potongan (mode lokal/benchmark dan job satu-runner)."""
    g = generate_parts(inp, work, ref_wav, lambda d, s, t: progress(d, t))
    files = [p for _, p in g["parts"]]
    a = assemble(files, g["sr"], work)
    srt = write_srt(inp, files, work)
    words = write_word_json(inp, a["wav"], work) if inp.get("word_timestamps") else None
    audio_sec = a["audio_sec"]
    elapsed = g["gen_sec"]
    rtf = elapsed / audio_sec if audio_sec > 0 else 0.0
    return {"wav": a["wav"], "mp3": a["mp3"], "audio_sec": audio_sec, "elapsed_sec": elapsed, "rtf": rtf,
            "chunks": g["total"], "load_sec": g["load_sec"], "srt": srt, "json": words}


def write_srt(inp: dict, parts: list[Path], work: Path) -> Path | None:
    """SRT untuk hasil TTS. Gagal membuat subtitle tidak boleh menggagalkan audio."""
    try:
        durations = []
        for p in parts:
            with wave.open(str(p), "rb") as w:
                durations.append(w.getnframes() / w.getframerate())
        srt = work / "output.srt"
        srt.write_text(tts_srt(str(inp.get("text") or ""), make_chunks(inp), durations, PAUSE_SEC,
                               str(inp.get("language") or "id")), encoding="utf-8")
        return srt
    except Exception as e:  # noqa: BLE001
        log(f"Subtitle SRT gagal dibuat ({type(e).__name__}); audio tetap diunggah")
        return None


# ------------------------------------------------------------------ suara ke teks
def prep_stt(raw: Path, wav: Path) -> float:
    """Ubah audio/video unggahan ke WAV mono 16 kHz dan kembalikan durasinya."""
    r = run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-t", str(int(MAX_STT_SEC) + 5), "-i", str(raw), "-vn",
             "-ac", "1", "-ar", str(ASR_SR), "-c:a", "pcm_s16le", str(wav)])
    if r.returncode != 0 or not wav.exists():
        raise JobError("Audio tidak bisa dibaca (format tidak didukung?)")
    dur = probe_duration(wav)
    if dur > MAX_STT_SEC + 0.5:
        raise JobError(f"Audio lebih dari {int(MAX_STT_SEC // 60)} menit")
    if dur < 0.5:
        raise JobError("Audio terlalu pendek")
    return dur


def run_whisper(wav: Path, lang: str) -> dict:
    """Kembalikan {"text": str, "chunks": [{"timestamp": (a, b), "text": str}]}."""
    import numpy as np
    import torch
    from transformers import pipeline

    torch.set_num_threads(os.cpu_count() or 4)
    with wave.open(str(wav), "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    t0 = time.time()
    asr = pipeline("automatic-speech-recognition", model=ASR_MODEL_ID, device="cpu", dtype=torch.float32)
    log(f"Whisper dimuat dalam {time.time() - t0:.1f} dtk")
    gen = {"task": "transcribe"}
    if ASR_LANGS[lang]:
        gen["language"] = ASR_LANGS[lang]
    return asr({"raw": audio, "sampling_rate": ASR_SR}, return_timestamps=True, generate_kwargs=gen)


def load_asr_words():
    """Muat pipeline Whisper untuk timestamp per kata (sekali per proses, bisa dipakai berkali-kali).
    chunk_length_s=30: audio lebih panjang dari 30 detik diproses bertahap (dibutuhkan untuk timestamp kata)."""
    import torch
    from transformers import pipeline

    torch.set_num_threads(os.cpu_count() or 4)
    t0 = time.time()
    asr = pipeline("automatic-speech-recognition", model=ASR_MODEL_ID, device="cpu", dtype=torch.float32,
                   chunk_length_s=30)
    log(f"Whisper dimuat dalam {time.time() - t0:.1f} dtk")
    return asr


def run_whisper_words(wav: Path, lang: str, asr=None) -> list[dict]:
    """Whisper dengan timestamp per kata. Kembalikan [{"timestamp": (mulai, selesai|None), "text": str}].
    `asr` = pipeline dari load_asr_words(); bila kosong, dimuat di sini (mode lokal)."""
    import numpy as np

    with wave.open(str(wav), "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    if asr is None:
        asr = load_asr_words()
    gen = {"task": "transcribe"}
    if ASR_LANGS.get(lang):
        gen["language"] = ASR_LANGS[lang]
    out = asr({"raw": audio, "sampling_rate": ASR_SR}, return_timestamps="word", generate_kwargs=gen)
    return list(out.get("chunks") or [])


def write_word_json(inp: dict, wav: Path, work: Path) -> Path | None:
    """Whisper JSON (timestamp per kata) dari audio hasil akhir. Gagal tidak boleh menggagalkan audio.
    Dipakai mode lokal/satu proses; di render paralel timestamp dibuat per potongan di tiap shard
    (write_chunk_words) lalu digabung di finalize (merge_word_json).
    Isi transkrip sengaja tidak dicetak ke log (log Actions repo publik bisa dibaca siapa saja)."""
    try:
        wav16 = work / "words16.wav"
        dur = prep_stt(wav, wav16)
        lang = str(inp.get("language") or "id")
        t0 = time.time()
        words = run_whisper_words(wav16, lang)
        out = work / "output.json"
        out.write_text(json.dumps(whisper_json(words, dur, lang), ensure_ascii=False), encoding="utf-8")
        log(f"Whisper JSON: {len(words)} kata dalam {time.time() - t0:.1f} dtk")
        return out
    except Exception as e:  # noqa: BLE001
        log(f"Whisper JSON gagal dibuat ({type(e).__name__}); audio tetap diunggah")
        return None


# ------------------------------------------------------------------ timestamp kata per potongan (render paralel)
def chunk_words(words: list[dict], dur: float) -> list[list]:
    """Rapikan keluaran Whisper satu potongan jadi [[mulai, selesai, kata], ...] relatif ke awal potongan.
    Waktu yang kosong diisi (mulai = akhir kata sebelumnya, akhir = mulai kata berikutnya atau akhir potongan)
    dan semuanya dibatasi ke 0..dur."""
    out: list[list] = []
    for k, w in enumerate(words):
        text = str(w.get("text") or "").strip()
        if not text:
            continue
        start, end = w.get("timestamp") or (None, None)
        if start is None:
            start = out[-1][1] if out else 0.0
        if end is None:
            nxt = next((x["timestamp"][0] for x in words[k + 1:]
                        if x.get("timestamp") and x["timestamp"][0] is not None), None)
            end = nxt if nxt is not None else dur
        start = min(max(0.0, float(start)), dur)
        end = min(max(start, float(end)), dur)
        out.append([round(start, 3), round(end, 3), text])
    return out


def write_chunk_words(parts: list[tuple[int, Path]], lang: str, parts_dir: Path, work: Path) -> list[int]:
    """Dipanggil di tiap shard: Whisper per kata untuk potongan milik shard ini saja (paralel antar-runner).
    Hasil per potongan ditulis ke parts_dir/w{indeks}.json. Kembalikan indeks potongan yang berhasil.
    Gagal tidak boleh menggagalkan audio: finalize melewati JSON bila ada potongan yang kurang."""
    done: list[int] = []
    try:
        asr = load_asr_words()
    except Exception as e:  # noqa: BLE001
        log(f"Whisper gagal dimuat ({type(e).__name__}); timestamp kata dilewati, audio tetap diunggah")
        return done
    t0 = time.time()
    for gi, p in parts:
        wav16 = work / f"w{gi:04d}.wav"
        try:
            r = run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(p), "-vn", "-ac", "1",
                     "-ar", str(ASR_SR), "-c:a", "pcm_s16le", str(wav16)])
            if r.returncode != 0 or not wav16.exists():
                raise JobError("Potongan tidak bisa dikonversi untuk Whisper")
            dur = probe_duration(p)
            words = chunk_words(run_whisper_words(wav16, lang, asr), dur)
            (parts_dir / f"w{gi:04d}.json").write_text(
                json.dumps({"dur": round(dur, 3), "words": words}, ensure_ascii=False), encoding="utf-8")
            done.append(gi)
        except Exception as e:  # noqa: BLE001
            log(f"Timestamp kata potongan {gi + 1} gagal ({type(e).__name__}); audio tetap diunggah")
        finally:
            wav16.unlink(missing_ok=True)
    # Isi transkrip sengaja tidak dicetak: log Actions repo publik bisa dibaca siapa saja.
    log(f"Timestamp kata: {len(done)}/{len(parts)} potongan dalam {time.time() - t0:.1f} dtk")
    return done


def merge_word_json(lang: str, parts_dir: Path, metas: list[dict], order: list[int], files: list[Path],
                    audio_sec: float, work: Path) -> Path | None:
    """Gabungkan timestamp kata per potongan (dari semua shard) jadi satu Whisper JSON. Tanpa model:
    tiap kata digeser sebesar durasi potongan sebelumnya ditambah jeda PAUSE_SEC (sama dengan assemble).
    Bila ada potongan yang kata-katanya belum ada, JSON dilewati (audio tetap diunggah)."""
    try:
        have = {c for m in metas for c in m.get("words", [])}
        if any(i not in have for i in order):
            log("Whisper JSON dilewati: timestamp kata belum lengkap di semua potongan; audio tetap diunggah")
            return None
        words: list[dict] = []
        t = 0.0
        for i, f in zip(order, files):
            data = json.loads((parts_dir / f"w{i:04d}.json").read_text(encoding="utf-8"))
            for a, b, text in data["words"]:
                words.append({"timestamp": (t + a, t + b), "text": text})
            with wave.open(str(f), "rb") as w:
                t += w.getnframes() / w.getframerate() + PAUSE_SEC
        out = work / "output.json"
        out.write_text(json.dumps(whisper_json(words, audio_sec, lang), ensure_ascii=False), encoding="utf-8")
        log(f"Whisper JSON: {len(words)} kata digabung dari {len(order)} potongan")
        return out
    except Exception as e:  # noqa: BLE001
        log(f"Whisper JSON gagal digabung ({type(e).__name__}); audio tetap diunggah")
        return None


def transcribe_job(inp: dict, raw: Path, work: Path) -> dict:
    lang = str(inp.get("language") or "id")
    if lang not in ASR_LANGS:
        raise JobError(f"Bahasa tidak didukung: {lang}")
    wav = work / "stt.wav"
    dur = prep_stt(raw, wav)
    t0 = time.time()
    out = run_whisper(wav, lang)
    elapsed = time.time() - t0
    text = str(out.get("text") or "").strip()
    if not text:
        raise JobError("Tidak ada ucapan yang terdeteksi")
    txt, srt = work / "output.txt", work / "output.srt"
    txt.write_text(text + "\n", encoding="utf-8")
    srt.write_text(asr_srt(out.get("chunks") or [], dur), encoding="utf-8")
    return {"txt": txt, "srt": srt, "audio_sec": dur, "elapsed_sec": elapsed, "rtf": elapsed / dur}


def process_stt(api: Api, jid: str, inp: dict, work: Path) -> None:
    try:
        api.json("POST", f"/api/internal/jobs/{jid}/progress", {"done": 0, "total": 1})
    except Exception as e:  # noqa: BLE001
        log(f"progress gagal terkirim ({type(e).__name__})")
    raw = work / "audio.raw"
    api.download(f"/api/internal/jobs/{jid}/ref", raw)
    res = transcribe_job(inp, raw, work)
    # TXT terakhir: Worker menganggap job selesai hanya bila TXT sudah ada.
    api.upload(f"/api/internal/jobs/{jid}/result?fmt=srt", res["srt"])
    api.upload(f"/api/internal/jobs/{jid}/result?fmt=txt", res["txt"])
    api.json("POST", f"/api/internal/jobs/{jid}/status", {
        "status": "done", "audio_sec": round(res["audio_sec"], 3),
        "elapsed_sec": round(res["elapsed_sec"], 3), "rtf": round(res["rtf"], 4),
    })
    # Isi transkrip sengaja tidak dicetak: log Actions repo publik bisa dibaca siapa saja.
    log(f"Job {jid[:8]} selesai: audio {res['audio_sec']:.1f} dtk ditranskripsi dalam {res['elapsed_sec']:.1f} dtk")


def stage_stt(api: Api, jid: str) -> int:
    work = Path(tempfile.mkdtemp(prefix="stt-"))
    try:
        inp = api.json("GET", f"/api/internal/jobs/{jid}/input")
        if not isinstance(inp, dict) or inp.get("mode") != "stt":
            raise JobError("Input job tidak ditemukan")
        mask_input(inp)
        process_stt(api, jid, inp, work)
        return 0
    except JobError as e:
        log(f"Job {jid[:8]} gagal: {e}")
        report_failed(api, jid, str(e))
    except Exception as e:  # noqa: BLE001
        log(f"Job {jid[:8]} gagal: {type(e).__name__}")  # tanpa traceback: pesan bisa memuat isi transkrip
        report_failed(api, jid, f"Kesalahan internal transkripsi ({type(e).__name__})")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 1


# ------------------------------------------------------------------ mode Worker
def report_failed(api: Api, jid: str, msg: str) -> None:
    try:
        api.json("POST", f"/api/internal/jobs/{jid}/status", {"status": "failed", "error": msg[:300]})
    except Exception as e:  # noqa: BLE001
        log(f"Gagal melapor status failed ({type(e).__name__})")


def process_remote(api: Api, jid: str, inp: object) -> None:
    work = Path(tempfile.mkdtemp(prefix="job-"))
    try:
        if not isinstance(inp, dict):
            raise JobError("Input job tidak ditemukan")
        mask_input(inp)
        if inp.get("mode") == "stt":
            process_stt(api, jid, inp, work)
            return
        log(f"Memproses job {jid[:8]} mode={inp.get('mode')} num_step={inp.get('num_step')} chars={len(str(inp.get('text') or ''))}")

        def progress(done: int, total: int) -> None:
            try:
                api.json("POST", f"/api/internal/jobs/{jid}/progress", {"done": done, "total": total})
            except Exception as e:  # noqa: BLE001
                log(f"progress gagal terkirim ({type(e).__name__})")

        ref_wav = None
        if inp.get("mode") == "clone":
            raw = work / "ref.raw"
            api.download(f"/api/internal/jobs/{jid}/ref", raw)
            ref_wav = prep_ref(raw, work / "ref.wav")
        res = render_job(inp, work, ref_wav, progress)
        api.upload(f"/api/internal/jobs/{jid}/result?fmt=wav", res["wav"])
        api.upload(f"/api/internal/jobs/{jid}/result?fmt=mp3", res["mp3"])
        if res.get("srt"):
            api.upload(f"/api/internal/jobs/{jid}/result?fmt=srt", res["srt"])
        if res.get("json"):
            api.upload(f"/api/internal/jobs/{jid}/result?fmt=json", res["json"])
        api.json("POST", f"/api/internal/jobs/{jid}/status", {
            "status": "done", "audio_sec": round(res["audio_sec"], 3),
            "elapsed_sec": round(res["elapsed_sec"], 3), "rtf": round(res["rtf"], 4),
        })
        log(f"Job {jid[:8]} selesai: audio {res['audio_sec']:.1f} dtk, render {res['elapsed_sec']:.1f} dtk, RTF {res['rtf']:.2f}")
    except JobError as e:
        log(f"Job {jid[:8]} gagal: {e}")
        report_failed(api, jid, str(e))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()  # teks job sudah di-mask di log
        report_failed(api, jid, f"Kesalahan internal render ({type(e).__name__})")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main_remote() -> int:
    base, token = os.environ.get("WORKER_URL", ""), os.environ.get("JOB_TOKEN", "")
    if not base or not token:
        log("WORKER_URL/JOB_TOKEN belum diatur")
        return 2
    api = Api(base, token)
    targets: list[str] = []
    jid_env = os.environ.get("JOB_ID", "").strip()
    if jid_env:
        if not UUID_RE.match(jid_env):
            log("JOB_ID tidak valid")
            return 2
        targets.append(jid_env)
    done = 0
    while True:
        if targets:
            claim = api.json("POST", "/api/internal/claim", {"job_id": targets.pop(0)})
            if not claim.get("job_id"):
                continue  # sudah diambil/selesai; lanjut ke antrean umum
        else:
            claim = api.json("POST", "/api/internal/claim", {})
            if not claim.get("job_id"):
                break
        process_remote(api, claim["job_id"], claim.get("input"))
        done += 1
    log(f"Selesai. Job diproses di run ini: {done}")
    return 0


# ------------------------------------------------------------------ render paralel (tahap workflow)
def gh_output(**kv: object) -> None:
    lines = "".join(f"{k}={v}\n" for k, v in kv.items())
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(lines)
    else:
        print(lines, end="")


def mask_input(inp: dict) -> None:
    for k in ("text", "ref_text", "ref_key", "instruct", "filename"):
        mask(inp.get(k))


def stage_plan(api: Api, jid: str) -> int:
    """Klaim job, hitung potongan, tentukan jumlah runner. Ringan: tanpa model dan tanpa pip install."""
    claim = api.json("POST", "/api/internal/claim", {"job_id": jid})
    if not claim.get("job_id"):
        log("Job sudah diambil atau selesai; tidak ada yang dirender")
        gh_output(shards="[]", nshards="0", whisper="false", chunks="0", stt="false", align="false")
        return 0
    inp = claim.get("input")
    try:
        if not isinstance(inp, dict):
            raise JobError("Input job tidak ditemukan")
        mask_input(inp)
        if inp.get("mode") == "stt":
            log(f"Job {jid[:8]} mode=stt")
            gh_output(shards="[]", nshards="0", whisper="true", chunks="0", stt="true", align="false")
            return 0
        chunks = make_chunks(inp)
        mode = str(inp.get("mode") or "auto")
        try:
            cap = max(1, min(8, int(os.environ.get("RENDER_SHARDS") or MAX_SHARDS)))
        except ValueError:
            cap = MAX_SHARDS
        n = choose_shards(mode, len(chunks), cap)
        whisper = mode == "clone" and not str(inp.get("ref_text") or "").strip()
        # Timestamp kata (opsional per job): tiap shard menjalankan Whisper untuk potongannya sendiri bila true.
        align = bool(inp.get("word_timestamps"))
        log(f"Job {jid[:8]} mode={mode} num_step={inp.get('num_step')} chars={len(str(inp.get('text') or ''))} "
            f"potongan={len(chunks)} runner={n} whisper={whisper} align={align}")
        api.json("POST", f"/api/internal/jobs/{jid}/progress", {"done": 0, "total": len(chunks)})
        gh_output(shards=json.dumps(list(range(n))), nshards=n, whisper="true" if whisper else "false", chunks=len(chunks),
                  stt="false", align="true" if align else "false")
        return 0
    except JobError as e:
        log(f"Job {jid[:8]} gagal: {e}")
        report_failed(api, jid, str(e))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        report_failed(api, jid, f"Kesalahan internal render ({type(e).__name__})")
    gh_output(shards="[]", nshards="0", whisper="false", chunks="0", stt="false", align="false")
    return 0


def stage_shard(api: Api, jid: str, idx: int, n: int, parts_dir: Path) -> int:
    """Render potongan idx, idx+n, ... lalu tulis WAV + shard-{idx}.json ke parts_dir (diunggah sebagai artifact).
    Bila job meminta timestamp kata, Whisper per kata juga dijalankan di sini untuk potongan milik shard ini."""
    parts_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="ref-"))
    try:
        inp = api.json("GET", f"/api/internal/jobs/{jid}/input")
        if not isinstance(inp, dict) or not inp:
            raise JobError("Input job tidak ditemukan")
        mask_input(inp)
        ref_wav = None
        if inp.get("mode") == "clone":
            raw = work / "ref.raw"
            api.download(f"/api/internal/jobs/{jid}/ref", raw)
            ref_wav = prep_ref(raw, work / "ref.wav")

        def progress(done: int, n_sel: int, total: int) -> None:
            # Perkiraan global = bagian runner ini x jumlah runner. Worker menyimpan nilai terbesar (tidak mundur).
            try:
                api.json("POST", f"/api/internal/jobs/{jid}/progress", {"done": min(total, done * n), "total": total})
            except Exception as e:  # noqa: BLE001
                log(f"progress gagal terkirim ({type(e).__name__})")

        g = generate_parts(inp, parts_dir, ref_wav, progress, shard=(idx, n))
        words_ok: list[int] = []
        if inp.get("word_timestamps") and g["parts"]:
            # Model TTS sudah tidak dibutuhkan; lepas dulu agar Whisper punya cukup RAM.
            release_model()
            words_ok = write_chunk_words(g["parts"], str(inp.get("language") or "id"), parts_dir, work)
        meta = {"shard": idx, "shards": n, "sr": g["sr"], "gen_sec": g["gen_sec"], "load_sec": g["load_sec"],
                "total": g["total"], "chunks": [gi for gi, _ in g["parts"]], "words": words_ok}
        (parts_dir / f"shard-{idx}.json").write_text(json.dumps(meta))
        log(f"Runner {idx + 1}/{n} selesai: {len(meta['chunks'])} potongan, render {g['gen_sec']:.1f} dtk")
        return 0
    except JobError as e:
        log(f"Job {jid[:8]} gagal: {e}")
        report_failed(api, jid, str(e))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        report_failed(api, jid, f"Kesalahan internal render ({type(e).__name__})")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 1


def stage_finalize(api: Api, jid: str, n: int, parts_dir: Path) -> int:
    """Gabungkan potongan dari semua runner, unggah WAV/MP3, tandai selesai."""
    work = Path(tempfile.mkdtemp(prefix="final-"))
    try:
        metas = []
        for i in range(n):
            mp = parts_dir / f"shard-{i}.json"
            if not mp.exists():
                raise JobError("Hasil render tidak lengkap (bagian runner hilang)")
            metas.append(json.loads(mp.read_text()))
        order = sorted(c for m in metas for c in m["chunks"])
        total = metas[0]["total"]
        if not order or order != list(range(total)):
            raise JobError("Hasil render tidak lengkap (potongan hilang)")
        files = [(parts_dir / f"c{i:04d}.wav").resolve() for i in order]
        if any(not f.exists() for f in files):
            raise JobError("Hasil render tidak lengkap (file audio hilang)")
        sr = int(metas[0]["sr"])
        a = assemble(files, sr, work)
        # Waktu dinding = runner paling lambat (semuanya berjalan bersamaan).
        elapsed = max(float(m["gen_sec"]) for m in metas)
        audio_sec = a["audio_sec"]
        rtf = elapsed / audio_sec if audio_sec > 0 else 0.0
        api.upload(f"/api/internal/jobs/{jid}/result?fmt=wav", a["wav"])
        api.upload(f"/api/internal/jobs/{jid}/result?fmt=mp3", a["mp3"])
        inp: dict = {}
        try:
            inp = api.json("GET", f"/api/internal/jobs/{jid}/input")
            mask_input(inp)
            srt = write_srt(inp, files, work)
            if srt:
                api.upload(f"/api/internal/jobs/{jid}/result?fmt=srt", srt)
        except Exception as e:  # noqa: BLE001
            log(f"Subtitle SRT gagal diunggah ({type(e).__name__}); audio tetap tersedia")
        # Whisper JSON (opsional per job): timestamp kata sudah dibuat per potongan di tiap shard (paralel),
        # di sini hanya digabung dengan offset. Harus terunggah SEBELUM status done agar UI langsung melihatnya.
        try:
            if isinstance(inp, dict) and inp.get("word_timestamps"):
                wj = merge_word_json(str(inp.get("language") or "id"), parts_dir, metas, order, files, audio_sec, work)
                if wj:
                    api.upload(f"/api/internal/jobs/{jid}/result?fmt=json", wj)
        except Exception as e:  # noqa: BLE001
            log(f"Whisper JSON gagal diunggah ({type(e).__name__}); audio tetap tersedia")
        api.json("POST", f"/api/internal/jobs/{jid}/status", {
            "status": "done", "audio_sec": round(audio_sec, 3),
            "elapsed_sec": round(elapsed, 3), "rtf": round(rtf, 4),
        })
        log(f"Job {jid[:8]} selesai: audio {audio_sec:.1f} dtk, render {elapsed:.1f} dtk ({n} runner), RTF {rtf:.2f}")
        return 0
    except JobError as e:
        log(f"Job {jid[:8]} gagal: {e}")
        report_failed(api, jid, str(e))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        report_failed(api, jid, f"Kesalahan internal render ({type(e).__name__})")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 1


def main_stage(a: argparse.Namespace) -> int:
    base, token = os.environ.get("WORKER_URL", ""), os.environ.get("JOB_TOKEN", "")
    jid = os.environ.get("JOB_ID", "").strip()
    if not base or not token:
        log("WORKER_URL/JOB_TOKEN belum diatur")
        return 2
    if not UUID_RE.match(jid):
        log("JOB_ID tidak valid")
        return 2
    api = Api(base, token)
    parts = Path(a.parts)
    if a.stage == "plan":
        return stage_plan(api, jid)
    if a.stage == "stt":
        return stage_stt(api, jid)
    if a.shards is None or a.shards < 1:
        log("--shards wajib untuk tahap shard/finalize")
        return 2
    if a.stage == "shard":
        if a.shard is None or not (0 <= a.shard < a.shards):
            log("--shard di luar rentang")
            return 2
        return stage_shard(api, jid, a.shard, a.shards, parts)
    return stage_finalize(api, jid, a.shards, parts)


# ------------------------------------------------------------------ mode lokal
def main_local(inp_path: str, out_dir: str) -> int:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    inp = json.loads(Path(inp_path).read_text())
    work = Path(tempfile.mkdtemp(prefix="local-"))
    summary: dict = {"status": "failed"}
    code = 1
    try:
        ref_wav = None
        if inp.get("mode") == "clone":
            if not inp.get("ref_path"):
                raise JobError("ref_path wajib untuk mode clone lokal")
            ref_wav = prep_ref(Path(inp["ref_path"]), work / "ref.wav")
        t0 = time.time()
        res = render_job(inp, work, ref_wav, lambda d, t: log(f"progress {d}/{t}"))
        shutil.copy(res["wav"], out / "output.wav")
        shutil.copy(res["mp3"], out / "output.mp3")
        if res.get("srt"):
            shutil.copy(res["srt"], out / "output.srt")
        if res.get("json"):
            shutil.copy(res["json"], out / "output.json")
        summary = {
            "status": "done", "mode": inp.get("mode"), "num_step": inp.get("num_step"),
            "chars": len(str(inp.get("text") or "")), "chunks": res["chunks"],
            "audio_sec": round(res["audio_sec"], 2), "gen_sec": round(res["elapsed_sec"], 2),
            "rtf": round(res["rtf"], 3), "model_load_sec": round(res["load_sec"], 1),
            "total_sec": round(time.time() - t0, 1),
        }
        code = 0
    except JobError as e:
        summary = {"status": "failed", "error": str(e)}
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        summary = {"status": "failed", "error": f"Kesalahan internal render ({type(e).__name__})"}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    log("RINGKASAN: " + json.dumps(summary))
    gh = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh:
        with open(gh, "a") as f:
            f.write("### Hasil render lokal\n\n```json\n" + json.dumps(summary, indent=2) + "\n```\n")
    return code


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", metavar="INPUT_JSON", help="jalankan tanpa Worker (uji/benchmark)")
    ap.add_argument("--out", default="out", help="folder keluaran untuk mode lokal")
    ap.add_argument("--stage", choices=["plan", "shard", "finalize", "stt"], help="tahap render paralel di workflow")
    ap.add_argument("--shard", type=int, help="indeks runner (0-based) untuk --stage shard")
    ap.add_argument("--shards", type=int, help="jumlah runner untuk --stage shard/finalize")
    ap.add_argument("--parts", default="parts", help="folder potongan WAV antar-tahap")
    a = ap.parse_args()
    if a.local:
        sys.exit(main_local(a.local, a.out))
    sys.exit(main_stage(a) if a.stage else main_remote())
