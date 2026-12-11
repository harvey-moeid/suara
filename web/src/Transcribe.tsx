import { useCallback, useEffect, useRef, useState } from 'react';
import { AuthError, getJob, submitTranscribe } from './api';
import type { Job, Meta } from './api';
import { errMsg, fmtDur } from './format';
import TextResult from './TextResult';
import { BTN_DANGER, BTN_PRIMARY, BTN_SECONDARY, CARD, FIELD, LABEL } from './ui/styles';

const LANGS: [string, string][] = [['id', 'Indonesia'], ['jv', 'Jawa'], ['ms', 'Melayu'], ['en', 'Inggris'], ['auto', 'Deteksi otomatis']];
const MAX_BYTES = 20 * 1024 * 1024; // sama dengan Worker
const MAX_REC_SEC = 600; // sama dengan batas 10 menit di runner

interface TranscribeProps {
  meta: Meta | null;
  onLogout: () => void;
  refreshMeta: () => Promise<void>;
  refreshLibrary: () => Promise<void>;
}

interface AudioState {
  blob: Blob;
  name: string;
  url: string;
}

// Menu suara ke teks: unggah/rekam audio, antre, lalu tampilkan transkrip Whisper.
export default function Transcribe({ meta, onLogout, refreshMeta, refreshLibrary }: TranscribeProps) {
  const [audio, setAudio] = useState<AudioState | null>(null);
  const [language, setLanguage] = useState('id');
  const [recording, setRecording] = useState(false);
  const [recSec, setRecSec] = useState(0);
  const [formErr, setFormErr] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [activeId, setActiveId] = useState('');
  const [job, setJob] = useState<Job | null>(null);
  const [jobErr, setJobErr] = useState('');

  const recRef = useRef<MediaRecorder | null>(null);
  const recTimer = useRef<number | undefined>(undefined);

  useEffect(() => {
    if (!activeId) return;
    let stop = false;
    let timer: number | undefined;
    const tick = async () => {
      try {
        const j = await getJob(activeId);
        if (stop) return;
        setJob(j);
        setJobErr('');
        if (j.status === 'done' || j.status === 'failed') {
          void refreshMeta();
          void refreshLibrary();
          return;
        }
      } catch (e) {
        if (stop) return;
        if (e instanceof AuthError) return onLogout();
        setJobErr(errMsg(e));
        if (errMsg(e).includes('tidak ditemukan')) return;
      }
      timer = window.setTimeout(tick, 4000);
    };
    void tick();
    return () => {
      stop = true;
      window.clearTimeout(timer);
    };
  }, [activeId, onLogout, refreshLibrary, refreshMeta]);

  const accept = (blob: Blob, name: string) => {
    setFormErr('');
    if (blob.size > MAX_BYTES) return setFormErr('File audio maksimal 20 MB');
    setAudio((prev) => {
      if (prev) URL.revokeObjectURL(prev.url);
      return { blob, name, url: URL.createObjectURL(blob) };
    });
  };

  const stopRec = useCallback(() => {
    if (recRef.current && recRef.current.state !== 'inactive') recRef.current.stop();
  }, []);

  const startRec = async () => {
    setFormErr('');
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      // Bitrate rendah cukup untuk ucapan dan menjaga rekaman 10 menit jauh di bawah 20 MB.
      const rec = new MediaRecorder(stream, { audioBitsPerSecond: 64000 });
      const chunks: Blob[] = [];
      const start = Date.now();
      rec.ondataavailable = (e) => {
        if (e.data.size) chunks.push(e.data);
      };
      rec.onstop = () => {
        stream.getTracks().forEach((t) => t.stop());
        window.clearInterval(recTimer.current);
        setRecording(false);
        accept(new Blob(chunks, { type: rec.mimeType || 'audio/webm' }), 'rekaman');
      };
      recRef.current = rec;
      setRecSec(0);
      rec.start();
      setRecording(true);
      recTimer.current = window.setInterval(() => {
        const s = (Date.now() - start) / 1000;
        setRecSec(Math.floor(s));
        if (s >= MAX_REC_SEC) stopRec();
      }, 250);
    } catch {
      setFormErr('Mikrofon tidak bisa diakses. Izinkan akses mikrofon atau unggah file audio.');
    }
  };

  const onSubmit = async () => {
    if (!audio) return setFormErr('Unggah atau rekam audio dulu');
    setFormErr('');
    setJobErr('');
    setJob(null);
    setActiveId('');
    setSubmitting(true);
    try {
      const r = await submitTranscribe(audio.blob, audio.name, language);
      setActiveId(r.job_id);
      void refreshMeta();
      void refreshLibrary();
    } catch (e) {
      if (e instanceof AuthError) onLogout();
      else setJobErr(errMsg(e));
    } finally {
      setSubmitting(false);
    }
  };

  const busy = submitting || (!!job && (job.status === 'queued' || job.status === 'running'));

  return (
    <div className="space-y-4">
      <section className={CARD}>
        <span className={LABEL}>Audio atau video (maks 10 menit / 20 MB)</span>
        <div className="flex flex-wrap gap-2">
          <label className={`${BTN_SECONDARY} cursor-pointer`}>
            Unggah file
            <input type="file" accept="audio/*,video/*" className="hidden" onChange={(e) => { const f = e.target.files?.[0]; if (f) accept(f, f.name); e.target.value = ''; }} />
          </label>
          {recording ? (
            <button type="button" className={BTN_DANGER} onClick={stopRec}>Berhenti ({fmtDur(recSec)})</button>
          ) : (
            <button type="button" className={BTN_SECONDARY} onClick={() => void startRec()}>Rekam suara</button>
          )}
        </div>
        {audio && (
          <div className="mt-2 space-y-1">
            <audio controls src={audio.url} className="w-full" />
            <p className="truncate text-xs text-muted">{audio.name}</p>
          </div>
        )}
        <div className="mt-4">
          <label className={LABEL} htmlFor="bahasa-stt">Bahasa yang diucapkan</label>
          <select id="bahasa-stt" className={FIELD} value={language} onChange={(e) => setLanguage(e.target.value)}>
            {LANGS.map(([c, n]) => <option key={c} value={c}>{n}</option>)}
          </select>
        </div>
        {meta && <p className="mt-3 text-xs text-muted">Kuota hari ini: {meta.quotaUsed}/{meta.quotaMax} job (dipakai bersama dengan Buat suara)</p>}
        {formErr && <p role="alert" className="mt-3 text-sm text-bad">{formErr}</p>}
        <button type="button" className={`${BTN_PRIMARY} mt-4 w-full`} disabled={busy || recording} onClick={() => void onSubmit()}>
          {submitting ? 'Mengirim...' : 'Ubah ke teks'}
        </button>
      </section>

      {(job || jobErr) && (
        <section className={CARD} aria-live="polite">
          <h2 className="mb-2 text-lg font-semibold">Status</h2>
          {job?.status === 'queued' && <p>Antre. Menunggu runner GitHub Actions menyala (biasanya 1-3 menit).</p>}
          {job?.status === 'running' && <p>Whisper sedang menstranskripsi. Bisa beberapa menit; yang pertama kali lebih lama karena mengunduh model.</p>}
          {job?.status === 'done' && <TextResult id={job.id} />}
          {job?.status === 'failed' && <p className="text-bad">Gagal: {job.error ?? 'Transkripsi gagal'}</p>}
          {jobErr && <p className="mt-2 text-sm text-bad">{jobErr}</p>}
        </section>
      )}
    </div>
  );
}
