#!/usr/bin/env python3
"""Tahap refasr: transkripsi audio referensi SEKALI untuk semua runner render paralel.

Tanpa tahap ini, tiap shard clone tanpa ref_text memuat Whisper large-v3-turbo di CPU dan menstranskripsi
referensi yang sama. Di sini Whisper jalan satu kali, hasilnya disimpan ke input job lewat
POST /api/internal/jobs/:id/ref-text, lalu shard membacanya dari /input dan melewati Whisper.

Tahap ini tidak boleh menggagalkan job: bila gagal atau transkrip kosong, tidak ada output ok=true dan
shard memakai jalur lama (Whisper sendiri). Isi transkrip tidak dicetak ke log (log Actions repo publik
bisa dibaca siapa saja); nilainya didaftarkan ke ::add-mask::.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render  # noqa: E402

# Sama dengan MAX_AUTO_REF_TEXT di worker/src/index.ts. Referensi maks 30 detik, jadi ini sudah longgar.
MAX_AUTO_REF_TEXT = 1000


def transcribe_ref(inp: dict, raw: Path, work: Path) -> str:
    """Whisper pada audio referensi; kembalikan teks satu baris (kosong bila tidak ada ucapan)."""
    wav = work / "ref16.wav"
    render.prep_stt(raw, wav)
    lang = str(inp.get("language") or "id")
    if lang not in render.ASR_LANGS:
        lang = "auto"
    out = render.run_whisper(wav, lang)
    text = " ".join(str(out.get("text") or "").split())
    return text[:MAX_AUTO_REF_TEXT]


def stage_refasr(api, jid: str) -> int:
    work = Path(tempfile.mkdtemp(prefix="refasr-"))
    try:
        inp = api.json("GET", f"/api/internal/jobs/{jid}/input")
        if not isinstance(inp, dict) or not inp:
            raise render.JobError("Input job tidak ditemukan")
        render.mask_input(inp)
        if inp.get("mode") != "clone":
            render.log("Bukan mode clone; tidak ada yang ditranskripsi")
            return 0
        if str(inp.get("ref_text") or "").strip():
            render.log("ref_text sudah ada; Whisper dilewati")
            render.gh_output(ok="true")
            return 0
        raw = work / "ref.raw"
        api.download(f"/api/internal/jobs/{jid}/ref", raw)
        text = transcribe_ref(inp, raw, work)
        if not text:
            render.log("Whisper tidak mendeteksi ucapan di referensi; shard memakai jalur bawaan")
            return 0
        render.mask(text)
        api.json("POST", f"/api/internal/jobs/{jid}/ref-text", {"ref_text": text})
        render.log(f"Transkrip referensi tersimpan ({len(text)} karakter); shard tidak perlu menjalankan Whisper")
        render.gh_output(ok="true")
        return 0
    except render.JobError as e:
        render.log(f"refasr dilewati: {e}")
    except Exception as e:  # noqa: BLE001
        # Tanpa traceback: pesan galat bisa memuat isi transkrip.
        render.log(f"refasr gagal ({type(e).__name__}); shard memakai jalur bawaan")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 1


def main() -> int:
    base, token = os.environ.get("WORKER_URL", ""), os.environ.get("JOB_TOKEN", "")
    jid = os.environ.get("JOB_ID", "").strip()
    if not base or not token:
        render.log("WORKER_URL/JOB_TOKEN belum diatur")
        return 2
    if not render.UUID_RE.match(jid):
        render.log("JOB_ID tidak valid")
        return 2
    return stage_refasr(render.Api(base, token), jid)


if __name__ == "__main__":
    sys.exit(main())
