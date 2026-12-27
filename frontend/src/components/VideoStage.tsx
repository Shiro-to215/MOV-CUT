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
import { CacheStats, VideoInfo } from '../types/video';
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
  onFrameSync: (frame: number) => void;
  onPlaybackEnd: () => void;
  onSelectVideo: () => void;
  onWheelStep?: (delta: number) => void;
  onCachedRangesChange?: (ranges: Array<[number, number]>) => void;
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
        onFrameSync,
        onPlaybackEnd,
        onSelectVideo,
        onWheelStep,
        onCachedRangesChange,
      },
      ref
    ) => {
      const videoRef = useRef<VideoWithVFC | null>(null);
      const canvasRef = useRef<HTMLCanvasElement | null>(null);
      const latestFrameRef = useRef<number>(currentFrame);
      const lastRequestedFrameRef = useRef<number>(-1);
      const lastDrawnFrameRef = useRef<number>(-1);
      const lastDrawnIsExactRef = useRef<boolean>(false);
      const isPlayingRef = useRef<boolean>(isPlaying);
      const isDraggingRef = useRef<boolean>(false);
      const badgeRef = useRef<HTMLDivElement | null>(null);
      const loadingPillRef = useRef<HTMLDivElement | null>(null);
      const lastRangesSigRef = useRef<string>('');
      const onCachedRangesChangeRef = useRef(onCachedRangesChange);
      onCachedRangesChangeRef.current = onCachedRangesChange;
      const fineSettleTimerRef = useRef<number | null>(null);
      const statsRef = useRef<CacheStats>({
        scrubCount: 0,
        scrubTotal: 0,
        scrubStep: 1,
        fineCount: 0,
        dragCount: 0,
        totalFrames: 0,
        ramBytes: 0,
        hwAccel: '',
        cachedRanges: [],
      });

      isPlayingRef.current = isPlaying;

      const [useFrameFallback, setUseFrameFallback] = useState(false);

      const updateBadgeDom = useCallback(() => {
        const el = badgeRef.current;
        if (!el) return;
        const st = statsRef.current;
        const hwSuffix = st.hwAccel ? ` / ${st.hwAccel.toUpperCase()}` : '';
        if (st.scrubTotal > 0 && st.scrubCount >= st.scrubTotal) {
          el.textContent = `320px 高速（完了・${st.scrubStep}f刻み${hwSuffix}）`;
        } else {
          el.textContent = `320px 高速（先読み ${st.scrubCount.toLocaleString()} / ${st.scrubTotal.toLocaleString()}・${st.scrubStep}f刻み${hwSuffix}）`;
        }
      }, []);

      const paintBitmapToCanvas = useCallback(
        (frameIdx: number, bmp: ImageBitmap, isExact: boolean) => {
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
          lastDrawnIsExactRef.current = isExact;
        },
        []
      );

      const cancelFineSettle = useCallback(() => {
        if (fineSettleTimerRef.current !== null) {
          window.clearTimeout(fineSettleTimerRef.current);
          fineSettleTimerRef.current = null;
        }
      }, []);

      const buffer = useMemo(() => {
        if (!video) return null;
        let buf: FastFrameBuffer | null = null;
        const syncPill = (frame: number) => {
          const el = loadingPillRef.current;
          if (!el) return;
          if (!buf || isPlayingRef.current || isDraggingRef.current) {
            el.dataset.visible = '0';
            return;
          }
          el.dataset.visible = buf.isAheadReady(frame, buf.getDirection())
            ? '0'
            : '1';
        };
        buf = new FastFrameBuffer(
          video,
          (stats) => {
            statsRef.current = stats;
            updateBadgeDom();
            const sig = stats.cachedRanges
              .map((r) => `${r[0]}:${r[1]}`)
              .join(',');
            if (sig !== lastRangesSigRef.current) {
              lastRangesSigRef.current = sig;
              onCachedRangesChangeRef.current?.(stats.cachedRanges);
            }
          },
          (readyFrame, bmp) => {
            if (!buf || isPlayingRef.current) return;
            syncPill(latestFrameRef.current);
            const latest = latestFrameRef.current;
            if (readyFrame === latest) {
              paintBitmapToCanvas(readyFrame, bmp, true);
              return;
            }
            if (lastDrawnIsExactRef.current) return;
            const dir = buf.getDirection();
            const lastDrawn = lastDrawnFrameRef.current;
            const isNotFuture = (readyFrame - latest) * dir <= 0;
            const isCloser =
              lastDrawn === -1 ||
              Math.abs(readyFrame - latest) < Math.abs(lastDrawn - latest);
            const isMonotonic =
              lastDrawn === -1 ||
              (lastDrawn - latest) * dir > 0 ||
              (readyFrame - lastDrawn) * dir > 0;
            if (isNotFuture && isCloser && isMonotonic) {
              paintBitmapToCanvas(readyFrame, bmp, false);
            }
          }
        );
        return buf;
      }, [video, updateBadgeDom, paintBitmapToCanvas]);

      const syncLoadingIndicator = useCallback(
        (frame: number) => {
          const el = loadingPillRef.current;
          if (!el) return;
          if (!buffer || isPlayingRef.current || isDraggingRef.current) {
            el.dataset.visible = '0';
            return;
          }
          el.dataset.visible = buffer.isAheadReady(frame, buffer.getDirection())
            ? '0'
            : '1';
        },
        [buffer]
      );

      useEffect(() => {
        statsRef.current = {
          scrubCount: 0,
          scrubTotal: video
            ? Math.floor((Math.max(1, video.total_frames) - 1) / Math.max(1, video.scrub_step || 1)) + 1
            : 0,
          scrubStep: video ? Math.max(1, video.scrub_step || 1) : 1,
          fineCount: 0,
          dragCount: 0,
          totalFrames: video ? Math.max(1, video.total_frames) : 0,
          ramBytes: 0,
          hwAccel: '',
          cachedRanges: [],
        };
        lastRangesSigRef.current = '';
        updateBadgeDom();
      }, [video, updateBadgeDom]);

      useEffect(() => {
        return () => {
          cancelFineSettle();
          buffer?.dispose();
        };
      }, [buffer, cancelFineSettle]);

      useEffect(() => {
        setUseFrameFallback(false);
        lastRequestedFrameRef.current = -1;
        lastDrawnFrameRef.current = -1;
        lastDrawnIsExactRef.current = false;
        updateBadgeDom();
      }, [video?.token, updateBadgeDom]);

      const showCanvas = Boolean(video && !isPlaying);

      const paintFrame = useCallback(
        (frame: number, delta?: number, isDragging = false) => {
          if (!video || !buffer) return;

          const maxFrame = Math.max(0, video.total_frames - 1);
          const targetFrame = clampFrame(frame, maxFrame);
          latestFrameRef.current = targetFrame;
          lastRequestedFrameRef.current = targetFrame;
          isDraggingRef.current = isDragging;

          cancelFineSettle();
          buffer.notifyMotion(targetFrame, delta, isDragging);
          syncLoadingIndicator(targetFrame);

          if (!showCanvas) return;

          const stepDir =
            delta !== undefined && delta !== 0
              ? delta > 0
                ? 1
                : -1
              : undefined;
          const isFastStepping = delta !== undefined && Math.abs(delta) >= 8;
          const fineDir = stepDir ?? buffer.getDirection();

          const best = buffer.getBestBitmapSync(targetFrame, stepDir);
          if (best) {
            if (best.isExact) {
              if (
                lastDrawnFrameRef.current !== targetFrame ||
                !lastDrawnIsExactRef.current
              ) {
                paintBitmapToCanvas(targetFrame, best.bmp, true);
              }
              if (!isDragging && !isFastStepping) {
                const isSingleStep = delta !== undefined && Math.abs(delta) === 1;
                buffer.scheduleFineFocus(targetFrame, isSingleStep, fineDir);
              }
              return;
            }
            const lastDrawn = lastDrawnFrameRef.current;
            const isCloser =
              lastDrawn === -1 ||
              Math.abs(best.frame - targetFrame) <
                Math.abs(lastDrawn - targetFrame);
            const isMonotonic =
              stepDir === undefined ||
              lastDrawn === -1 ||
              (lastDrawn - targetFrame) * stepDir > 0 ||
              (best.frame - lastDrawn) * stepDir > 0;
            if (isCloser && isMonotonic) {
              paintBitmapToCanvas(best.frame, best.bmp, false);
            }
          }

          if (isDragging) return;

          if (!isFastStepping) {
            const isSingleStep = delta !== undefined && Math.abs(delta) === 1;
            buffer.scheduleFineFocus(targetFrame, isSingleStep, fineDir);
          } else {
            // Only snap to exact 1f frame after user stops moving for 120ms
            fineSettleTimerRef.current = window.setTimeout(() => {
              fineSettleTimerRef.current = null;
              if (!isPlayingRef.current && latestFrameRef.current === targetFrame) {
                buffer.scheduleFineFocus(targetFrame, true, fineDir);
              }
            }, 120);
          }
        },
        [video, buffer, showCanvas, cancelFineSettle, paintBitmapToCanvas, syncLoadingIndicator]
      );

      const notifySeekSettled = useCallback(
        (frame: number) => {
          if (!video || !buffer) return;
          const maxFrame = Math.max(0, video.total_frames - 1);
          const targetFrame = clampFrame(frame, maxFrame);
          isDraggingRef.current = false;
          buffer.flushSeekSettled(targetFrame);
          syncLoadingIndicator(targetFrame);
          buffer.scheduleFineFocus(targetFrame, false, 1);
        },
        [video, buffer, syncLoadingIndicator]
      );

      useImperativeHandle(
        ref,
        () => ({
          paintFrameImmediate: paintFrame,
          notifySeekSettled,
        }),
        [paintFrame, notifySeekSettled]
      );

      useLayoutEffect(() => {
        if (lastRequestedFrameRef.current === currentFrame) {
          return;
        }
        paintFrame(currentFrame);
      }, [currentFrame, paintFrame]);

      // Play / Pause control for HTML5 <video>
      useEffect(() => {
        const el = videoRef.current;
        if (!el || !video || useFrameFallback) return;

        if (isPlaying) {
          cancelFineSettle();
          if (loadingPillRef.current) {
            loadingPillRef.current.dataset.visible = '0';
          }
          el.play().catch(() => {
            onPlaybackEnd();
          });
        } else {
          el.pause();
        }
      }, [isPlaying, video, useFrameFallback, onPlaybackEnd, cancelFineSettle]);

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
            <>
              <div ref={badgeRef} className="stage-mode-badge mono fast">
                320px 高速（先読み準備中...）
              </div>
              <div
                ref={loadingPillRef}
                className="stage-loading-pill mono"
                data-visible="0"
                aria-live="polite"
              >
                <span className="stage-loading-spinner" aria-hidden="true" />
                <span>先読み中...</span>
              </div>
            </>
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
