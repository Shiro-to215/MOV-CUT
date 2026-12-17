import {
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
import { PreviewQuality, VideoInfo } from '../types/video';
import { FastFrameBuffer } from '../utils/frameBuffer';
import { clampFrame } from '../utils/timecode';

export interface VideoStageHandle {
  paintFrameImmediate: (frame: number) => void;
}

interface VideoStageProps {
  video: VideoInfo | null;
  currentFrame: number;
  isPlaying: boolean;
  previewQuality: PreviewQuality;
  onFrameSync: (frame: number) => void;
  onPlaybackEnd: () => void;
  onSelectVideo: () => void;
}

type VideoWithVFC = HTMLVideoElement & {
  requestVideoFrameCallback?: (
    cb: (now: number, metadata: { mediaTime: number }) => void
  ) => number;
  cancelVideoFrameCallback?: (handle: number) => void;
};

export const VideoStage = forwardRef<VideoStageHandle, VideoStageProps>(
  (
    {
      video,
      currentFrame,
      isPlaying,
      previewQuality,
      onFrameSync,
      onPlaybackEnd,
      onSelectVideo,
    },
    ref
  ) => {
    const videoRef = useRef<VideoWithVFC | null>(null);
    const canvasRef = useRef<HTMLCanvasElement | null>(null);
    const latestFrameRef = useRef<number>(currentFrame);
    const lastDrawnFrameRef = useRef<number>(-1);
    const [useFrameFallback, setUseFrameFallback] = useState(false);
    const [cacheStats, setCacheStats] = useState<{
      cached: number;
      target: number;
    }>({ cached: 0, target: 0 });

    const frameBuffer = useMemo(
      () =>
        video
          ? new FastFrameBuffer(video, (cached, target) => {
              setCacheStats({ cached, target });
            })
          : null,
      [video]
    );

    useEffect(() => {
      setCacheStats({
        cached: 0,
        target: video ? Math.min(video.total_frames, 10500) : 0,
      });
    }, [video]);

    useEffect(() => {
      return () => {
        frameBuffer?.dispose();
      };
    }, [frameBuffer]);

    useEffect(() => {
      setUseFrameFallback(false);
      lastDrawnFrameRef.current = -1;
    }, [video?.token]);

    const showFastCanvas = Boolean(
      video && previewQuality === 'fast' && !isPlaying
    );

    const paintFrame = useCallback(
      (frame: number) => {
        if (!video || !frameBuffer) return;

        const maxFrame = Math.max(0, video.total_frames - 1);
        const targetFrame = clampFrame(frame, maxFrame);
        latestFrameRef.current = targetFrame;

        if (previewQuality === 'fast') {
          frameBuffer.prefetchAround(targetFrame);
        }

        if (!showFastCanvas) return;

        const canvas = canvasRef.current;
        if (!canvas) return;
        const ctx = canvas.getContext('2d');
        if (!ctx) return;

        const paintBitmap = (frameIdx: number, bmp: ImageBitmap) => {
          if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
            canvas.width = bmp.width;
            canvas.height = bmp.height;
          }
          ctx.drawImage(bmp, 0, 0);
          lastDrawnFrameRef.current = frameIdx;
        };

        const cached = frameBuffer.getBitmapSync(targetFrame);
        if (cached) {
          if (lastDrawnFrameRef.current !== targetFrame) {
            paintBitmap(targetFrame, cached);
          }
        } else {
          frameBuffer.ensureFrame(targetFrame, (readyFrame, bmp) => {
            const latest = latestFrameRef.current;
            const lastDrawn = lastDrawnFrameRef.current;
            const isCloserToTarget =
              lastDrawn === -1 ||
              readyFrame === latest ||
              Math.abs(readyFrame - latest) < Math.abs(lastDrawn - latest);
            if (isCloserToTarget) {
              paintBitmap(readyFrame, bmp);
            }
          });
        }
      },
      [video, frameBuffer, previewQuality, showFastCanvas]
    );

    useImperativeHandle(
      ref,
      () => ({
        paintFrameImmediate: paintFrame,
      }),
      [paintFrame]
    );

    useLayoutEffect(() => {
      paintFrame(currentFrame);
    }, [currentFrame, paintFrame]);

    // Play / Pause control for HTML5 <video>
    useEffect(() => {
      const el = videoRef.current;
      if (!el || !video || useFrameFallback) return;

      if (isPlaying) {
        el.play().catch(() => {
          onPlaybackEnd();
        });
      } else {
        el.pause();
      }
    }, [isPlaying, video, useFrameFallback, onPlaybackEnd]);

    // Seek <video> when paused (only needed when viewing original quality)
    useEffect(() => {
      const el = videoRef.current;
      if (!el || !video || isPlaying || useFrameFallback || showFastCanvas) return;

      const maxFrame = Math.max(0, video.total_frames - 1);
      const targetFrame = clampFrame(currentFrame, maxFrame);
      const targetSec = Math.min(
        Math.max(0, (targetFrame + 0.05) / video.fps),
        Math.max(0, video.duration - 0.001)
      );
      if (Math.abs(el.currentTime - targetSec) > 0.002) {
        el.currentTime = targetSec;
      }
    }, [currentFrame, isPlaying, video, useFrameFallback, showFastCanvas]);

    // Sync <video> time right before play starts if we were in fast canvas mode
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
        const f = clampFrame(Math.floor(mediaTime * video.fps + 0.001), maxFrame);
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

    if (!video) {
      return (
        <section className="video-stage" aria-label="動画プレビュー">
          <div className="video-empty-state">
            <Film size={32} strokeWidth={1.5} />
            <div className="video-empty-title">動画ファイルを読み込んで開始</div>
            <div className="video-empty-desc">
              MOV / MP4 などの長尺動画から必要な区間を切り出し、正確なフレーム数と開始時刻メタデータを保持したまま出力します。
            </div>
            <button type="button" className="btn btn-primary" onClick={onSelectVideo}>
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
      <section className="video-stage" aria-label="動画プレビュー">
        <canvas
          ref={canvasRef}
          className="video-element"
          style={{ display: showFastCanvas ? 'block' : 'none' }}
        />

        {!useFrameFallback ? (
          <video
            ref={videoRef}
            key={video.token}
            className="video-element"
            style={{ display: showFastCanvas ? 'none' : 'block' }}
            src={video.video_url}
            preload="auto"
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
            style={{ display: showFastCanvas ? 'none' : 'block' }}
            src={fallbackSrc}
            alt={`Frame ${currentFrame}`}
          />
        )}

        {showFastCanvas ? (
          <div className="stage-mode-badge fast mono">
            {cacheStats.target > 0 && cacheStats.cached >= cacheStats.target
              ? `256px モノクロ高速（${cacheStats.target.toLocaleString()}f キャッシュ済）`
              : `256px モノクロ高速（先読み ${cacheStats.cached.toLocaleString()} / ${cacheStats.target.toLocaleString()}f）`}
          </div>
        ) : useFrameFallback ? (
          <div className="stage-mode-badge">
            フレーム画像プレビュー（出力は元画質）
          </div>
        ) : null}
      </section>
    );
  }
);

VideoStage.displayName = 'VideoStage';
