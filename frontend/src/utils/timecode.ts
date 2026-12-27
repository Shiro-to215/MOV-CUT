import { Clip, WindowPreset } from '../types/video';

export function frameToSeconds(frame: number, fps: number): number {
  if (fps <= 0) return 0;
  return Math.max(0, frame) / fps;
}

export function secondsToFrame(
  seconds: number,
  fps: number,
  maxFrame: number
): number {
  if (fps <= 0) return 0;
  const raw = Math.round(seconds * fps);
  return Math.max(0, Math.min(maxFrame, raw));
}

export function clampFrame(frame: number, maxFrame: number): number {
  return Math.max(0, Math.min(maxFrame, Math.round(frame)));
}

export function formatFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb.toFixed(1)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb.toFixed(1)} MB`;
  const gb = mb / 1024;
  return `${gb.toFixed(2)} GB`;
}

export function formatRelativeTime(
  seconds: number,
  forceHours = false
): string {
  const safe = Math.max(0, seconds);
  const totalMs = Math.round(safe * 1000);
  const ms = totalMs % 1000;
  const totalSec = Math.floor(totalMs / 1000);
  const sec = totalSec % 60;
  const totalMin = Math.floor(totalSec / 60);
  const min = totalMin % 60;
  const hr = Math.floor(totalMin / 60);

  const msStr = String(ms).padStart(3, '0');
  const secStr = String(sec).padStart(2, '0');
  const minStr = String(min).padStart(2, '0');

  if (hr > 0 || forceHours) {
    const hrStr = String(hr).padStart(2, '0');
    return `${hrStr}:${minStr}:${secStr}.${msStr}`;
  }
  return `${minStr}:${secStr}.${msStr}`;
}

export function formatRulerTick(seconds: number, spanSec: number): string {
  const safe = Math.max(0, seconds);
  const totalMs = Math.round(safe * 1000);
  const ms = totalMs % 1000;
  const totalSec = Math.floor(totalMs / 1000);
  const sec = totalSec % 60;
  const totalMin = Math.floor(totalSec / 60);
  const min = totalMin % 60;
  const hr = Math.floor(totalMin / 60);

  const base =
    hr > 0
      ? `${hr}:${String(min).padStart(2, '0')}:${String(sec).padStart(2, '0')}`
      : `${String(min).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;

  if (spanSec <= 10 && ms > 0) {
    return `${base}.${String(Math.floor(ms / 100))}`;
  }
  return base;
}

export function formatAbsoluteTime(
  baseIso: string,
  offsetSeconds: number
): { full: string; timeOnly: string } {
  const baseMs = Date.parse(baseIso);
  if (Number.isNaN(baseMs)) {
    return { full: '----/--/-- --:--:--.---', timeOnly: '--:--:--.---' };
  }
  const target = new Date(baseMs + Math.round(offsetSeconds * 1000));
  const year = target.getFullYear();
  const month = String(target.getMonth() + 1).padStart(2, '0');
  const day = String(target.getDate()).padStart(2, '0');
  const hh = String(target.getHours()).padStart(2, '0');
  const mm = String(target.getMinutes()).padStart(2, '0');
  const ss = String(target.getSeconds()).padStart(2, '0');
  const mmm = String(target.getMilliseconds()).padStart(3, '0');
  const timeOnly = `${hh}:${mm}:${ss}.${mmm}`;
  return {
    full: `${year}-${month}-${day} ${timeOnly}`,
    timeOnly,
  };
}

/**
 * Convert an ISO timestamp string to local datetime-local input value + ms part
 * so users can manually calibrate the base start time cleanly.
 */
export function splitIsoForEditor(iso: string): {
  dateTimeLocal: string;
  millis: string;
} {
  const parsed = Date.parse(iso);
  const d = Number.isNaN(parsed) ? new Date() : new Date(parsed);
  const y = d.getFullYear();
  const mo = String(d.getMonth() + 1).padStart(2, '0');
  const da = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mi = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  const ms = String(d.getMilliseconds()).padStart(3, '0');
  return {
    dateTimeLocal: `${y}-${mo}-${da}T${hh}:${mi}:${ss}`,
    millis: ms,
  };
}

export function joinEditorToIso(
  dateTimeLocal: string,
  millis: string
): string | null {
  if (!dateTimeLocal) return null;
  const msNum = Math.max(0, Math.min(999, parseInt(millis || '0', 10) || 0));
  const localDate = new Date(dateTimeLocal);
  if (Number.isNaN(localDate.getTime())) return null;
  localDate.setMilliseconds(msNum);

  const tzOffsetMin = -localDate.getTimezoneOffset();
  const sign = tzOffsetMin >= 0 ? '+' : '-';
  const absMin = Math.abs(tzOffsetMin);
  const tzH = String(Math.floor(absMin / 60)).padStart(2, '0');
  const tzM = String(absMin % 60).padStart(2, '0');

  const y = localDate.getFullYear();
  const mo = String(localDate.getMonth() + 1).padStart(2, '0');
  const da = String(localDate.getDate()).padStart(2, '0');
  const hh = String(localDate.getHours()).padStart(2, '0');
  const mi = String(localDate.getMinutes()).padStart(2, '0');
  const ss = String(localDate.getSeconds()).padStart(2, '0');
  const mmm = String(msNum).padStart(3, '0');
  return `${y}-${mo}-${da}T${hh}:${mi}:${ss}.${mmm}${sign}${tzH}:${tzM}`;
}

const BASE_PRESETS: Array<{ id: string; label: string; sec: number }> = [
  { id: '5s', label: '5秒', sec: 5 },
  { id: '30s', label: '30秒', sec: 30 },
  { id: '5m', label: '5分', sec: 300 },
  { id: '30m', label: '30分', sec: 1800 },
];

export function getAvailableWindowPresets(durationSec: number): WindowPreset[] {
  const safeDuration = Math.max(0.1, durationSec);
  const filtered = BASE_PRESETS.filter((p) => p.sec < safeDuration).map(
    (p) => ({ ...p, isFull: false })
  );
  filtered.push({
    id: 'full',
    label: '全体',
    sec: safeDuration,
    isFull: true,
  });
  return filtered;
}

export function getNextClipName(clips: Clip[]): string {
  let maxNum = 0;
  for (const clip of clips) {
    if (/^[1-9]\d*$/.test(clip.name.trim())) {
      const val = parseInt(clip.name.trim(), 10);
      if (val > maxNum) maxNum = val;
    }
  }
  return String(maxNum + 1);
}

/**
 * Sort clips chronologically by startFrame (tie-break endFrame) and assign
 * overall chronological index names ("1", "2", "3", ...) to auto-named clips
 * while preserving manually renamed clips.
 */
export function normalizeClips(clips: Clip[]): Clip[] {
  const sorted = [...clips].sort(
    (a, b) => a.startFrame - b.startFrame || a.endFrame - b.endFrame
  );
  return sorted.map((clip, idx) =>
    clip.isCustomName ? clip : { ...clip, name: String(idx + 1) }
  );
}
