import { PreviewQuality, VideoInfo } from '../types/video';

interface BufferConfig {
  windowSize: number;
  blobKeepMargin: number;
  bitmapDecodeRadius: number;
  bitmapBackRadius: number;
  bitmapKeepRadius: number;
  batchSize: number;
  pullIntervalMs: number;
  maintenanceIntervalMs: number;
  prefetchTriggerDist: number;
  batchAbortDist: number;
}

function getBufferConfig(
  video: VideoInfo,
  quality: PreviewQuality
): BufferConfig {
  if (quality === 'original') {
    const isUltraHD = video.width * video.height > 2_500_000;
    return {
      windowSize: 240,
      blobKeepMargin: 40,
      bitmapDecodeRadius: isUltraHD ? 12 : 28,
      bitmapBackRadius: isUltraHD ? 6 : 12,
      bitmapKeepRadius: isUltraHD ? 20 : 45,
      batchSize: 40,
      pullIntervalMs: 120,
      maintenanceIntervalMs: 180,
      prefetchTriggerDist: 15,
      batchAbortDist: 60,
    };
  }
  return {
    windowSize: 10500,
    blobKeepMargin: 600,
    bitmapDecodeRadius: 250,
    bitmapBackRadius: 80,
    bitmapKeepRadius: 350,
    batchSize: 1000,
    pullIntervalMs: 150,
    maintenanceIntervalMs: 250,
    prefetchTriggerDist: 40,
    batchAbortDist: 120,
  };
}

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
  private readonly quality: PreviewQuality;
  private readonly cfg: BufferConfig;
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
    quality: PreviewQuality = 'fast',
    onStatsChange?: (cachedCount: number, targetCount: number) => void
  ) {
    this.video = video;
    this.quality = quality;
    this.cfg = getBufferConfig(video, quality);
    this.onStatsChange = onStatsChange;
  }

  getTargetWindowSize(): number {
    return Math.min(Math.max(1, this.video.total_frames), this.cfg.windowSize);
  }

  getBitmapSync(frame: number): ImageBitmap | null {
    return this.bitmaps.get(frame) ?? null;
  }

  pauseBackgroundPull(): void {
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
  }

  /** Close all decoded GPU ImageBitmaps while preserving compressed JPEG blobs. */
  releaseBitmaps(): void {
    for (const bmp of this.bitmaps.values()) {
      bmp.close();
    }
    this.bitmaps.clear();
  }

  /** Free both GPU ImageBitmaps and compressed RAM blobs, plus tell backend to clear. */
  releaseMemory(): void {
    this.pauseBackgroundPull();
    this.releaseBitmaps();
    this.blobs.clear();
    this.pendingFrames.clear();
    this.lastPrefetchCenter = -10000;
    this.lastEmittedCached = -1;
    this.onStatsChange?.(0, this.getTargetWindowSize());
    if (this.video.release_url_template) {
      const url = this.video.release_url_template.replace(
        '{quality}',
        this.quality
      );
      void fetch(url).catch(() => undefined);
    }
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
          )}&quality=${this.quality}`;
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
    if (elapsed >= this.cfg.maintenanceIntervalMs) {
      this.runMaintenance();
      return;
    }
    if (this.maintenanceTimer === null) {
      this.maintenanceTimer = window.setTimeout(() => {
        this.maintenanceTimer = null;
        if (!this.disposed) this.runMaintenance();
      }, this.cfg.maintenanceIntervalMs - elapsed);
    }
  }

  private runMaintenance(): void {
    if (this.disposed) return;
    this.lastMaintenanceAt = performance.now();
    const center = this.activeCenter;

    this.evictFar(center);

    const dist = Math.abs(center - this.lastPrefetchCenter);
    if (dist >= this.cfg.prefetchTriggerDist) {
      this.lastPrefetchCenter = center;
      const prefetchUrl = `${this.video.prefetch_url_template.replace(
        '{center}',
        String(center)
      )}&quality=${this.quality}`;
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
    const [lo, hi] = computeFrameWindow(centerFrame, total, this.cfg.windowSize);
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
    const [lo, hi] = computeFrameWindow(centerFrame, total, this.cfg.windowSize);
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
      (now - this.lastStatsEmitAt < 200 || cached === this.lastEmittedCached)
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
      }, this.cfg.pullIntervalMs);
    } else {
      this.emitStats(true);
    }
  }

  private async pullMissingBatches(centerFrame: number): Promise<void> {
    if (this.disposed || this.batchRunning) return;
    this.batchRunning = true;

    try {
      const total = Math.max(1, this.video.total_frames);
      const [winLo, winHi] = computeFrameWindow(
        centerFrame,
        total,
        this.cfg.windowSize
      );

      const [nearLo, nearHi] = computeFrameWindow(
        centerFrame,
        total,
        this.cfg.batchSize
      );
      const windows: Array<[number, number]> = [[nearLo, nearHi]];

      for (let s = nearHi + 1; s <= winHi; s += this.cfg.batchSize) {
        windows.push([s, Math.min(winHi, s + this.cfg.batchSize - 1)]);
      }
      for (let e = nearLo - 1; e >= winLo; e -= this.cfg.batchSize) {
        windows.push([Math.max(winLo, e - this.cfg.batchSize + 1), e]);
      }

      for (const [start, end] of windows) {
        if (this.disposed) break;
        if (Math.abs(this.activeCenter - centerFrame) > this.cfg.batchAbortDist) {
          break;
        }

        let missingCount = 0;
        for (let f = start; f <= end; f += 1) {
          if (!this.blobs.has(f)) {
            missingCount += 1;
          }
        }
        if (missingCount === 0) continue;

        const count = end - start + 1;
        const url = `${this.video.batch_url_template
          .replace('{start}', String(start))
          .replace('{count}', String(count))}&quality=${this.quality}`;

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

    for (let d = 0; d <= this.cfg.bitmapDecodeRadius; d += 1) {
      const f = center + dir * d;
      if (f < 0 || f >= total) continue;
      if (this.bitmaps.has(f)) continue;
      const blob = this.blobs.get(f);
      if (blob) return { frame: f, blob };
    }
    for (let d = 1; d <= this.cfg.bitmapBackRadius; d += 1) {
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
      if (Math.abs(f - centerFrame) > this.cfg.bitmapKeepRadius) {
        bmp.close();
        this.bitmaps.delete(f);
      }
    }
    const maxBitmaps = this.cfg.bitmapKeepRadius * 2 + 20;
    const dropBitmaps = this.bitmaps.size - maxBitmaps;
    if (dropBitmaps > 0) {
      const sorted = Array.from(this.bitmaps.keys()).sort(
        (a, b) => Math.abs(b - centerFrame) - Math.abs(a - centerFrame)
      );
      for (let i = 0; i < dropBitmaps; i += 1) {
        const k = sorted[i];
        this.bitmaps.get(k)?.close();
        this.bitmaps.delete(k);
      }
    }

    const total = Math.max(1, this.video.total_frames);
    const [winLo, winHi] = computeFrameWindow(
      centerFrame,
      total,
      this.cfg.windowSize
    );
    const keepLo = winLo - this.cfg.blobKeepMargin;
    const keepHi = winHi + this.cfg.blobKeepMargin;
    for (const f of this.blobs.keys()) {
      if (f < keepLo || f > keepHi) {
        this.blobs.delete(f);
      }
    }
    const maxBlobs = this.cfg.windowSize + this.cfg.blobKeepMargin * 2;
    const dropBlobs = this.blobs.size - maxBlobs;
    if (dropBlobs > 0) {
      const sorted = Array.from(this.blobs.keys()).sort(
        (a, b) => Math.abs(b - centerFrame) - Math.abs(a - centerFrame)
      );
      for (let i = 0; i < dropBlobs; i += 1) {
        this.blobs.delete(sorted[i]);
      }
    }
  }

  dispose(): void {
    this.disposed = true;
    this.pauseBackgroundPull();
    for (const bmp of this.bitmaps.values()) {
      bmp.close();
    }
    this.bitmaps.clear();
    this.blobs.clear();
    this.pendingFrames.clear();
  }
}
