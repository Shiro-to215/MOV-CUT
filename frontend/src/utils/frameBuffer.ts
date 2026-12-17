import { VideoInfo } from '../types/video';

const WINDOW_SIZE = 10500;
const BLOB_KEEP_MARGIN = 600;
const BITMAP_DECODE_RADIUS = 250;
const BITMAP_BACK_RADIUS = 80;
const BITMAP_KEEP_RADIUS = 350;
const BATCH_SIZE = 1000;
const PULL_INTERVAL_MS = 150;
const MAINTENANCE_INTERVAL_MS = 250;

export function computeFrameWindow(
  center: number,
  total: number,
  size: number
): [number, number] {
  if (total <= 0 || size <= 0) return [0, 0];
  const width = Math.min(total, size);
  const half = Math.floor(width / 2);
  let lo = center - half;
  let hi = lo + width - 1;
  if (lo < 0) {
    lo = 0;
    hi = width - 1;
  } else if (hi >= total) {
    hi = total - 1;
    lo = Math.max(0, total - width);
  }
  return [lo, hi];
}

function createZeroClampYield(): () => Promise<void> {
  if (typeof MessageChannel === 'undefined') {
    return () => new Promise<void>((r) => window.setTimeout(r, 0));
  }
  const channel = new MessageChannel();
  let resolver: (() => void) | null = null;
  channel.port1.onmessage = () => {
    const fn = resolver;
    resolver = null;
    fn?.();
  };
  return () =>
    new Promise<void>((resolve) => {
      resolver = resolve;
      channel.port2.postMessage(undefined);
    });
}

export class FastFrameBuffer {
  private readonly video: VideoInfo;
  private readonly onStatsChange?: (
    cachedCount: number,
    targetCount: number
  ) => void;
  private readonly blobs = new Map<number, Blob>();
  private readonly bitmaps = new Map<number, ImageBitmap>();
  private readonly pendingFrames = new Map<
    number,
    Promise<ImageBitmap | null>
  >();
  private readonly yieldToEventLoop = createZeroClampYield();
  private coldFetchController: AbortController | null = null;
  private disposed = false;
  private lastPrefetchCenter = -10000;
  private activeCenter = 0;
  private direction = 1;
  private pullTimer: number | null = null;
  private maintenanceTimer: number | null = null;
  private lastMaintenanceAt = 0;
  private batchRunning = false;
  private decodeRunning = false;
  private urgentDecodeCount = 0;
  private lastStatsEmitAt = 0;
  private lastEmittedCached = -1;

  constructor(
    video: VideoInfo,
    onStatsChange?: (cachedCount: number, targetCount: number) => void
  ) {
    this.video = video;
    this.onStatsChange = onStatsChange;
  }

  getBitmapSync(frame: number): ImageBitmap | null {
    return this.bitmaps.get(frame) ?? null;
  }

  ensureFrame(
    frame: number,
    onReady: (frame: number, bmp: ImageBitmap) => void
  ): void {
    if (this.disposed) return;

    const existingBmp = this.bitmaps.get(frame);
    if (existingBmp) {
      onReady(frame, existingBmp);
      return;
    }

    const existingPromise = this.pendingFrames.get(frame);
    if (existingPromise) {
      existingPromise.then((bmp) => {
        if (!this.disposed && bmp) onReady(frame, bmp);
      });
      return;
    }

    const promise = (async (): Promise<ImageBitmap | null> => {
      let incrementedUrgent = false;
      try {
        let blob = this.blobs.get(frame);
        if (!blob) {
          this.coldFetchController?.abort();
          const controller = new AbortController();
          this.coldFetchController = controller;

          const url = `${this.video.frame_url_template.replace(
            '{frame}',
            String(frame)
          )}&max_dim=256`;
          const resp = await fetch(url, { signal: controller.signal });
          if (!resp.ok || this.disposed) return null;
          blob = await resp.blob();
          if (this.disposed) return null;
          this.blobs.set(frame, blob);
          this.emitStats(false);
        }

        this.urgentDecodeCount += 1;
        incrementedUrgent = true;
        const bmp = await createImageBitmap(blob);
        if (this.disposed) {
          bmp.close();
          return null;
        }
        const prev = this.bitmaps.get(frame);
        if (prev && prev !== bmp) prev.close();
        this.bitmaps.set(frame, bmp);
        return bmp;
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') {
          return null;
        }
        return null;
      } finally {
        if (incrementedUrgent) {
          this.urgentDecodeCount = Math.max(0, this.urgentDecodeCount - 1);
        }
        this.pendingFrames.delete(frame);
      }
    })();

