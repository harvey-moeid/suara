import { fetchText } from './api';

// Unduh SRT/TXT hasil job (diambil lewat fetch berheader passcode).
export async function downloadText(id: string, fmt: 'txt' | 'srt'): Promise<void> {
  const text = await fetchText(id, fmt);
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = `suara-${id.slice(0, 8)}.${fmt}`;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 10000);
}
