"""Uji pembuat Whisper JSON (murni Python, tanpa model): python scripts/test_whisper_json.py"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from subtitle import MAX_SEG_CHARS, whisper_json  # noqa: E402


def test_basic() -> None:
    r = whisper_json([
        {"text": " Halo", "timestamp": (0.0, 0.4)},
        {"text": " dunia.", "timestamp": (0.4, 0.9)},
        {"text": " ", "timestamp": (0.9, 1.0)},  # kata kosong dibuang
        {"text": " Ini", "timestamp": (1.2, None)},  # akhir hilang -> awal kata berikutnya
        {"text": " tes", "timestamp": (None, None)},  # awal hilang -> akhir kata sebelumnya
        {"text": " akhir!", "timestamp": (1.8, None)},  # akhir terakhir -> durasi
    ], 2.0, "id")
    assert r["language"] == "indonesian" and r["duration"] == 2.0
    assert [w["word"] for w in r["words"]] == ["Halo", "dunia.", "Ini", "tes", "akhir!"]
    assert r["text"] == "Halo dunia. Ini tes akhir!"
    assert len(r["segments"]) == 2  # dipotong di "dunia." dan "akhir!"
    assert r["segments"][0]["text"] == "Halo dunia."
    assert r["words"][-1]["end"] == 2.0
    assert all(w["start"] <= w["end"] <= 2.0 for w in r["words"])
    json.dumps(r, ensure_ascii=False)


def test_clamp_and_empty() -> None:
    r = whisper_json([{"text": "x", "timestamp": (5.0, 9.0)}], 3.0, "en")
    assert r["words"][0]["start"] == 3.0 and r["words"][0]["end"] == 3.0
    e = whisper_json([], 1.0, "id")
    assert e["words"] == [] and e["segments"] == [] and e["text"] == ""


def test_long_segment_split() -> None:
    words = [{"text": f" kata{i}", "timestamp": (i * 0.3, i * 0.3 + 0.25)} for i in range(40)]
    r = whisper_json(words, 12.0, "id")
    assert len(r["segments"]) > 1
    assert all(sum(len(w["word"]) + 1 for w in s["words"][:-1]) < MAX_SEG_CHARS for s in r["segments"])
    assert sum(len(s["words"]) for s in r["segments"]) == 40


if __name__ == "__main__":
    test_basic()
    test_clamp_and_empty()
    test_long_segment_split()
    print("OK")
