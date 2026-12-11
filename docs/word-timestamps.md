# Whisper JSON (timestamp per kata)

Job **Buat suara** bisa menghasilkan `output.json` selain MP3, WAV, dan SRT. Isinya timestamp per kata
yang diukur Whisper (`openai/whisper-large-v3-turbo`) pada audio hasil akhir (`output.wav`), bukan perkiraan
sebanding panjang teks seperti SRT.

## Cara pakai

- UI: centang **Timestamp per kata (Whisper JSON)** di form Buat suara. Setelah job selesai, tombol **Unduh JSON** muncul.
- API: kirim field form `word_timestamps=true` ke `POST /api/jobs`, lalu ambil `GET /api/jobs/:id/text?fmt=json`.
- Opsional per job (default mati). Whisper memuat model ~1,6 GB (di-cache Actions) dan menambah waktu di tahap finalize.

## Format

Bergaya OpenAI `verbose_json` (satuan detik):

```json
{
  "task": "transcribe",
  "language": "indonesian",
  "duration": 12.48,
  "text": "Halo dunia. Ini tes.",
  "segments": [{ "id": 0, "start": 0.0, "end": 0.9, "text": "Halo dunia.", "words": [] }],
  "words": [{ "word": "Halo", "start": 0.0, "end": 0.4 }]
}
```

- `words` berisi tiap kata dengan `start` dan `end`. Segmen dibentuk dari kata (dipotong di `.` `!` `?` atau lewat 80 karakter).
- Teks adalah **hasil dengar Whisper**, jadi bisa beda dari teks input (mis. angka, singkatan, tag non-verbal seperti `[laughter]`).
- Kegagalan membuat JSON tidak menggagalkan job: audio, MP3, dan SRT tetap tersedia, dan `hasJson` bernilai false.

## Alur teknis

1. Worker menyimpan `word_timestamps` di `input.json` job.
2. Tahap `plan` membaca flag itu dan mengeluarkan output `align`.
3. Tahap `finalize` memakai `setup-tts` (torch + Whisper) hanya bila `align=true`, menggabungkan potongan, lalu menjalankan
   Whisper dengan `return_timestamps="word"` pada hasil gabungan, mengunggah `output.json`, baru menandai job selesai.
4. Pembuat JSON murni ada di `scripts/subtitle.py` (`whisper_json`), diuji lewat `python scripts/test_whisper_json.py`.
