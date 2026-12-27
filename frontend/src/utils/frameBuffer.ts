import { CacheStats, VideoInfo } from '../types/video';

const MAX_BLOBS = 6000;
const MAX_BITMAPS = 600;
const MAX_DRAG_MAP = 400;
const DECODE_CONCURRENCY = 2;
const PREFETCH_THROTTLE_MS = 80;
const STATS_POLL_MS = 300;

const KIND_DRAG_MAP = 2;
const HEARTBEAT_FRAME = 0xffffffff;

interface DragEntry {
  frame: number;
  bmp: ImageBitmap;
}

export class FastFrameBuffer {
  private readonly video: VideoInfo;
  private readonly scrubStep: number;
  private readonly onStatsChange?: (stats: CacheStats) => void;
  private readonly onFrameArrived?: (
    frame: number,
    bmp: ImageBitmap,
    kind: number
  ) => void;

  private readonly blobs = new Map<number, Blob>();
  private readonly blobKinds = new Map<number, number>();
  private readonly bitmaps = new Map<number, ImageBitmap>();
  private readonly decodingFrames = new Set<number>();

  private dragMap: DragEntry[] = [];
  private readonly dragFrameSet = new Set<number>();

  private streamAbort: AbortController | null = null;
  private reconnectTimer: number | null = null;
  private disposed = false;

  private activeCenter = 0;
  private direction = 1;
  private stride = 1;

  private lastPrefetchCenter = -10000;
  private lastPrefetchDir = 0;
  private lastPrefetchAt = 0;
  private prefetchTimer: number | null = null;
  private dragPrefetchTimer: number | null = null;

  private fineTimer: number | null = null;
  private lastFineRequested = -1;
  private lastFineDir = 0;
  private lastFineSentAt = 0;
  private stridePullInFlight = false;

  private activeDecodeWorkers = 0;
  private statsTimer: number | null = null;

  constructor(
    video: VideoInfo,
    onStatsChange?: (stats: CacheStats) => void,
    onFrameArrived?: (frame: number, bmp: ImageBitmap, kind: number) => void
  ) {
    this.video = video;
    this.scrubStep = Math.max(1, video.scrub_step || 1);
    this.onStatsChange = onStatsChange;
    this.onFrameArrived = onFrameArrived;

    this.connectStream();
    if (video.stats_url_template && onStatsChange) {
      this.scheduleStatsPoll(250);
    }
  }

  getDirection(): number {
    return this.direction;
  }

  /** Real-time check: are the next 10 scrub-grid frames decoded as ImageBitmaps? */
  isAheadReady(centerFrame: number, dir = 1): boolean {
    const total = Math.max(1, this.video.total_frames);
    const step = this.scrubStep;
    const aligned = Math.floor(centerFrame / step) * step;
    const d = dir < 0 ? -1 : 1;
    for (let k = 0; k < 10; k += 1) {
      const f = aligned + d * step * k;
      if (f < 0 || f >= total) break;
      if (!this.bitmaps.has(f)) {
        return false;
      }
    }
    return true;
  }

  getBitmapSync(frame: number): ImageBitmap | null {
    return this.bitmaps.get(frame) ?? null;
  }

  getBestBitmapSync(
    targetFrame: number,
    stepDir?: number
  ): { frame: number; bmp: ImageBitmap; isExact: boolean } | null {
    const exact = this.bitmaps.get(targetFrame);
    if (exact) {
      return { frame: targetFrame, bmp: exact, isExact: true };
    }

    const useDir = stepDir === 1 || stepDir === -1 ? stepDir : 0;

    let bestBehindFrame = -1;
    let bestBehindDist = Number.POSITIVE_INFINITY;
    let bestBehindBmp: ImageBitmap | null = null;

    let bestAnyFrame = -1;
    let bestAnyDist = Number.POSITIVE_INFINITY;
    let bestAnyBmp: ImageBitmap | null = null;

    const consider = (f: number, bmp: ImageBitmap) => {
      const d = Math.abs(f - targetFrame);
      if (d < bestAnyDist) {
        bestAnyDist = d;
        bestAnyFrame = f;
        bestAnyBmp = bmp;
      }
      if (useDir !== 0 && (f - targetFrame) * useDir <= 0) {
        if (d < bestBehindDist) {
          bestBehindDist = d;
          bestBehindFrame = f;
          bestBehindBmp = bmp;
        }
      }
    };

    for (const [f, bmp] of this.bitmaps) {
      consider(f, bmp);
    }

    const arr = this.dragMap;
    if (arr.length > 0) {
      let lo = 0;
      let hi = arr.length - 1;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (arr[mid].frame < targetFrame) {
          lo = mid + 1;
        } else {
          hi = mid;
        }
      }
      consider(arr[lo].frame, arr[lo].bmp);
      if (lo > 0) consider(arr[lo - 1].frame, arr[lo - 1].bmp);
      if (lo + 1 < arr.length) consider(arr[lo + 1].frame, arr[lo + 1].bmp);
    }