    this.pendingFrames.set(frame, promise);
    promise.then((bmp) => {
      if (!this.disposed && bmp) {
        onReady(frame, bmp);
      }
    });
  }

  /** Strictly O(1) per frame step so key-repeat never stalls the main thread. */
  prefetchAround(centerFrame: number): void {
    if (this.disposed) return;

    if (centerFrame !== this.activeCenter) {
      this.direction = centerFrame > this.activeCenter ? 1 : -1;
      this.activeCenter = centerFrame;
    }

    if (!this.decodeRunning) {
      void this.runBackgroundBitmapDecoder();
    }

    this.scheduleMaintenance();
  }

  private scheduleMaintenance(): void {
    if (this.disposed) return;
    const elapsed = performance.now() - this.lastMaintenanceAt;
    if (elapsed >= MAINTENANCE_INTERVAL_MS) {
      this.runMaintenance();
      return;
    }
    if (this.maintenanceTimer === null) {
      this.maintenanceTimer = window.setTimeout(() => {
        this.maintenanceTimer = null;
        if (!this.disposed) this.runMaintenance();
      }, MAINTENANCE_INTERVAL_MS - elapsed);
    }
  }

  private runMaintenance(): void {
    if (this.disposed) return;
    this.lastMaintenanceAt = performance.now();
    const center = this.activeCenter;

    this.evictFar(center);

    const dist = Math.abs(center - this.lastPrefetchCenter);
    if (dist >= 40) {
      this.lastPrefetchCenter = center;
      const prefetchUrl = this.video.prefetch_url_template.replace(
        '{center}',
        String(center)
      );
      void fetch(prefetchUrl).catch(() => undefined);
    }

    if (!this.hasFullWindowCached(center)) {
      this.ensurePullLoopRunning();
    } else {
      this.emitStats(true);
    }
  }

  private hasFullWindowCached(centerFrame: number): boolean {
    const total = Math.max(1, this.video.total_frames);
    const [lo, hi] = computeFrameWindow(centerFrame, total, WINDOW_SIZE);
    for (let f = lo; f <= hi; f += 1) {
      if (!this.blobs.has(f)) return false;
    }
    return true;
  }

  private countWindowCached(centerFrame: number): {
    cached: number;
    target: number;
  } {
    const total = Math.max(1, this.video.total_frames);
    const [lo, hi] = computeFrameWindow(centerFrame, total, WINDOW_SIZE);
    let cached = 0;
    for (let f = lo; f <= hi; f += 1) {
      if (this.blobs.has(f)) cached += 1;
    }
    return { cached, target: hi - lo + 1 };
  }

  private emitStats(force: boolean): void {
    if (!this.onStatsChange || this.disposed) return;
    const now = performance.now();
    const { cached, target } = this.countWindowCached(this.activeCenter);
    if (
      !force &&
      cached < target &&
      (now - this.lastStatsEmitAt < 250 || cached === this.lastEmittedCached)
    ) {
      return;
    }
    if (force && cached === this.lastEmittedCached) return;
    this.lastStatsEmitAt = now;
    this.lastEmittedCached = cached;
    this.onStatsChange(cached, target);
  }

  private ensurePullLoopRunning(): void {
    if (this.disposed || this.pullTimer !== null) return;
    void this.pullStep();
  }

  private async pullStep(): Promise<void> {
    if (this.disposed) return;
    this.pullTimer = null;

    await this.pullMissingBatches(this.activeCenter);
    if (this.disposed) return;

    if (!this.hasFullWindowCached(this.activeCenter)) {
      this.pullTimer = window.setTimeout(() => {
        void this.pullStep();
      }, PULL_INTERVAL_MS);
    } else {
      this.emitStats(true);
    }
  }

  private async pullMissingBatches(centerFrame: number): Promise<void> {
    if (this.disposed || this.batchRunning) return;
    this.batchRunning = true;

    try {
      const total = Math.max(1, this.video.total_frames);
      const [winLo, winHi] = computeFrameWindow(centerFrame, total, WINDOW_SIZE);

      const [nearLo, nearHi] = computeFrameWindow(
        centerFrame,
        total,
        BATCH_SIZE
      );
      const windows: Array<[number, number]> = [[nearLo, nearHi]];

      for (let s = nearHi + 1; s <= winHi; s += BATCH_SIZE) {
        windows.push([s, Math.min(winHi, s + BATCH_SIZE - 1)]);
      }
      for (let e = nearLo - 1; e >= winLo; e -= BATCH_SIZE) {
        windows.push([Math.max(winLo, e - BATCH_SIZE + 1), e]);
      }

      for (const [start, end] of windows) {
        if (this.disposed) break;
        if (Math.abs(this.activeCenter - centerFrame) > 120) break;

        let missingCount = 0;
        for (let f = start; f <= end; f += 1) {
          if (!this.blobs.has(f)) {
            missingCount += 1;
          }
        }
        if (missingCount === 0) continue;

        const count = end - start + 1;
        const url = this.video.batch_url_template
          .replace('{start}', String(start))
          .replace('{count}', String(count));

        const resp = await fetch(url);
        if (!resp.ok || this.disposed) continue;
        const buf = await resp.arrayBuffer();
        if (this.disposed || buf.byteLength < 4) continue;

        const added = this.unpackBinaryBatch(buf);
        if (added > 0) {
          this.emitStats(false);
          if (!this.decodeRunning) {
            void this.runBackgroundBitmapDecoder();
          }
        }
      }
    } catch {
      // Ignore transient network errors during rapid scrubbing
    } finally {
      this.batchRunning = false;
    }
  }

  private unpackBinaryBatch(buf: ArrayBuffer): number {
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

      if (!this.blobs.has(frameIdx)) {
        const chunkView = new Uint8Array(buf, offset, byteLen);
        this.blobs.set(frameIdx, new Blob([chunkView], { type: 'image/jpeg' }));
        added += 1;
      }
      offset += byteLen;
    }
    return added;
  }

  private findNextBitmapCandidate(): { frame: number; blob: Blob } | null {
    const total = Math.max(1, this.video.total_frames);
    const center = this.activeCenter;
    const dir = this.direction;

    for (let d = 0; d <= BITMAP_DECODE_RADIUS; d += 1) {
      const f = center + dir * d;
      if (f < 0 || f >= total) continue;
      if (this.bitmaps.has(f)) continue;
      const blob = this.blobs.get(f);
      if (blob) return { frame: f, blob };
    }
    for (let d = 1; d <= BITMAP_BACK_RADIUS; d += 1) {
      const f = center - dir * d;
      if (f < 0 || f >= total) continue;
      if (this.bitmaps.has(f)) continue;
      const blob = this.blobs.get(f);
      if (blob) return { frame: f, blob };
    }
    return null;
  }

  private async runBackgroundBitmapDecoder(): Promise<void> {
    if (this.disposed || this.decodeRunning) return;
    this.decodeRunning = true;
    let stepCount = 0;

    try {
      while (!this.disposed) {
        if (this.urgentDecodeCount > 0) {
          await new Promise<void>((r) => window.setTimeout(r, 4));
          continue;
        }

        const candidate = this.findNextBitmapCandidate();
        if (!candidate) break;

        try {
          const bmp = await createImageBitmap(candidate.blob);
          if (this.disposed) {
            bmp.close();
            break;
          }
          const prev = this.bitmaps.get(candidate.frame);
          if (prev && prev !== bmp) prev.close();
          this.bitmaps.set(candidate.frame, bmp);
        } catch {
          // Ignore single-frame decode failure
        }

        stepCount += 1;
        if (stepCount % 8 === 0) {
          await this.yieldToEventLoop();
        }
      }
    } finally {
      this.decodeRunning = false;
    }
  }

  private evictFar(centerFrame: number): void {
    for (const [f, bmp] of this.bitmaps) {
      if (Math.abs(f - centerFrame) > BITMAP_KEEP_RADIUS) {
        bmp.close();
        this.bitmaps.delete(f);
      }
    }

    const total = Math.max(1, this.video.total_frames);
    const [winLo, winHi] = computeFrameWindow(centerFrame, total, WINDOW_SIZE);
    const keepLo = winLo - BLOB_KEEP_MARGIN;
    const keepHi = winHi + BLOB_KEEP_MARGIN;
    for (const f of this.blobs.keys()) {
      if (f < keepLo || f > keepHi) {
        this.blobs.delete(f);
      }
    }
  }

  dispose(): void {
    this.disposed = true;
    this.coldFetchController?.abort();
    this.coldFetchController = null;
    if (this.pullTimer !== null) {
      window.clearTimeout(this.pullTimer);
      this.pullTimer = null;
    }
    if (this.maintenanceTimer !== null) {
      window.clearTimeout(this.maintenanceTimer);
      this.maintenanceTimer = null;
    }
    for (const bmp of this.bitmaps.values()) {
      bmp.close();
    }
    this.bitmaps.clear();
    this.blobs.clear();
    this.pendingFrames.clear();
  }
}
