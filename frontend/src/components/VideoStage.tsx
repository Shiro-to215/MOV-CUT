import React, {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { Film, Upload } from 'lucide-react';
import { CacheStats, PreviewQuality, VideoInfo } from '../types/video';
import { FastFrameBuffer } from '../utils/frameBuffer';
import { clampFrame } from '../utils/timecode';

export interface VideoStageHandle {
  paintFrameImmediate: (frame: number, delta?: number, isDragging?: boolean) => void;
  notifySeekSettled: (frame: number) => void;
}

interface VideoStageProps {
  video: VideoInfo | null;
  currentFrame: number;
  isPlaying: boolean;
  previewQuality: PreviewQuality;
  autoHqOnStop: boolean;
  onFrameSync: (frame: number) => void;
  onPlaybackEnd: () => void;
  onSelectVideo: () => void;
  onWheelStep?: (delta: number) => void;
}

type VideoWithVFC = HTMLVideoElement & {
  requestVideoFrameCallback?: (
    cb: (now: number, metadata: { mediaTime: number }) => void
  ) => number;
  cancelVideoFrameCallback?: (handle: number) => void;
};

export const VideoStage = React.memo(
  forwardRef<VideoStageHandle, VideoStageProps>(
    (
      {
        video,
        currentFrame,
        isPlaying,
        previewQuality,
        autoHqOnStop,
        onFrameSync,
        onPlaybackEnd,
        onSelectVideo,
        onWheelStep,
      },
      ref
    ) => {
      const videoRef = useRef<VideoWithVFC | null>(null);
      const canvasRef = useRef<HTMLCanvasElement | null>(null);
      const latestFrameRef = useRef<number>(currentFrame);
      const lastRequestedFrameRef = useRef<number>(-1);
      const lastRequestedQualityRef = useRef<PreviewQuality | null>(null);
      const lastDrawnFrameRef = useRef<number>(-1);
      const lastDrawnQualityRef = useRef<PreviewQuality | null>(null);
      const lastDrawnIsExactRef = useRef<boolean>(false);
      const activeQualityRef = useRef<PreviewQuality>(previewQuality);
      const isPlayingRef = useRef<boolean>(isPlaying);
      const autoHqRef = useRef<boolean>(autoHqOnStop);
      const isHqSettledRef = useRef<boolean>(false);
      const badgeRef = useRef<HTMLDivElement | null>(null);
      const hqSettleTimerRef = useRef<number | null>(null);
      const hqAbortRef = useRef<AbortController | null>(null);
      const fastStatsRef = useRef<CacheStats>({
        cachedCount: 0,
        totalFrames: 0,
        sparseCount: 0,
        sparseDone: false,
        diskBytes: 0,
        hwAccel: '',
      });
      const hqStatsRef = useRef<CacheStats>({
        cachedCount: 0,
        totalFrames: 0,
        sparseCount: 0,
        sparseDone: true,
        diskBytes: 0,
        hwAccel: '',
      });

      activeQualityRef.current = previewQuality;
      isPlayingRef.current = isPlaying;
      autoHqRef.current = autoHqOnStop;

      const [useFrameFallback, setUseFrameFallback] = useState(false);

      const updateBadgeDom = useCallback(() => {
        const el = badgeRef.current;
        if (!el) return;
        const quality = activeQualityRef.current;
        if (quality === 'fast') {
          const st = fastStatsRef.current;
          const hwSuffix = st.hwAccel ? ` / ${st.hwAccel.toUpperCase()}` : '';
          const hqSuffix = isHqSettledRef.current ? '・元画質表示中' : '';
          if (st.totalFrames > 0 && st.cachedCount >= st.totalFrames) {
            el.textContent = `320px カラー（全尺 ${st.totalFrames.toLocaleString()}f 完了${hwSuffix}）${hqSuffix}`;
          } else {
            el.textContent = `320px カラー（全尺 ${st.cachedCount.toLocaleString()} / ${st.totalFrames.toLocaleString()}f${hwSuffix}）${hqSuffix}`;
          }
        } else {
          const hq = hqStatsRef.current;
          el.textContent = `元画質（高速ハイブリッド・${hq.cachedCount.toLocaleString()}f キャッシュ / 全尺対応）`;
        }
      }, []);

      const cancelAutoHq = useCallback(() => {
        if (hqSettleTimerRef.current !== null) {
          window.clearTimeout(hqSettleTimerRef.current);
          hqSettleTimerRef.current = null;
        }
        if (hqAbortRef.current) {
          hqAbortRef.current.abort();
          hqAbortRef.current = null;
        }
      }, []);

      const buffers = useMemo(() => {
        if (!video) return null;
        let fastBuf: FastFrameBuffer | null = null;
        fastBuf = new FastFrameBuffer(
          video,
          'fast',
          (stats) => {
            fastStatsRef.current = stats;
            updateBadgeDom();
          },
          () => {
            // Immediately repaint when live keyframes arrive if showing a farther fallback
            if (!fastBuf || isPlayingRef.current) return;
            if (lastDrawnIsExactRef.current) return;
            const latest = latestFrameRef.current;
            const dir = fastBuf.getDirection();
            const nearest = fastBuf.getNearestBitmapSync(latest, dir);
            if (!nearest) return;
            const lastDrawn = lastDrawnFrameRef.current;
            const isNotFuture = (nearest.frame - latest) * dir <= 0;
            const isForwardStep =
              lastDrawn === -1 || (nearest.frame - lastDrawn) * dir > 0;
            if (
              isNotFuture &&
              isForwardStep &&
              (lastDrawn === -1 ||
                Math.abs(nearest.frame - latest) < Math.abs(lastDrawn - latest))
            ) {
              const canvas = canvasRef.current;
              if (!canvas) return;
              const ctx = canvas.getContext('2d');
              if (!ctx) return;
              if (
                canvas.width !== nearest.bmp.width ||
                canvas.height !== nearest.bmp.height
              ) {
                canvas.width = nearest.bmp.width;
                canvas.height = nearest.bmp.height;
              }
              ctx.drawImage(nearest.bmp, 0, 0);
              lastDrawnFrameRef.current = nearest.frame;
              lastDrawnQualityRef.current = 'fast';
              lastDrawnIsExactRef.current = false;
            }
          }
        );
        return {
          fast: fastBuf,
          original: new FastFrameBuffer(video, 'original', (stats) => {
            hqStatsRef.current = stats;
            updateBadgeDom();
          }),
        };
      }, [video, updateBadgeDom]);

      useEffect(() => {
        fastStatsRef.current = {
          cachedCount: 0,
          totalFrames: video ? Math.max(1, video.total_frames) : 0,
          sparseCount: 0,
          sparseDone: false,
          diskBytes: 0,
          hwAccel: '',
        };
        hqStatsRef.current = {
          cachedCount: 0,
          totalFrames: video ? Math.min(video.total_frames, 240) : 0,
          sparseCount: 0,
          sparseDone: true,
          diskBytes: 0,
          hwAccel: '',
        };
        isHqSettledRef.current = false;
        updateBadgeDom();
      }, [video, updateBadgeDom]);

      useEffect(() => {
        return () => {
          cancelAutoHq();
          buffers?.fast.dispose();
          buffers?.original.dispose();
        };
      }, [buffers, cancelAutoHq]);

      useEffect(() => {
        setUseFrameFallback(false);
        lastRequestedFrameRef.current = -1;
        lastRequestedQualityRef.current = null;
        lastDrawnFrameRef.current = -1;
        lastDrawnQualityRef.current = null;
        lastDrawnIsExactRef.current = false;
        isHqSettledRef.current = false;
        updateBadgeDom();
      }, [video?.token, updateBadgeDom]);

      // Keep fast cache ALWAYS alive as seamless fallback underneath original mode
      useEffect(() => {
        if (!buffers) return;
        cancelAutoHq();
        isHqSettledRef.current = false;
        if (previewQuality === 'fast') {
          buffers.original.releaseMemory();
        }
        lastRequestedQualityRef.current = null;
        lastDrawnFrameRef.current = -1;
        lastDrawnQualityRef.current = null;
        lastDrawnIsExactRef.current = false;
        updateBadgeDom();
      }, [buffers, previewQuality, cancelAutoHq, updateBadgeDom]);

      const showCanvas = Boolean(video && !isPlaying);

      const paintBitmapToCanvas = useCallback(
        (
          frameIdx: number,
          bmp: ImageBitmap,
          qualityTag: PreviewQuality,
          isExact: boolean
        ) => {
          const canvas = canvasRef.current;
          if (!canvas) return;
          const ctx = canvas.getContext('2d');
          if (!ctx) return;
          if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
            canvas.width = bmp.width;
            canvas.height = bmp.height;
          }
          ctx.drawImage(bmp, 0, 0);
          lastDrawnFrameRef.current = frameIdx;
          lastDrawnQualityRef.current = qualityTag;
          lastDrawnIsExactRef.current = isExact;
        },
        []
      );

      const scheduleAutoHqSettle = useCallback(
        (targetFrame: number) => {
          if (!buffers || !autoHqRef.current || isPlayingRef.current) return;
          if (activeQualityRef.current !== 'fast') return;

          hqSettleTimerRef.current = window.setTimeout(() => {
            hqSettleTimerRef.current = null;
            if (
              isPlayingRef.current ||
              activeQualityRef.current !== 'fast' ||
              !autoHqRef.current ||
              latestFrameRef.current !== targetFrame
            ) {
              return;
            }
            const controller = new AbortController();
            hqAbortRef.current = controller;
            void buffers.fast
              .fetchSingleHqFrame(targetFrame, controller.signal)
              .then((bmp) => {
                if (!bmp) return;
                if (
                  controller.signal.aborted ||
                  isPlayingRef.current ||
                  activeQualityRef.current !== 'fast' ||
                  latestFrameRef.current !== targetFrame
                ) {
                  bmp.close();
                  return;
                }
                paintBitmapToCanvas(targetFrame, bmp, 'original', true);
                bmp.close();
                isHqSettledRef.current = true;
                updateBadgeDom();
              });
          }, 130);
        },
        [buffers, paintBitmapToCanvas, updateBadgeDom]
      );

      const paintFrame = useCallback(
        (frame: number, delta?: number, isDragging = false) => {
          if (!video || !buffers) return;

          const maxFrame = Math.max(0, video.total_frames - 1);
          const targetFrame = clampFrame(frame, maxFrame);
          latestFrameRef.current = targetFrame;
          lastRequestedFrameRef.current = targetFrame;
          lastRequestedQualityRef.current = previewQuality;

          // Cancel any in-flight auto-HQ settle immediately on movement
          cancelAutoHq();
          if (isHqSettledRef.current) {
            isHqSettledRef.current = false;
            updateBadgeDom();
          }

          if (previewQuality === 'fast') {
            buffers.fast.notifyMotion(targetFrame, delta, isDragging);
          } else {
            buffers.original.notifyMotion(targetFrame, delta, isDragging);
            buffers.fast.notifyMotion(targetFrame, delta, isDragging);
          }

          if (!showCanvas) return;

          const qualityAtRequest = previewQuality;

          if (previewQuality === 'fast') {
            const exact = buffers.fast.getBitmapSync(targetFrame);
            if (exact) {
              if (
                lastDrawnFrameRef.current !== targetFrame ||
                lastDrawnQualityRef.current !== 'fast' ||
                !lastDrawnIsExactRef.current
              ) {
                paintBitmapToCanvas(targetFrame, exact, 'fast', true);
              }
              if (!isDragging) scheduleAutoHqSettle(targetFrame);
              return;
            }

            const stepDir =
              delta !== undefined && delta !== 0
                ? delta > 0
                  ? 1
                  : -1
                : undefined;

            // Draw nearest cached/sparse frame monotonically (no future overshoot / snap-back!)
            const nearest = buffers.fast.getNearestBitmapSync(targetFrame, stepDir);
            if (nearest) {
              const lastDrawn = lastDrawnFrameRef.current;
              const isCloser =
                lastDrawn === -1 ||
                Math.abs(nearest.frame - targetFrame) <
                  Math.abs(lastDrawn - targetFrame);
              const isMonotonic =
                stepDir === undefined ||
                lastDrawn === -1 ||
                (lastDrawn - targetFrame) * stepDir > 0 ||
                (nearest.frame - lastDrawn) * stepDir > 0;
              if (isCloser && isMonotonic) {
                paintBitmapToCanvas(nearest.frame, nearest.bmp, 'fast', false);
              }
            }

            // During rapid Ctrl/Shift stepping, if a close keyframe (<= 60f) is
            // already displayed, skip cold cv2 seeks so the keyframe stream stays uncontested,
            // while STILL scheduling auto-HQ settle when the user stops!
            const isFastStepping = delta !== undefined && Math.abs(delta) >= 8;
            const hasCloseNearest =
              nearest !== null &&
              Math.abs(nearest.frame - targetFrame) <= 60;
            if (isFastStepping && hasCloseNearest) {
              if (!isDragging) scheduleAutoHqSettle(targetFrame);
              return;
            }

            // Request exact 320px frame (non-aborting single-flight pacer)
            buffers.fast.ensureFrame(targetFrame, (readyFrame, bmp) => {
              if (activeQualityRef.current !== qualityAtRequest) return;
              if (isPlayingRef.current) return;
              const latest = latestFrameRef.current;
              const lastDrawn = lastDrawnFrameRef.current;
              const dir = buffers.fast.getDirection();
              const isCloser =
                lastDrawn === -1 ||
                Math.abs(readyFrame - latest) < Math.abs(lastDrawn - latest);
              const isMonotonic =
                lastDrawn === -1 ||
                (lastDrawn - latest) * dir > 0 ||
                (readyFrame - lastDrawn) * dir > 0;
              if (readyFrame === latest || (isCloser && isMonotonic)) {
                paintBitmapToCanvas(readyFrame, bmp, 'fast', readyFrame === latest);
              }
              if (readyFrame === latest) {
                scheduleAutoHqSettle(readyFrame);
              }
            });
            // Ensure auto-HQ settle is always armed even if ensureFrame is queued
            if (!isDragging) scheduleAutoHqSettle(targetFrame);
            return;
          }

          // Original HQ mode with seamless fast-cache hybrid fallback
          const hqExact = buffers.original.getBitmapSync(targetFrame);
          if (hqExact) {
            if (
              lastDrawnFrameRef.current !== targetFrame ||
              lastDrawnQualityRef.current !== 'original' ||
              !lastDrawnIsExactRef.current
            ) {
              paintBitmapToCanvas(targetFrame, hqExact, 'original', true);
            }
            return;
          }

          // Seamless instant fallback from 320px color full-video cache / sparse map
          const fastHit = buffers.fast.getBitmapSync(targetFrame);
          if (fastHit) {
            paintBitmapToCanvas(targetFrame, fastHit, 'fast', false);
          } else {
            const nearest = buffers.fast.getNearestBitmapSync(targetFrame);
            if (nearest) {
              const lastDrawn = lastDrawnFrameRef.current;
              if (
                lastDrawn === -1 ||
                Math.abs(nearest.frame - targetFrame) <
                  Math.abs(lastDrawn - targetFrame)
              ) {
                paintBitmapToCanvas(nearest.frame, nearest.bmp, 'fast', false);
              }
            }
          }

          buffers.original.ensureFrame(targetFrame, (readyFrame, bmp) => {
            if (activeQualityRef.current !== 'original') return;
            if (isPlayingRef.current) return;
            const latest = latestFrameRef.current;
            if (readyFrame === latest) {
              paintBitmapToCanvas(readyFrame, bmp, 'original', true);
            }
          });
        },
        [
          video,
          buffers,
          previewQuality,
          showCanvas,
          cancelAutoHq,
          paintBitmapToCanvas,
          scheduleAutoHqSettle,
          updateBadgeDom,
        ]
      );

      const notifySeekSettled = useCallback(
        (frame: number) => {
          if (!video || !buffers) return;
          const maxFrame = Math.max(0, video.total_frames - 1);
          const targetFrame = clampFrame(frame, maxFrame);
          buffers.fast.flushPrefetchImmediate(targetFrame);
        },
        [video, buffers]
      );

      useImperativeHandle(
        ref,
        () => ({
          paintFrameImmediate: paintFrame,
          notifySeekSettled,
        }),
        [paintFrame, notifySeekSettled]
      );

      // Avoid double-paint AND prevent redundant delta=undefined calls from resetting stride
      useLayoutEffect(() => {
        if (
          lastRequestedFrameRef.current === currentFrame &&
          lastRequestedQualityRef.current === previewQuality
        ) {
          return;
        }
        paintFrame(currentFrame);
      }, [currentFrame, previewQuality, paintFrame]);

      // Cancel auto-HQ when toggling it off
      useEffect(() => {
        if (!autoHqOnStop) {
          cancelAutoHq();
          if (isHqSettledRef.current) {
            isHqSettledRef.current = false;
            updateBadgeDom();
          }
        }
      }, [autoHqOnStop, cancelAutoHq, updateBadgeDom]);

      // Play / Pause control for HTML5 <video>
      useEffect(() => {
        const el = videoRef.current;
        if (!el || !video || useFrameFallback) return;

        if (isPlaying) {
          cancelAutoHq();
          if (isHqSettledRef.current) {
            isHqSettledRef.current = false;
            updateBadgeDom();
          }
          el.play().catch(() => {
            onPlaybackEnd();
          });
        } else {
          el.pause();
        }
      }, [isPlaying, video, useFrameFallback, onPlaybackEnd, cancelAutoHq, updateBadgeDom]);

      // Sync <video> time right before play starts
      useEffect(() => {
        const el = videoRef.current;
        if (!el || !video || !isPlaying || useFrameFallback) return;
        const maxFrame = Math.max(0, video.total_frames - 1);
        const targetFrame = clampFrame(latestFrameRef.current, maxFrame);
        const targetSec = Math.min(
          Math.max(0, (targetFrame + 0.05) / video.fps),
          Math.max(0, video.duration - 0.001)
        );
        if (Math.abs(el.currentTime - targetSec) > 0.02) {
          el.currentTime = targetSec;
        }
      }, [isPlaying, video, useFrameFallback]);

      // Keep currentFrame synced while playing
      useEffect(() => {
        const el = videoRef.current;
        if (!el || !video || !isPlaying || useFrameFallback) return;

        const maxFrame = Math.max(0, video.total_frames - 1);
        let active = true;
        let rafId = 0;
        let vfcId = 0;

        const reportTime = (mediaTime: number) => {
          const f = clampFrame(
            Math.floor(mediaTime * video.fps + 0.001),
            maxFrame
          );
          latestFrameRef.current = f;
          onFrameSync(f);
        };

        if (typeof el.requestVideoFrameCallback === 'function') {
          const step = (_now: number, meta: { mediaTime: number }) => {
            if (!active) return;
            reportTime(meta.mediaTime);
            vfcId = el.requestVideoFrameCallback!(step);
          };
          vfcId = el.requestVideoFrameCallback(step);
          return () => {
            active = false;
            if (typeof el.cancelVideoFrameCallback === 'function') {
              el.cancelVideoFrameCallback(vfcId);
            }
          };
        }

        const tick = () => {
          if (!active) return;
          reportTime(el.currentTime);
          rafId = requestAnimationFrame(tick);
        };
        rafId = requestAnimationFrame(tick);
        return () => {
          active = false;
          cancelAnimationFrame(rafId);
        };
      }, [isPlaying, video, useFrameFallback, onFrameSync]);

      // Fallback playback timer when codec isn't natively playable in WebView2
      useEffect(() => {
        if (!video || !isPlaying || !useFrameFallback) return;
        const maxFrame = Math.max(0, video.total_frames - 1);
        const intervalMs = Math.max(10, Math.round(1000 / video.fps));
        let frameCursor = latestFrameRef.current;

        const timer = window.setInterval(() => {
          frameCursor += 1;
          if (frameCursor > maxFrame) {
            onPlaybackEnd();
            return;
          }
          latestFrameRef.current = frameCursor;
          onFrameSync(frameCursor);
        }, intervalMs);

        return () => window.clearInterval(timer);
      }, [isPlaying, useFrameFallback, video, onFrameSync, onPlaybackEnd]);

      const handleStageWheel = useCallback(
        (e: React.WheelEvent<HTMLElement>) => {
          if (!video || !onWheelStep) return;
          const raw =
            Math.abs(e.deltaY) >= Math.abs(e.deltaX) ? e.deltaY : e.deltaX;
          if (raw === 0) return;
          e.preventDefault();
          const magnitude = e.ctrlKey ? 20 : e.shiftKey ? 10 : 1;
          onWheelStep(Math.sign(raw) * magnitude);
        },
        [video, onWheelStep]
      );

      if (!video) {
        return (
          <section className="video-stage" aria-label="動画プレビュー">
            <div className="video-empty-state">
              <Film size={32} strokeWidth={1.5} />
              <div className="video-empty-title">
                動画ファイルを読み込んで開始
              </div>
              <div className="video-empty-desc">
                MOV / MP4 などの長尺動画から必要な区間を切り出し、正確なフレーム数と開始時刻メタデータを保持したまま出力します。
              </div>
              <button
                type="button"
                className="btn btn-primary"
                onClick={onSelectVideo}
              >
                <Upload size={15} strokeWidth={1.75} />
                <span>ファイル入力</span>
              </button>
            </div>
          </section>
        );
      }

      const fallbackSrc = video.frame_url_template.replace(
        '{frame}',
        String(Math.max(0, currentFrame))
      );

      return (
        <section
          className="video-stage"
          aria-label="動画プレビュー"
          onWheel={handleStageWheel}
        >
          <canvas
            ref={canvasRef}
            className="video-element"
            style={{ display: showCanvas ? 'block' : 'none' }}
          />

          {!useFrameFallback ? (
            <video
              ref={videoRef}
              key={video.token}
              className="video-element"
              style={{ display: showCanvas ? 'none' : 'block' }}
              src={video.video_url}
              preload="metadata"
              playsInline
              onEnded={() => {
                onFrameSync(Math.max(0, video.total_frames - 1));
                onPlaybackEnd();
              }}
              onError={() => {
                setUseFrameFallback(true);
              }}
            />
          ) : (
            <img
              className="video-element"
              style={{ display: showCanvas ? 'none' : 'block' }}
              src={fallbackSrc}
              alt={`Frame ${currentFrame}`}
            />
          )}

          {showCanvas ? (
            <div
              ref={badgeRef}
              className={`stage-mode-badge mono ${
                previewQuality === 'fast' ? 'fast' : ''
              }`}
            >
              {previewQuality === 'fast'
                ? '320px カラー（全尺読み込み準備中...）'
                : '元画質（高速ハイブリッド・全尺対応）'}
            </div>
          ) : useFrameFallback ? (
            <div className="stage-mode-badge">
              フレーム画像プレビュー（出力は元画質）
            </div>
          ) : null}
        </section>
      );
    }
  )
);

VideoStage.displayName = 'VideoStage';