    if (useDir !== 0 && bestBehindBmp) {
      return { frame: bestBehindFrame, bmp: bestBehindBmp, isExact: false };
    }
    if (bestAnyBmp) {
      return { frame: bestAnyFrame, bmp: bestAnyBmp, isExact: false };
    }
    return null;
  }

  /** Strictly O(1) motion notification so key-repeat never stalls the main thread. */
  notifyMotion(
    centerFrame: number,
    explicitDelta?: number,
    isDragging = false
  ): void {
    if (this.disposed) return;

    const prevCenter = this.activeCenter;
    const prevDir = this.direction;
    const prevStride = this.stride;

    if (explicitDelta !== undefined && explicitDelta !== 0) {
      this.direction = explicitDelta > 0 ? 1 : -1;
      this.stride = Math.max(1, Math.min(60, Math.abs(Math.round(explicitDelta))));
    } else {
      // Timeline click, drag, or direct seek: always prioritize forward (+1) prefetch
      this.direction = 1;
      this.stride = 1;
    }

    this.activeCenter = centerFrame;

    // Cancel any pending fine focus when dragging or fast-stepping
    if (isDragging || this.stride >= 8) {
      this.cancelFineFocus();
    }

    // Wake lightweight 1-by-1 bitmap decode workers
    this.ensureDecodeWorkers();

    // If immediate ahead scrub slot is missing locally, do a single non-blocking RAM pull
    if (
      !this.stridePullInFlight &&
      this.video.stride_url_template &&
      this.isImmediateAheadMissing()
    ) {
      void this.pullCachedStride();
    }

    if (isDragging) {
      if (this.dragPrefetchTimer !== null) {
        window.clearTimeout(this.dragPrefetchTimer);
      }
      this.dragPrefetchTimer = window.setTimeout(() => {
        this.dragPrefetchTimer = null;
        if (!this.disposed) {
          this.sendServerPrefetch(true);
        }
      }, 100);
      return;
    }

    if (this.dragPrefetchTimer !== null) {
      window.clearTimeout(this.dragPrefetchTimer);
      this.dragPrefetchTimer = null;
    }

    const jumpedFar = Math.abs(centerFrame - prevCenter) > 400;
    if (this.direction !== prevDir || jumpedFar || this.stride !== prevStride) {
      this.sendServerPrefetch(false);
    } else {
      this.scheduleServerPrefetch();
    }
  }

  flushSeekSettled(centerFrame: number): void {
    if (this.disposed) return;
    if (this.dragPrefetchTimer !== null) {
      window.clearTimeout(this.dragPrefetchTimer);
      this.dragPrefetchTimer = null;
    }
    this.activeCenter = centerFrame;
    this.direction = 1;
    this.stride = 1;
    this.sendServerPrefetch(false);
    if (!this.stridePullInFlight && this.video.stride_url_template) {
      void this.pullCachedStride();
    }
  }

  cancelFineFocus(): void {
    if (this.fineTimer !== null) {
      window.clearTimeout(this.fineTimer);
      this.fineTimer = null;
    }
  }

  scheduleFineFocus(frame: number, immediate = false, dir = 1): void {
    if (this.disposed || !this.video.fine_url_template) return;
    this.cancelFineFocus();

    const total = Math.max(1, this.video.total_frames);
    const d = dir < 0 ? -1 : 1;

    // Early lookahead check: only skip if full 80f ahead is already present locally
    let allAheadPresent = true;
    for (let k = 0; k <= 80; k += 1) {
      const f = frame + d * k;
      if (f < 0 || f >= total) break;
      if (!this.bitmaps.has(f) && !this.blobs.has(f)) {
        allAheadPresent = false;
        break;
      }
    }
    if (allAheadPresent) {
      this.ensureDecodeWorkers();
      return;
    }

    const fire = () => {
      this.fineTimer = null;
      if (this.disposed) return;
      const now = performance.now();
      // Avoid spamming /fine while holding 1f arrows if current frame is already drawn
      if (
        immediate &&
        this.bitmaps.has(frame) &&
        d === this.lastFineDir &&
        Math.abs(frame - this.lastFineRequested) < 30 &&
        now - this.lastFineSentAt < 250
      ) {
        this.ensureDecodeWorkers();
        return;
      }
      this.lastFineRequested = frame;
      this.lastFineDir = d;
      this.lastFineSentAt = now;
      const url = `${this.video.fine_url_template.replace(
        '{frame}',
        String(frame)
      )}&dir=${d}`;
      void fetch(url).catch(() => undefined);
    };

    if (immediate) {
      fire();
    } else {
      this.fineTimer = window.setTimeout(fire, 60);
    }
  }

  private isImmediateAheadMissing(): boolean {
    const total = Math.max(1, this.video.total_frames);
    const step = this.scrubStep;
    const aligned = Math.floor(this.activeCenter / step) * step;
    for (let k = 0; k < 4; k += 1) {
      const f = aligned + this.direction * step * k;
      if (f < 0 || f >= total) break;
      if (!this.bitmaps.has(f) && !this.blobs.has(f)) {
        return true;
      }
    }
    return false;
  }

  private async pullCachedStride(): Promise<void> {
    if (this.disposed || this.stridePullInFlight) return;
    const template = this.video.stride_url_template;
    if (!template) return;
    this.stridePullInFlight = true;
    try {
      const step = this.scrubStep;
      const aligned = Math.floor(this.activeCenter / step) * step;
      const signedStep = this.direction * step;
      const url = template
        .replace('{start}', String(aligned))
        .replace('{step}', String(signedStep))
        .replace('{count}', '120');
      const resp = await fetch(url);
      if (!resp.ok || this.disposed) return;
      const buf = await resp.arrayBuffer();
      if (this.disposed || buf.byteLength < 4) return;
      const view = new DataView(buf);
      const count = view.getUint32(0, true);
      let offset = 4;
      let added = 0;
      for (let i = 0; i < count; i += 1) {
        if (offset + 8 > buf.byteLength) break;
        const frameIdx = view.getUint32(offset, true);
        const byteLen = view.getUint32(offset + 4, true);
        offset += 8;
        if (offset + byteLen > buf.byteLength) break;
        if (!this.bitmaps.has(frameIdx) && !this.blobs.has(frameIdx)) {
          const slice = new Uint8Array(buf, offset, byteLen);
          this.putBlob(
            frameIdx,
            new Blob([slice], { type: 'image/jpeg' }),
            0
          );
          added += 1;
        }
        offset += byteLen;
      }
      if (added > 0) {
        this.ensureDecodeWorkers();
      }
    } catch {
      // Ignore transient error
    } finally {
      this.stridePullInFlight = false;
    }
  }

  private connectStream(): void {
    if (this.disposed || !this.video.stream_url) return;
    const controller = new AbortController();
    this.streamAbort = controller;

    void (async () => {
      try {
        const resp = await fetch(this.video.stream_url, {
          signal: controller.signal,
        });
        if (!resp.ok || !resp.body) {
          throw new Error('stream failed');
        }
        const reader = resp.body.getReader();
        let tail = new Uint8Array(0);

        while (!this.disposed) {
          const { done, value } = await reader.read();
          if (done) break;
          if (!value || value.byteLength === 0) continue;

          // Append incoming bytes to tail
          let buf: Uint8Array;
          if (tail.byteLength === 0) {
            buf = value;
          } else {
            buf = new Uint8Array(tail.byteLength + value.byteLength);
            buf.set(tail, 0);
            buf.set(value, tail.byteLength);
          }

          let offset = 0;
          while (offset + 9 <= buf.byteLength) {
            const dv = new DataView(buf.buffer, buf.byteOffset + offset, 9);
            const frameIdx = dv.getUint32(0, true);
            const byteLen = dv.getUint32(4, true);
            const kind = dv.getUint8(8);
            if (offset + 9 + byteLen > buf.byteLength) {
              break;
            }
            offset += 9;
            if (frameIdx !== HEARTBEAT_FRAME && byteLen > 0) {
              const jpgSlice = buf.subarray(offset, offset + byteLen);
              const copy = jpgSlice.slice();
              const blob = new Blob([copy], { type: 'image/jpeg' });
              if (kind === KIND_DRAG_MAP) {
                this.ingestDragBlob(frameIdx, blob);
              } else {
                if (!this.bitmaps.has(frameIdx) && !this.blobs.has(frameIdx)) {
                  this.putBlob(frameIdx, blob, kind);
                }
              }
            }
            offset += byteLen;
          }

          tail = offset < buf.byteLength ? buf.slice(offset) : new Uint8Array(0);
          this.ensureDecodeWorkers();
        }
      } catch {
        // Reconnect below if not disposed
      } finally {
        if (this.streamAbort === controller) {
          this.streamAbort = null;
        }
        if (!this.disposed) {
          this.reconnectTimer = window.setTimeout(() => {
            this.reconnectTimer = null;
            this.connectStream();
          }, 300);
        }
      }
    })();
  }

  private ingestDragBlob(frameIdx: number, blob: Blob): void {
    if (this.dragFrameSet.has(frameIdx)) return;
    if (this.dragMap.length >= MAX_DRAG_MAP) return;
    this.dragFrameSet.add(frameIdx);
    void createImageBitmap(blob)
      .then((bmp) => {
        if (this.disposed) {
          bmp.close();
          return;
        }
        this.dragMap.push({ frame: frameIdx, bmp });
        this.dragMap.sort((a, b) => a.frame - b.frame);
        this.onFrameArrived?.(frameIdx, bmp, KIND_DRAG_MAP);
      })
      .catch(() => {
        this.dragFrameSet.delete(frameIdx);
      });
  }

  private putBlob(frame: number, blob: Blob, kind: number): void {
    this.blobs.set(frame, blob);
    this.blobKinds.set(frame, kind);
    if (this.blobs.size > MAX_BLOBS + 200) {
      this.evictExcessBlobs();
    }
  }

  private evictExcessBlobs(): void {
    const target = MAX_BLOBS - 200;
    if (this.blobs.size <= target) return;
    const center = this.activeCenter;
    const dir = this.direction;

    // Fast O(N) pass: drop entries strictly behind center beyond 600f
    for (const f of this.blobs.keys()) {
      const signed = (f - center) * dir;
      if (signed < -600) {
        this.blobs.delete(f);
        this.blobKinds.delete(f);
        if (this.blobs.size <= target) return;
      }
    }

    const excess = this.blobs.size - target;
    if (excess <= 0) return;
    const candidates: Array<{ frame: number; score: number }> = [];
    for (const f of this.blobs.keys()) {
      if (f === center) continue;
      const dist = Math.abs(f - center);
      const signed = (f - center) * dir;
      const score = signed >= 0 ? signed * 0.5 : dist + 1000;
      candidates.push({ frame: f, score });
    }
    candidates.sort((a, b) => b.score - a.score);
    for (let i = 0; i < excess && i < candidates.length; i += 1) {
      const k = candidates[i].frame;
      this.blobs.delete(k);
      this.blobKinds.delete(k);
    }
  }

  private putBitmap(frame: number, bmp: ImageBitmap): void {
    const prev = this.bitmaps.get(frame);
    if (prev && prev !== bmp) {
      prev.close();
    }
    this.bitmaps.set(frame, bmp);
    if (this.bitmaps.size > MAX_BITMAPS + 64) {
      this.evictExcessBitmaps();
    }
  }

  private evictExcessBitmaps(): void {
    const target = MAX_BITMAPS - 64;
    if (this.bitmaps.size <= target) return;
    const center = this.activeCenter;
    const dir = this.direction;
    const step = Math.max(this.stride, this.scrubStep);

    for (const [f, bmp] of this.bitmaps) {
      const signed = (f - center) * dir;
      if (signed < -Math.max(120, step * 12)) {
        bmp.close();
        this.bitmaps.delete(f);
        if (this.bitmaps.size <= target) return;
      }
    }

    const excess = this.bitmaps.size - target;
    if (excess <= 0) return;
    const candidates: Array<{ frame: number; score: number }> = [];
    for (const f of this.bitmaps.keys()) {
      const signed = (f - center) * dir;
      const score =
        signed >= 0 && signed <= step * 140
          ? signed * 0.25
          : Math.abs(f - center) + 500;
      candidates.push({ frame: f, score });
    }
    candidates.sort((a, b) => b.score - a.score);
    for (let i = 0; i < excess && i < candidates.length; i += 1) {
      const k = candidates[i].frame;
      if (k === center) continue;
      this.bitmaps.get(k)?.close();
      this.bitmaps.delete(k);
    }
  }

  private pickNextDecodeTarget(): {
    frame: number;
    blob: Blob;
    kind: number;
  } | null {
    const total = Math.max(1, this.video.total_frames);
    const center = this.activeCenter;
    const dir = this.direction;
    const effectiveStep = Math.max(this.stride, this.scrubStep);

    const check = (
      f: number
    ): { frame: number; blob: Blob; kind: number } | null => {
      if (f < 0 || f >= total) return null;
      if (this.bitmaps.has(f) || this.decodingFrames.has(f)) return null;
      const blob = this.blobs.get(f);
      if (!blob) return null;
      return { frame: f, blob, kind: this.blobKinds.get(f) ?? 0 };
    };

    // 1. Exact current frame
    const exact = check(center);
    if (exact) return exact;

    // When stepping 1f-by-1f (stride === 1), decode immediate 1f neighbors first
    if (this.stride === 1) {
      for (let d = 1; d <= 60; d += 1) {
        const hit = check(center + dir * d);
        if (hit) return hit;
      }
      for (let d = 1; d <= 15; d += 1) {
        const hit = check(center - dir * d);
        if (hit) return hit;
      }
    }

    // 2. Nearest scrub-aligned frames ahead
    const aligned = Math.floor(center / this.scrubStep) * this.scrubStep;
    for (let k = 0; k <= 120; k += 1) {
      const hit = check(aligned + dir * effectiveStep * k);
      if (hit) return hit;
    }

    // 3. Reverse scrub frames
    for (let k = 1; k <= 16; k += 1) {
      const hit = check(aligned - dir * effectiveStep * k);
      if (hit) return hit;
    }

    // 4. Dense 1f neighborhood around center (for non-stride=1 fallback)
    for (let d = 1; d <= 30; d += 1) {
      const hit = check(center + dir * d);
      if (hit) return hit;
    }
    for (let d = 1; d <= 15; d += 1) {
      const hit = check(center - dir * d);
      if (hit) return hit;
    }

    return null;
  }

  private ensureDecodeWorkers(): void {
    while (
      !this.disposed &&
      this.activeDecodeWorkers < DECODE_CONCURRENCY
    ) {
      const cand = this.pickNextDecodeTarget();
      if (!cand) break;
      this.activeDecodeWorkers += 1;
      void this.runDecodeWorker(cand);
    }
  }

  private async runDecodeWorker(initial: {
    frame: number;
    blob: Blob;
    kind: number;
  }): Promise<void> {
    let current: { frame: number; blob: Blob; kind: number } | null = initial;
    try {
      while (!this.disposed && current) {
        const { frame, blob, kind } = current;
        this.decodingFrames.add(frame);
        try {
          const bmp = await createImageBitmap(blob);
          if (this.disposed) {
            bmp.close();
            break;
          }
          this.putBitmap(frame, bmp);
          if (Math.abs(frame - this.activeCenter) <= 240) {
            this.onFrameArrived?.(frame, bmp, kind);
          }
        } catch {
          // Ignore single-frame decode error
        } finally {
          this.decodingFrames.delete(frame);
        }

        current = this.pickNextDecodeTarget();
      }
    } finally {
      this.activeDecodeWorkers = Math.max(0, this.activeDecodeWorkers - 1);
    }
  }

  private scheduleServerPrefetch(): void {
    if (this.disposed) return;
    const now = performance.now();
    const moved = Math.abs(this.activeCenter - this.lastPrefetchCenter);
    const dirChanged = this.direction !== this.lastPrefetchDir;
    if (!dirChanged && moved < 20) return;

    const elapsed = now - this.lastPrefetchAt;
    if (elapsed >= PREFETCH_THROTTLE_MS) {
      this.sendServerPrefetch(false);
      return;
    }
    if (this.prefetchTimer === null) {
      this.prefetchTimer = window.setTimeout(() => {
        this.prefetchTimer = null;
        if (!this.disposed) this.sendServerPrefetch(false);
      }, PREFETCH_THROTTLE_MS - elapsed);
    }
  }

  private sendServerPrefetch(isDragging: boolean): void {
    if (this.disposed) return;
    this.lastPrefetchAt = performance.now();
    this.lastPrefetchCenter = this.activeCenter;
    this.lastPrefetchDir = this.direction;

    const url = `${this.video.prefetch_url_template.replace(
      '{center}',
      String(this.activeCenter)
    )}&dir=${this.direction}&stride=${this.stride}&dragging=${isDragging ? 1 : 0}`;
    void fetch(url).catch(() => undefined);
  }

  private scheduleStatsPoll(delayMs: number): void {
    if (this.disposed || this.statsTimer !== null || !this.onStatsChange) return;
    this.statsTimer = window.setTimeout(() => {
      this.statsTimer = null;
      void this.pollStats();
    }, delayMs);
  }

  private async pollStats(): Promise<void> {
    if (this.disposed || !this.onStatsChange || !this.video.stats_url_template) {
      return;
    }
    try {
      const resp = await fetch(this.video.stats_url_template);
      if (resp.ok && !this.disposed) {
        const data = (await resp.json()) as {
          scrub_count?: number;
          scrub_total?: number;
          scrub_step?: number;
          fine_count?: number;
          drag_count?: number;
          total_frames?: number;
          ram_bytes?: number;
          hw_accel?: string;
          cached_ranges?: Array<[number, number]>;
        };
        const stats: CacheStats = {
          scrubCount: data.scrub_count ?? 0,
          scrubTotal: data.scrub_total ?? 1,
          scrubStep: data.scrub_step ?? this.scrubStep,
          fineCount: data.fine_count ?? 0,
          dragCount: data.drag_count ?? this.dragMap.length,
          totalFrames: data.total_frames ?? Math.max(1, this.video.total_frames),
          ramBytes: data.ram_bytes ?? 0,
          hwAccel: data.hw_accel ?? '',
          cachedRanges: Array.isArray(data.cached_ranges)
            ? data.cached_ranges
            : [],
        };
        this.onStatsChange(stats);

        if (stats.scrubCount >= stats.scrubTotal) {
          return;
        }
      }
    } catch {
      // Ignore transient error
    }
    this.scheduleStatsPoll(STATS_POLL_MS);
  }

  dispose(): void {
    this.disposed = true;
    this.streamAbort?.abort();
    this.streamAbort = null;
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.prefetchTimer !== null) {
      window.clearTimeout(this.prefetchTimer);
      this.prefetchTimer = null;
    }
    if (this.dragPrefetchTimer !== null) {
      window.clearTimeout(this.dragPrefetchTimer);
      this.dragPrefetchTimer = null;
    }
    this.cancelFineFocus();
    if (this.statsTimer !== null) {
      window.clearTimeout(this.statsTimer);
      this.statsTimer = null;
    }
    for (const bmp of this.bitmaps.values()) {
      bmp.close();
    }
    this.bitmaps.clear();
    for (const entry of this.dragMap) {
      entry.bmp.close();
    }
    this.dragMap = [];
    this.dragFrameSet.clear();
    this.blobs.clear();
    this.blobKinds.clear();
    this.decodingFrames.clear();
  }
}
