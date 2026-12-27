import { CacheStats, PreviewQuality, VideoInfo } from '../types/video';

interface BufferConfig {
  maxBitmaps: number;
  maxBlobs: number;
  strideAheadSteps: number;
  strideBackSteps: number;
  strideBatchCount: number;
  denseRadius: number;
  denseBackRadius: number;
  decodeConcurrency: number;
  prefetchThrottleMs: number;
  pullRetryMs: number;
  statsPollMs: number;
}

function getBufferConfig(
  video: VideoInfo,
  quality: PreviewQuality
): BufferConfig {
  if (quality === 'original') {
    const isUltraHD = video.width * video.height > 2_500_000;
    return {
      maxBitmaps: isUltraHD ? 24 : 56,
      maxBlobs: isUltraHD ? 48 : 96,
      strideAheadSteps: isUltraHD ? 8 : 16,
      strideBackSteps: 4,
      strideBatchCount: 24,
      denseRadius: isUltraHD ? 8 : 20,
      denseBackRadius: isUltraHD ? 4 : 8,
      decodeConcurrency: 2,
      prefetchThrottleMs: 140,
      pullRetryMs: 180,
      statsPollMs: 800,
    };
  }
  return {
    maxBitmaps: 360,
    maxBlobs: 2000,
    strideAheadSteps: 110,
    strideBackSteps: 10,
    strideBatchCount: 96,
    denseRadius: 36,
    denseBackRadius: 12,
    decodeConcurrency: 4,
    prefetchThrottleMs: 80,
    pullRetryMs: 50,
    statsPollMs: 1000,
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

interface SparseEntry {
  frame: number;
  bmp: ImageBitmap;
}

export class FastFrameBuffer {
  private readonly video: VideoInfo;
  private readonly quality: PreviewQuality;
  private readonly cfg: BufferConfig;
  private readonly onStatsChange?: (stats: CacheStats) => void;
  private readonly onSparseUpdate?: () => void;

  private readonly blobs = new Map<number, Blob>();
  private readonly bitmaps = new Map<number, ImageBitmap>();
  private readonly decodingFrames = new Set<number>();
  private readonly pendingFrames = new Map<number, Promise<ImageBitmap | null>>();

  // Full-timeline sparse & live keyframe map (fast mode only)
  private sparseFrames: SparseEntry[] = [];
  private readonly sparseFrameSet = new Set<number>();
  private sparsePollCount = 0;
  private sparseDone = false;
  private sparseTimer: number | null = null;
  private keyframePullRunning = false;
  private keyframeTimer: number | null = null;
  private lastKeyframePullAt = 0;
  private kfSettlePollsRemaining = 0;

  private coldFetchController: AbortController | null = null;
  private coldInFlight = false;
  private queuedColdRequest: {
    frame: number;
    onReady: (frame: number, bmp: ImageBitmap) => void;
  } | null = null;
  private strideAbortController: AbortController | null = null;
  private disposed = false;

  private activeCenter = 0;
  private direction = 1;
  private stride = 1;

  private lastPrefetchCenter = -10000;
  private lastPrefetchDir = 0;
  private lastPrefetchAt = 0;
  private prefetchTimer: number | null = null;
  private dragPrefetchTimer: number | null = null;

  private stridePullRunning = false;
  private pullRetryTimer: number | null = null;
  private currentRetryDelayMs = 50;
  private readonly recentHoleAt = new Map<number, number>();
  private activeDecodeWorkers = 0;
  private urgentDecodeCount = 0;

  private statsTimer: number | null = null;
  private lastStats: CacheStats;

  constructor(
    video: VideoInfo,
    quality: PreviewQuality = 'fast',
    onStatsChange?: (stats: CacheStats) => void,
    onSparseUpdate?: () => void
  ) {
    this.video = video;
    this.quality = quality;
    this.cfg = getBufferConfig(video, quality);
    this.onStatsChange = onStatsChange;
    this.onSparseUpdate = onSparseUpdate;
    this.sparseDone = quality !== 'fast';
    this.lastStats = {
      cachedCount: 0,
      totalFrames: Math.max(1, video.total_frames),
      sparseCount: 0,
      sparseDone: this.sparseDone,
      diskBytes: 0,
      hwAccel: '',
    };

    if (quality === 'fast' && video.keyframes_url_template) {
      this.kfSettlePollsRemaining = 12;
      this.scheduleKeyframePull();
    }
    if (quality === 'fast' && video.sparse_url) {
      this.scheduleSparsePoll(600);
    }
    if (video.stats_url_template && onStatsChange) {
      this.scheduleStatsPoll(250);
    }
  }

  getActiveStride(): number {
    return this.stride;
  }

  getDirection(): number {
    return this.direction;
  }

  getBitmapSync(frame: number): ImageBitmap | null {
    return this.bitmaps.get(frame) ?? null;
  }

  getNearestBitmapSync(
    targetFrame: number,
    direction?: number
  ): { frame: number; bmp: ImageBitmap; isSparse: boolean } | null {
    const exact = this.bitmaps.get(targetFrame);
    if (exact) {
      return { frame: targetFrame, bmp: exact, isSparse: false };
    }

    const useDir = direction === 1 || direction === -1 ? direction : 0;

    let bestBehindFrame = -1;
    let bestBehindDist = Number.POSITIVE_INFINITY;
    let bestBehindBmp: ImageBitmap | null = null;
    let bestBehindIsSparse = false;

    let bestAnyFrame = -1;
    let bestAnyDist = Number.POSITIVE_INFINITY;
    let bestAnyBmp: ImageBitmap | null = null;
    let bestAnyIsSparse = false;

    const consider = (f: number, bmp: ImageBitmap, isSparse: boolean) => {
      const d = Math.abs(f - targetFrame);
      if (d < bestAnyDist) {
        bestAnyDist = d;
        bestAnyFrame = f;
        bestAnyBmp = bmp;
        bestAnyIsSparse = isSparse;
      }
      if (useDir !== 0 && (f - targetFrame) * useDir <= 0) {
        if (d < bestBehindDist) {
          bestBehindDist = d;
          bestBehindFrame = f;
          bestBehindBmp = bmp;
          bestBehindIsSparse = isSparse;
        }
      }
    };

    for (const [f, bmp] of this.bitmaps) {
      consider(f, bmp, false);
    }

    const arr = this.sparseFrames;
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
      consider(arr[lo].frame, arr[lo].bmp, true);
      if (lo > 0) {
        consider(arr[lo - 1].frame, arr[lo - 1].bmp, true);
      }
      if (lo + 1 < arr.length) {
        consider(arr[lo + 1].frame, arr[lo + 1].bmp, true);
      }
    }

    // Never jump into the future when direction is known (prevents snap-back jolt!)
    if (useDir !== 0 && bestBehindBmp) {
      return {
        frame: bestBehindFrame,
        bmp: bestBehindBmp,
        isSparse: bestBehindIsSparse,
      };
    }
    if (bestAnyBmp) {
      return {
        frame: bestAnyFrame,
        bmp: bestAnyBmp,
        isSparse: bestAnyIsSparse,
      };
    }
    return null;
  }

  pauseBackgroundPull(): void {
    this.coldFetchController?.abort();
    this.coldFetchController = null;
    this.coldInFlight = false;
    this.queuedColdRequest = null;
    this.strideAbortController?.abort();
    this.strideAbortController = null;
    if (this.pullRetryTimer !== null) {
      window.clearTimeout(this.pullRetryTimer);
      this.pullRetryTimer = null;
    }
    if (this.keyframeTimer !== null) {
      window.clearTimeout(this.keyframeTimer);
      this.keyframeTimer = null;
    }
    if (this.prefetchTimer !== null) {
      window.clearTimeout(this.prefetchTimer);
      this.prefetchTimer = null;
    }
    if (this.dragPrefetchTimer !== null) {
      window.clearTimeout(this.dragPrefetchTimer);
      this.dragPrefetchTimer = null;
    }
    if (this.statsTimer !== null) {
      window.clearTimeout(this.statsTimer);
      this.statsTimer = null;
    }
  }

  releaseBitmaps(): void {
    for (const bmp of this.bitmaps.values()) {
      bmp.close();
    }
    this.bitmaps.clear();
  }

  releaseMemory(): void {
    this.pauseBackgroundPull();
    this.releaseBitmaps();
    this.blobs.clear();
    this.pendingFrames.clear();
    this.decodingFrames.clear();
    this.recentHoleAt.clear();
    this.lastPrefetchCenter = -10000;
    this.lastPrefetchDir = 0;
    this.lastStats = {
      ...this.lastStats,
      cachedCount: 0,
      diskBytes: 0,
    };
    this.onStatsChange?.(this.lastStats);
    if (this.video.release_url_template) {
      const url = this.video.release_url_template.replace(
        '{quality}',
        this.quality
      );
      void fetch(url).catch(() => undefined);
    }
  }

  /** Strictly O(1) per frame step so key-repeat never stalls the main thread. */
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
    } else if (isDragging || centerFrame !== prevCenter) {
      // Timeline drag / direct seek: never learn random drag jumps as stride,
      // and never wipe stride on a redundant same-frame call.
      this.stride = 1;
      if (centerFrame !== prevCenter) {
        this.direction = centerFrame > prevCenter ? 1 : -1;
      }
    }

    const strideChanged = this.stride !== prevStride;
    this.activeCenter = centerFrame;
    this.currentRetryDelayMs = this.cfg.pullRetryMs;

    // Abort stale stride pull if user jumped far, flipped direction, or changed stride
    if (
      this.strideAbortController &&
      (this.direction !== prevDir ||
        strideChanged ||
        Math.abs(centerFrame - prevCenter) > 400)
    ) {
      this.strideAbortController.abort();
      this.strideAbortController = null;
    }

    // Wake parallel GPU decoder immediately
    this.ensureDecodeWorkers();

    // Check if stride prefetch is needed
    if (this.needsStridePull()) {
      void this.pullStrideAhead();
    }

    // During active mouse drag, avoid spawning/killing backend ffmpeg/CUDA
    // every 80ms; fire cleanly if the user pauses mid-drag for 120ms or releases.
    if (isDragging) {
      if (this.dragPrefetchTimer !== null) {
        window.clearTimeout(this.dragPrefetchTimer);
      }
      this.dragPrefetchTimer = window.setTimeout(() => {
        this.dragPrefetchTimer = null;
        if (!this.disposed) {
          this.sendServerPrefetch();
          if (
            this.quality === 'fast' &&
            this.video.keyframes_url_template &&
            !this.bitmaps.has(this.activeCenter)
          ) {
            this.kfSettlePollsRemaining = 10;
            this.scheduleKeyframePull();
          }
        }
      }, 120);
      return;
    }

    if (this.dragPrefetchTimer !== null) {
      window.clearTimeout(this.dragPrefetchTimer);
      this.dragPrefetchTimer = null;
    }

    // Live keyframe-ahead pull: ONLY when upcoming exact frames are NOT already cached!
    if (
      this.quality === 'fast' &&
      this.video.keyframes_url_template &&
      !this.hasAheadExactCached(12)
    ) {
      this.kfSettlePollsRemaining = 10;
      this.scheduleKeyframePull();
    }

    // Bypass throttle immediately when switching stride (e.g. drag -> Ctrl+Arrow 20f)
    if (strideChanged && this.stride >= 8) {
      this.sendServerPrefetch();
    } else {
      this.scheduleServerPrefetch();
    }
  }

  /** Immediately trigger backend keyframe-ahead & frontend pull on drag release. */
  flushPrefetchImmediate(centerFrame: number): void {
    if (this.disposed) return;
    if (this.dragPrefetchTimer !== null) {
      window.clearTimeout(this.dragPrefetchTimer);
      this.dragPrefetchTimer = null;
    }
    this.activeCenter = centerFrame;
    this.sendServerPrefetch();
    if (this.needsStridePull()) {
      void this.pullStrideAhead();
    }
    if (this.quality === 'fast' && this.video.keyframes_url_template) {
      this.kfSettlePollsRemaining = 12;
      if (this.keyframeTimer !== null) {
        window.clearTimeout(this.keyframeTimer);
        this.keyframeTimer = null;
      }
      void this.pullKeyframesAhead();
    }
  }

  /** Backward-compatible alias for notifyMotion. */
  prefetchAround(centerFrame: number): void {
    this.notifyMotion(centerFrame);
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

    const existingBlob = this.blobs.get(frame);
    if (existingBlob) {
      const existingPromise = this.pendingFrames.get(frame);
      if (existingPromise) {
        existingPromise.then((bmp) => {
          if (!this.disposed && bmp) onReady(frame, bmp);
        });
        return;
      }
      const p = (async (): Promise<ImageBitmap | null> => {
        this.urgentDecodeCount += 1;
        try {
          const bmp = await createImageBitmap(existingBlob);
          if (this.disposed) {
            bmp.close();
            return null;
          }
          this.putBitmap(frame, bmp);
          return bmp;
        } catch {
          return null;
        } finally {
          this.urgentDecodeCount = Math.max(0, this.urgentDecodeCount - 1);
          this.pendingFrames.delete(frame);
        }
      })();
      this.pendingFrames.set(frame, p);
      p.then((bmp) => {
        if (!this.disposed && bmp) onReady(frame, bmp);
      });
      return;
    }

    // Non-aborting single-flight cold pacer: never cancel an in-flight decode
    // during rapid key-repeat so frames keep updating LIVE every ~50-200ms.
    if (this.coldInFlight) {
      this.queuedColdRequest = { frame, onReady };
      return;
    }

    this.startColdFetch(frame, onReady);
  }

  private startColdFetch(
    frame: number,
    onReady: (frame: number, bmp: ImageBitmap) => void
  ): void {
    if (this.disposed) return;
    this.coldInFlight = true;
    const controller = new AbortController();
    this.coldFetchController = controller;

    void (async () => {
      let incrementedUrgent = false;
      try {
        const url = `${this.video.frame_url_template.replace(
          '{frame}',
          String(frame)
        )}&quality=${this.quality}`;
        const resp = await fetch(url, { signal: controller.signal });
        if (resp.status !== 204 && resp.ok && !this.disposed) {
          const blob = await resp.blob();
          if (!this.disposed) {
            this.putBlob(frame, blob);
            this.urgentDecodeCount += 1;
            incrementedUrgent = true;
            const bmp = await createImageBitmap(blob);
            if (this.disposed) {
              bmp.close();
            } else {
              this.putBitmap(frame, bmp);
              onReady(frame, bmp);
            }
          }
        }
      } catch {
        // Ignore abort / transient error
      } finally {
        if (incrementedUrgent) {
          this.urgentDecodeCount = Math.max(0, this.urgentDecodeCount - 1);
        }
        if (this.coldFetchController === controller) {
          this.coldFetchController = null;
        }
        this.coldInFlight = false;

        // Immediately dispatch queued latest request if still missing
        if (!this.disposed && this.queuedColdRequest) {
          const next = this.queuedColdRequest;
          this.queuedColdRequest = null;
          const hit = this.bitmaps.get(next.frame);
          if (hit) {
            next.onReady(next.frame, hit);
          } else {
            this.startColdFetch(next.frame, next.onReady);
          }
        }
      }
    })();
  }

  /** Fetch a single exact original-resolution frame for auto-HQ settle on stop. */
  async fetchSingleHqFrame(
    frame: number,
    signal: AbortSignal
  ): Promise<ImageBitmap | null> {
    if (this.disposed) return null;
    try {
      const url = `${this.video.frame_url_template.replace(
        '{frame}',
        String(frame)
      )}&quality=original&exact=1`;
      const resp = await fetch(url, { signal });
      if (resp.status === 204 || !resp.ok || this.disposed || signal.aborted) {
        return null;
      }
      const blob = await resp.blob();
      if (this.disposed || signal.aborted) return null;
      const bmp = await createImageBitmap(blob);
      if (this.disposed || signal.aborted) {
        bmp.close();
        return null;
      }
      return bmp;
    } catch {
      return null;
    }
  }

  private hasAheadExactCached(steps = 12): boolean {
    const total = Math.max(1, this.video.total_frames);
    const center = this.activeCenter;
    const step = this.direction * this.stride;
    for (let k = 0; k < steps; k += 1) {
      const f = center + step * k;
      if (f < 0 || f >= total) break;
      if (!this.bitmaps.has(f) && !this.blobs.has(f)) {
        return false;
      }
    }
    return true;
  }

  private putBlob(frame: number, blob: Blob): void {
    this.blobs.set(frame, blob);
    if (this.blobs.size > this.cfg.maxBlobs + 160) {
      this.evictExcessBlobs();
    }
  }

  private evictExcessBlobs(): void {
    const target = Math.max(100, this.cfg.maxBlobs - 160);
    if (this.blobs.size <= target) return;

    const center = this.activeCenter;
    const dir = this.direction;
    const stride = this.stride;
    const protectedMaxAhead = stride * this.cfg.strideAheadSteps;

    // Fast O(N) pass first: drop entries strictly behind center beyond 300f (no sort!)
    for (const f of this.blobs.keys()) {
      const signed = (f - center) * dir;
      if (signed < -300) {
        this.blobs.delete(f);
        if (this.blobs.size <= target) return;
      }
    }

    const excess = this.blobs.size - target;
    if (excess <= 0) return;

    // Fallback sorted eviction protecting dense (±60) and ahead stride frames
    const candidates: Array<{ frame: number; score: number }> = [];
    for (const f of this.blobs.keys()) {
      if (f === center) continue;
      const dist = Math.abs(f - center);
      const signed = (f - center) * dir;
      let score: number;
      if (dist <= 60) {
        score = dist * 0.1;
      } else if (signed >= 0 && signed <= protectedMaxAhead) {
        score =
          stride >= 5 && signed % stride === 0
            ? signed * 0.2
            : signed * 0.5 + 200;
      } else {
        score = dist + 1000;
      }
      candidates.push({ frame: f, score });
    }
    candidates.sort((a, b) => b.score - a.score);
    for (let i = 0; i < excess && i < candidates.length; i += 1) {
      this.blobs.delete(candidates[i].frame);
    }
  }

  private putBitmap(frame: number, bmp: ImageBitmap): void {
    const prev = this.bitmaps.get(frame);
    if (prev && prev !== bmp) {
      prev.close();
    }
    this.bitmaps.set(frame, bmp);
    if (this.bitmaps.size > this.cfg.maxBitmaps + 48) {
      this.evictExcessBitmaps();
    }
  }

  private evictExcessBitmaps(): void {
    const target = Math.max(16, this.cfg.maxBitmaps - 48);
    if (this.bitmaps.size <= target) return;

    const center = this.activeCenter;
    const dir = this.direction;
    const stride = this.stride;
    const protectedMaxAhead = stride * this.cfg.strideAheadSteps;

    // Fast O(N) pass first: drop entries strictly behind center beyond backMargin (no sort!)
    const backMargin = Math.max(160, stride * 12);
    for (const [f, bmp] of this.bitmaps) {
      const signed = (f - center) * dir;
      if (signed < -backMargin) {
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
        signed >= 0 && signed <= protectedMaxAhead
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

  private needsStridePull(): boolean {
    const total = Math.max(1, this.video.total_frames);
    const center = this.activeCenter;
    const dir = this.direction;
    const stride = this.stride;
    let present = 0;
    let checked = 0;

    for (let k = 0; k <= this.cfg.strideAheadSteps; k += 1) {
      const f = center + dir * stride * k;
      if (f < 0 || f >= total) break;
      checked += 1;
      if (this.bitmaps.has(f) || this.blobs.has(f)) {
        present += 1;
      }
    }
    if (checked === 0) return false;
    return present < checked * 0.82;
  }

  private schedulePullRetry(): void {
    if (this.disposed || this.pullRetryTimer !== null) return;
    const delay = this.currentRetryDelayMs;
    this.pullRetryTimer = window.setTimeout(() => {
      this.pullRetryTimer = null;
      if (!this.disposed && this.needsStridePull()) {
        void this.pullStrideAhead();
      }
    }, delay);
  }

  private async pullStrideAhead(): Promise<void> {
    if (this.disposed || this.stridePullRunning) return;
    const template = this.video.stride_url_template;
    if (!template) return;

    this.stridePullRunning = true;
    const controller = new AbortController();
    this.strideAbortController = controller;

    try {
      const total = Math.max(1, this.video.total_frames);
      const center = this.activeCenter;
      const dir = this.direction;
      const stride = this.stride;
      const step = dir * stride;

      // Find first missing landing frame ahead, skipping very recent holes
      const nowMs = performance.now();
      let firstMissing = -1;
      for (let k = 0; k <= this.cfg.strideAheadSteps; k += 1) {
        const f = center + step * k;
        if (f < 0 || f >= total) break;
        if (!this.bitmaps.has(f) && !this.blobs.has(f)) {
          const lastTried = this.recentHoleAt.get(f);
          if (lastTried !== undefined && nowMs - lastTried < 220) {
            continue;
          }
          firstMissing = f;
          break;
        }
      }

      if (firstMissing === -1) {
        return;
      }

      const url = `${template
        .replace('{start}', String(firstMissing))
        .replace('{step}', String(step))
        .replace('{count}', String(this.cfg.strideBatchCount))}&quality=${this.quality}`;

      const resp = await fetch(url, { signal: controller.signal });
      if (!resp.ok || this.disposed) {
        this.schedulePullRetry();
        return;
      }
      const buf = await resp.arrayBuffer();
      if (this.disposed || buf.byteLength < 4) return;

      const added = this.unpackBinaryPack(buf);
      if (!this.bitmaps.has(firstMissing) && !this.blobs.has(firstMissing)) {
        this.recentHoleAt.set(firstMissing, performance.now());
        if (this.recentHoleAt.size > 64) {
          const oldest = this.recentHoleAt.keys().next().value;
          if (oldest !== undefined) this.recentHoleAt.delete(oldest);
        }
      } else {
        this.recentHoleAt.delete(firstMissing);
      }

      if (added > 0) {
        this.currentRetryDelayMs = this.cfg.pullRetryMs;
        this.ensureDecodeWorkers();
      } else {
        // Gentle backoff when backend is still decoding this region
        this.currentRetryDelayMs = Math.min(140, this.currentRetryDelayMs + 30);
      }

      // When idle/step=1, also grab a small backward slice for instant reverse stepping
      if (stride === 1 && !this.disposed && !controller.signal.aborted) {
        const backStart = center - 1;
        if (backStart >= 0 && (!this.bitmaps.has(backStart) && !this.blobs.has(backStart))) {
          const backUrl = `${template
            .replace('{start}', String(backStart))
            .replace('{step}', String(-dir))
            .replace('{count}', String(Math.min(16, this.cfg.denseBackRadius)))}&quality=${this.quality}`;
          const bResp = await fetch(backUrl, { signal: controller.signal });
          if (bResp.ok && !this.disposed) {
            const bBuf = await bResp.arrayBuffer();
            if (!this.disposed && bBuf.byteLength >= 4) {
              const bAdded = this.unpackBinaryPack(bBuf);
              if (bAdded > 0) this.ensureDecodeWorkers();
            }
          }
        }
      }

      if (this.needsStridePull()) {
        this.schedulePullRetry();
      }
    } catch {
      // Ignore abort / transient errors
    } finally {
      if (this.strideAbortController === controller) {
        this.strideAbortController = null;
      }
      this.stridePullRunning = false;
    }
  }

  private unpackBinaryPack(buf: ArrayBuffer): number {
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
        const chunkView = new Uint8Array(buf, offset, byteLen);
        this.blobs.set(frameIdx, new Blob([chunkView], { type: 'image/jpeg' }));
        added += 1;
      }
      offset += byteLen;
    }
    if (this.blobs.size > this.cfg.maxBlobs + 160) {
      this.evictExcessBlobs();
    }
    return added;
  }

  private pickNextDecodeTarget(): { frame: number; blob: Blob } | null {
    const total = Math.max(1, this.video.total_frames);
    const center = this.activeCenter;
    const dir = this.direction;
    const stride = this.stride;

    const check = (f: number): { frame: number; blob: Blob } | null => {
      if (f < 0 || f >= total) return null;
      if (this.bitmaps.has(f) || this.decodingFrames.has(f)) return null;
      const blob = this.blobs.get(f);
      return blob ? { frame: f, blob } : null;
    };

    // 1. Exact current frame
    const exact = check(center);
    if (exact) return exact;

    // 2. Upcoming stride landing frames (critical for Ctrl+Arrow 20f hold!)
    for (let k = 1; k <= this.cfg.strideAheadSteps; k += 1) {
      const hit = check(center + dir * stride * k);
      if (hit) return hit;
    }

    // 3. Reverse stride landing frames
    for (let k = 1; k <= this.cfg.strideBackSteps; k += 1) {
      const hit = check(center - dir * stride * k);
      if (hit) return hit;
    }

    // 4. Dense neighborhood (when stepping 1f or resting)
    for (let d = 1; d <= this.cfg.denseRadius; d += 1) {
      const hit = check(center + dir * d);
      if (hit) return hit;
    }
    for (let d = 1; d <= this.cfg.denseBackRadius; d += 1) {
      const hit = check(center - dir * d);
      if (hit) return hit;
    }

    return null;
  }

  private ensureDecodeWorkers(): void {
    while (
      !this.disposed &&
      this.activeDecodeWorkers < this.cfg.decodeConcurrency
    ) {
      const cand = this.pickNextDecodeTarget();
      if (!cand) break;
      this.activeDecodeWorkers += 1;
      void this.runDecodeWorker(cand);
    }
  }

  private async runDecodeWorker(
    initial: { frame: number; blob: Blob }
  ): Promise<void> {
    let current: { frame: number; blob: Blob } | null = initial;
    try {
      while (!this.disposed && current) {
        if (this.urgentDecodeCount > 0) {
          await new Promise<void>((r) => window.setTimeout(r, 4));
        }

        const { frame, blob } = current;
        this.decodingFrames.add(frame);
        try {
          const bmp = await createImageBitmap(blob);
          if (this.disposed) {
            bmp.close();
            break;
          }
          this.putBitmap(frame, bmp);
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
    if (elapsed >= this.cfg.prefetchThrottleMs) {
      this.sendServerPrefetch();
      return;
    }
    if (this.prefetchTimer === null) {
      this.prefetchTimer = window.setTimeout(() => {
        this.prefetchTimer = null;
        if (!this.disposed) this.sendServerPrefetch();
      }, this.cfg.prefetchThrottleMs - elapsed);
    }
  }

  private sendServerPrefetch(): void {
    if (this.disposed) return;
    this.lastPrefetchAt = performance.now();
    this.lastPrefetchCenter = this.activeCenter;
    this.lastPrefetchDir = this.direction;

    const url = `${this.video.prefetch_url_template.replace(
      '{center}',
      String(this.activeCenter)
    )}&quality=${this.quality}&dir=${this.direction}&stride=${this.stride}`;
    void fetch(url).catch(() => undefined);
  }

  private scheduleSparsePoll(delayMs: number): void {
    if (this.disposed || this.sparseDone || this.sparseTimer !== null) return;
    this.sparseTimer = window.setTimeout(() => {
      this.sparseTimer = null;
      void this.pollSparseMap();
    }, delayMs);
  }

  private scheduleKeyframePull(): void {
    if (this.disposed || this.keyframePullRunning || this.keyframeTimer !== null) {
      return;
    }
    const elapsed = performance.now() - this.lastKeyframePullAt;
    const waitMs = Math.max(0, 180 - elapsed);
    this.keyframeTimer = window.setTimeout(() => {
      this.keyframeTimer = null;
      if (!this.disposed) {
        void this.pullKeyframesAhead();
      }
    }, waitMs);
  }

  private async pullKeyframesAhead(): Promise<void> {
    if (
      this.disposed ||
      this.keyframePullRunning ||
      !this.video.keyframes_url_template
    ) {
      return;
    }
    this.keyframePullRunning = true;
    this.lastKeyframePullAt = performance.now();

    try {
      const total = Math.max(1, this.video.total_frames);
      const center = this.activeCenter;
      const dir = this.direction;
      const start =
        dir >= 0 ? Math.max(0, center - 200) : Math.max(0, center - 2600);
      const end =
        dir >= 0
          ? Math.min(total - 1, center + 2600)
          : Math.min(total - 1, center + 200);
      const url = `${this.video.keyframes_url_template
        .replace('{start}', String(start))
        .replace('{end}', String(end))}&limit=240`;

      const resp = await fetch(url);
      if (!resp.ok || this.disposed) return;
      const buf = await resp.arrayBuffer();
      if (this.disposed || buf.byteLength < 4) return;

      const added = await this.decodeSparsePack(buf);
      if (added > 0 && !this.disposed) {
        this.kfSettlePollsRemaining = Math.max(this.kfSettlePollsRemaining, 4);
        this.onSparseUpdate?.();
      }
    } catch {
      // Ignore transient error
    } finally {
      this.keyframePullRunning = false;
      if (
        !this.disposed &&
        this.quality === 'fast' &&
        !this.hasAheadExactCached(12) &&
        this.kfSettlePollsRemaining > 0
      ) {
        this.kfSettlePollsRemaining -= 1;
        this.scheduleKeyframePull();
      }
    }
  }

  private async decodeSparsePack(buf: ArrayBuffer): Promise<number> {
    const view = new DataView(buf);
    const count = view.getUint32(0, true);
    let offset = 4;
    const decodeTasks: Array<Promise<void>> = [];
    let added = 0;

    for (let i = 0; i < count; i += 1) {
      if (offset + 8 > buf.byteLength) break;
      const frameIdx = view.getUint32(offset, true);
      const byteLen = view.getUint32(offset + 4, true);
      offset += 8;
      if (offset + byteLen > buf.byteLength) break;

      if (!this.sparseFrameSet.has(frameIdx)) {
        this.sparseFrameSet.add(frameIdx);
        const slice = buf.slice(offset, offset + byteLen);
        const blob = new Blob([slice], { type: 'image/jpeg' });
        decodeTasks.push(
          createImageBitmap(blob)
            .then((bmp) => {
              if (this.disposed) {
                bmp.close();
                return;
              }
              this.sparseFrames.push({ frame: frameIdx, bmp });
              added += 1;
            })
            .catch(() => {
              this.sparseFrameSet.delete(frameIdx);
            })
        );
      }
      offset += byteLen;
    }

    if (decodeTasks.length > 0) {
      await Promise.all(decodeTasks);
      if (!this.disposed) {
        this.sparseFrames.sort((a, b) => a.frame - b.frame);
        this.trimSparseBitmaps();
      }
    }
    return added;
  }

  private trimSparseBitmaps(): void {
    const MAX_SPARSE = 500;
    if (this.sparseFrames.length <= MAX_SPARSE) return;
    const center = this.activeCenter;
    const dir = this.direction;
    const excess = this.sparseFrames.length - MAX_SPARSE;
    // Directionally protect ahead keyframes [center - 200 .. center + 2600]
    const removable = this.sparseFrames
      .map((entry, idx) => {
        const isEndpoint =
          entry.frame === 0 || entry.frame >= this.video.total_frames - 1;
        if (isEndpoint) {
          return { idx, score: -1 };
        }
        const signed = (entry.frame - center) * dir;
        const score =
          signed >= -200 && signed <= 2600
            ? signed * 0.1
            : Math.abs(entry.frame - center) + 5000;
        return { idx, score };
      })
      .filter((x) => x.score >= 0)
      .sort((a, b) => b.score - a.score)
      .slice(0, excess);

    const dropIdx = new Set(removable.map((r) => r.idx));
    const kept: SparseEntry[] = [];
    for (let i = 0; i < this.sparseFrames.length; i += 1) {
      const entry = this.sparseFrames[i];
      if (dropIdx.has(i)) {
        entry.bmp.close();
        this.sparseFrameSet.delete(entry.frame);
      } else {
        kept.push(entry);
      }
    }
    this.sparseFrames = kept;
  }

  private async pollSparseMap(): Promise<void> {
    if (this.disposed || this.sparseDone || !this.video.sparse_url) return;
    this.sparsePollCount += 1;

    try {
      const resp = await fetch(this.video.sparse_url);
      if (!resp.ok || this.disposed) return;
      const doneHeader = resp.headers.get('X-Sparse-Done');
      const buf = await resp.arrayBuffer();
      if (this.disposed) return;

      if (buf.byteLength >= 4) {
        const added = await this.decodeSparsePack(buf);
        if (added > 0 && !this.disposed) {
          this.onSparseUpdate?.();
        }
      }

      if (doneHeader === '1') {
        this.sparseDone = true;
        return;
      }
    } catch {
      // Retry lightly on transient error
    }

    if (this.sparsePollCount < 10 && !this.disposed) {
      const nextDelay =
        this.sparsePollCount === 1
          ? 500
          : this.sparsePollCount === 2
            ? 1500
            : 3000;
      this.scheduleSparsePoll(nextDelay);
    }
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
      const url = this.video.stats_url_template.replace(
        '{quality}',
        this.quality
      );
      const resp = await fetch(url);
      if (resp.ok && !this.disposed) {
        const data = (await resp.json()) as {
          cached_count?: number;
          total_frames?: number;
          sparse_count?: number;
          sparse_done?: boolean;
          disk_bytes?: number;
          hw_accel?: string;
        };
        const stats: CacheStats = {
          cachedCount: data.cached_count ?? 0,
          totalFrames: data.total_frames ?? Math.max(1, this.video.total_frames),
          sparseCount: data.sparse_count ?? this.sparseFrames.length,
          sparseDone: Boolean(data.sparse_done ?? this.sparseDone),
          diskBytes: data.disk_bytes ?? 0,
          hwAccel: data.hw_accel ?? '',
        };
        this.lastStats = stats;
        this.onStatsChange(stats);

        const isDone =
          stats.cachedCount >= stats.totalFrames && stats.sparseDone;
        if (isDone) {
          return;
        }
      }
    } catch {
      // Ignore transient error
    }
    this.scheduleStatsPoll(this.cfg.statsPollMs);
  }

  dispose(): void {
    this.disposed = true;
    this.pauseBackgroundPull();
    if (this.sparseTimer !== null) {
      window.clearTimeout(this.sparseTimer);
      this.sparseTimer = null;
    }
    for (const bmp of this.bitmaps.values()) {
      bmp.close();
    }
    this.bitmaps.clear();
    for (const entry of this.sparseFrames) {
      entry.bmp.close();
    }
    this.sparseFrames = [];
    this.sparseFrameSet.clear();
    this.blobs.clear();
    this.pendingFrames.clear();
    this.decodingFrames.clear();
    this.recentHoleAt.clear();
  }
}
