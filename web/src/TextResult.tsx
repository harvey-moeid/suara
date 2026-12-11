import { useEffect, useState } from 'react';
import { fetchText } from './api';
import { downloadText } from './download';
import { errMsg } from './format';
import { BTN_SECONDARY, FIELD, LABEL } from './ui/styles';

// Transkrip hasil Whisper: tampil, salin, unduh TXT/SRT.
export default function TextResult({ id }: { id: string }) {
  const [text, setText] = useState<string | null>(null);
  const [err, setErr] = useState('');
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    let dead = false;
    setText(null);
    setErr('');
    setCopied(false);
    fetchText(id, 'txt')
      .then((t) => !dead && setText(t))
      .catch((e) => !dead && setErr(errMsg(e)));
    return () => {
      dead = true;
    };
  }, [id]);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text ?? '');
      setCopied(true);
    } catch {
      setErr('Tidak bisa menyalin. Blok teks lalu salin manual.');
    }
  };

  return (
    <div className="space-y-3">
      {text !== null && (
        <div>
          <label className={LABEL} htmlFor={`transkrip-${id}`}>Transkrip</label>
          <textarea id={`transkrip-${id}`} readOnly className={`${FIELD} min-h-40`} value={text} />
        </div>
      )}
      {text === null && !err && <p className="text-sm text-muted">Memuat transkrip...</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={BTN_SECONDARY} disabled={text === null} onClick={() => void copy()}>{copied ? 'Tersalin' : 'Salin teks'}</button>
        <button type="button" className={BTN_SECONDARY} onClick={() => downloadText(id, 'txt').catch((e) => setErr(errMsg(e)))}>Unduh TXT</button>
        <button type="button" className={BTN_SECONDARY} onClick={() => downloadText(id, 'srt').catch((e) => setErr(errMsg(e)))}>Unduh SRT</button>
      </div>
      {err && <p role="alert" className="text-sm text-bad">{err}</p>}
    </div>
  );
}
