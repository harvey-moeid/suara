"""Pembuat subtitle SRT. Murni Python (tanpa model) agar bisa jalan di tahap finalize.

Dua pemakai:
  - hasil TTS: waktu tiap potongan diketahui dari durasi WAV-nya; waktu di dalam potongan
    diperkirakan sebanding dengan panjang teks.
  - suara ke teks: segmen bertimestamp dari Whisper.

Selain SRT, `whisper_json` mengubah keluaran Whisper per kata menjadi JSON bergaya OpenAI verbose_json.
"""
from __future__ import annotations

import re

from expressive import NONVERBAL_TAGS, normalize_expressive

MAX_CUE_CHARS = 42  # satu baris yang nyaman dibaca di layar ponsel
MAX_SEG_CHARS = 80  # batas panjang satu segmen pada Whisper JSON
# Kode bahasa form -> nama bahasa gaya Whisper/OpenAI (field "language" di verbose_json).
WHISPER_LANG = {"id": "indonesian", "jv": "javanese", "ms": "malay", "en": "english"}

_TAG_RE = re.compile(r"\[(?:%s)\]" % "|".join(sorted(map(re.escape, NONVERBAL_TAGS))), re.IGNORECASE)


def timestamp(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def to_srt(cues: list[tuple[float, float, str]]) -> str:
    return "".join(f"{i}\n{timestamp(a)} --> {timestamp(b)}\n{t}\n\n" for i, (a, b, t) in enumerate(cues, 1))


def strip_tags(text: str) -> str:
    """Tag non-verbal ([laughter], dll) tidak ditampilkan di subtitle."""
    return re.sub(r"\s{2,}", " ", _TAG_RE.sub(" ", text)).strip()


def wrap(text: str, limit: int = MAX_CUE_CHARS) -> list[str]:
    """Pecah per kata jadi baris <= limit karakter; potong juga setelah akhir kalimat."""
    lines: list[str] = []
    cur = ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > limit:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
        if cur.endswith((".", "!", "?")) and len(cur) >= limit // 3:
            lines.append(cur)
            cur = ""
    if cur:
        lines.append(cur)
    return lines


def spread(start: float, end: float, text: str) -> list[tuple[float, float, str]]:
    """Bagi rentang waktu ke baris-baris sebanding dengan jumlah karakternya."""
    lines = wrap(strip_tags(text))
    total = sum(len(x) for x in lines)
    cues, done = [], 0
    for line in lines:
        a = start + (end - start) * done / total
        done += len(line)
        cues.append((a, start + (end - start) * done / total, line))
    return cues


def display_texts(source: str, chunks: list[str], lang: str) -> list[str]:
    """Teks tampilan per potongan: pakai tulisan asli ("Rp5.000") bila bisa dipetakan dengan pasti,
    selain itu pakai teks ternormalisasi yang benar-benar diucapkan ("lima ribu rupiah")."""
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", source) if s.strip()]
    spoken = [normalize_expressive(s, indonesian=(lang == "id")).split() for s in sents]
    if [w for words in spoken for w in words] != [w for c in chunks for w in c.split()]:
        return chunks
    out: list[str] = []
    i = 0
    for chunk in chunks:
        need = len(chunk.split())
        j, got = i, 0
        while j < len(sents) and got < need:
            got += len(spoken[j])
            j += 1
        if got != need:  # satu kalimat panjang terbelah ke beberapa potongan
            return chunks
        out.append(" ".join(sents[i:j]))
        i = j
    return out


def tts_srt(source: str, chunks: list[str], durations: list[float], pause: float, lang: str) -> str:
    cues: list[tuple[float, float, str]] = []
    t = 0.0
    for text, dur in zip(display_texts(source, chunks, lang), durations):
        cues.extend(spread(t, t + dur, text))
        t += dur + pause
    return to_srt(cues)


def asr_srt(segments: list[dict], duration: float) -> str:
    """segments: keluaran Whisper [{"timestamp": (mulai, selesai|None), "text": str}]."""
    cues: list[tuple[float, float, str]] = []
    for k, seg in enumerate(segments):
        text = str(seg.get("text") or "").strip()
        start, end = seg.get("timestamp") or (None, None)
        if not text:
            continue
        if start is None:
            start = cues[-1][1] if cues else 0.0
        if end is None:  # Whisper kadang tidak memberi akhir untuk segmen terakhir
            nxt = segments[k + 1].get("timestamp") if k + 1 < len(segments) else None
            end = nxt[0] if nxt and nxt[0] is not None else duration
        start = min(max(0.0, float(start)), duration)
        end = min(max(start, float(end)), duration)
        cues.extend(spread(start, end, text))
    return to_srt(cues)


def whisper_json(words: list[dict], duration: float, language: str) -> dict:
    """words: keluaran pipeline Whisper dengan return_timestamps="word",
    [{"timestamp": (mulai, selesai|None), "text": str}], dalam detik.

    Hasil: JSON bergaya OpenAI verbose_json (task, language, duration, text, segments[], words[]).
    Segmen dibentuk dari kata: dipotong di akhir kalimat (. ! ?) atau bila melewati MAX_SEG_CHARS.
    """
    out: list[dict] = []
    for k, w in enumerate(words):
        text = str(w.get("text") or "").strip()
        if not text:
            continue
        start, end = w.get("timestamp") or (None, None)
        if start is None:
            start = out[-1]["end"] if out else 0.0
        if end is None:  # Whisper kadang tidak memberi akhir untuk kata terakhir
            nxt = next((x["timestamp"][0] for x in words[k + 1:]
                        if x.get("timestamp") and x["timestamp"][0] is not None), None)
            end = nxt if nxt is not None else duration
        start = min(max(0.0, float(start)), duration)
        end = min(max(start, float(end)), duration)
        out.append({"word": text, "start": round(start, 3), "end": round(end, 3)})

    segments: list[dict] = []
    cur: list[dict] = []

    def flush() -> None:
        if cur:
            segments.append({"id": len(segments), "start": cur[0]["start"], "end": cur[-1]["end"],
                             "text": " ".join(x["word"] for x in cur), "words": list(cur)})
            cur.clear()

    for w in out:
        cur.append(w)
        if w["word"].endswith((".", "!", "?")) or sum(len(x["word"]) + 1 for x in cur) >= MAX_SEG_CHARS:
            flush()
    flush()
    return {"task": "transcribe", "language": WHISPER_LANG.get(language, language), "duration": round(duration, 3),
            "text": " ".join(x["word"] for x in out), "segments": segments, "words": out}
