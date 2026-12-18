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
    const lastDrawnQualityRef = useRef<PreviewQuality | null>(null);
    const activeQualityRef = useRef<PreviewQuality>(previewQuality);
    activeQualityRef.current = previewQuality;
    const [useFrameFallback, setUseFrameFallback] = useState(false);
    const [fastStats, setFastStats] = useState<{
      cached: number;
      target: number;
    }>({ cached: 0, target: 0 });
    const [hqStats, setHqStats] = useState<{
      cached: number;
      target: number;
    }>({ cached: 0, target: 0 });

    const buffers = useMemo(() => {
      if (!video) return null;
      return {
        fast: new FastFrameBuffer(video, 'fast', (cached, target) => {
          setFastStats({ cached, target });
        }),
        original: new FastFrameBuffer(video, 'original', (cached, target) => {
          setHqStats({ cached, target });
        }),
      };
    }, [video]);

    useEffect(() => {
      setFastStats({
        cached: 0,
        target: video ? Math.min(video.total_frames, 10500) : 0,
      });
      setHqStats({
        cached: 0,
        target: video ? Math.min(video.total_frames, 240) : 0,
      });
    }, [video]);

    useEffect(() => {
      return () => {
        buffers?.fast.dispose();
        buffers?.original.dispose();
      };
    }, [buffers]);

    useEffect(() => {
      setUseFrameFallback(false);
      lastDrawnFrameRef.current = -1;
      lastDrawnQualityRef.current = null;
    }, [video?.token]);

    // Release inactive quality GPU/RAM resources when switching preview mode
    useEffect(() => {
      if (!buffers) return;
      if (previewQuality === 'fast') {
        buffers.original.releaseMemory();
      } else {
        buffers.fast.pauseBackgroundPull();
        buffers.fast.releaseBitmaps();
      }
      lastDrawnFrameRef.current = -1;
    }, [buffers, previewQuality]);

    const activeBuffer = buffers ? buffers[previewQuality] : null;
    const showCanvas = Boolean(video && !isPlaying);

    const paintFrame = useCallback(
      (frame: number) => {
        if (!video || !activeBuffer) return;

        const maxFrame = Math.max(0, video.total_frames - 1);
        const targetFrame = clampFrame(frame, maxFrame);
        latestFrameRef.current = targetFrame;

        activeBuffer.prefetchAround(targetFrame);

        if (!showCanvas) return;

        const canvas = canvasRef.current;
        if (!canvas) return;
        const ctx = canvas.getContext('2d');
        if (!ctx) return;

        const qualityAtRequest = previewQuality;

        const paintBitmap = (frameIdx: number, bmp: ImageBitmap) => {
          if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
            canvas.width = bmp.width;
            canvas.height = bmp.height;
          }
          ctx.drawImage(bmp, 0, 0);
          lastDrawnFrameRef.current = frameIdx;
          lastDrawnQualityRef.current = qualityAtRequest;
        };

        const cached = activeBuffer.getBitmapSync(targetFrame);
        if (cached) {
          if (
            lastDrawnFrameRef.current !== targetFrame ||
            lastDrawnQualityRef.current !== qualityAtRequest
          ) {
            paintBitmap(targetFrame, cached);
          }
        } else {
          activeBuffer.ensureFrame(targetFrame, (readyFrame, bmp) => {
            if (activeQualityRef.current !== qualityAtRequest) return;
            if (lastDrawnQualityRef.current !== qualityAtRequest) {
              // Always accept first frame after switching quality
              if (readyFrame === latestFrameRef.current || lastDrawnFrameRef.current === -1) {
                paintBitmap(readyFrame, bmp);
                return;
              }
            }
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
      [video, activeBuffer, previewQuality, showCanvas]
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

    const activeStats = previewQuality === 'fast' ? fastStats : hqStats;
    const badgeLabel =
      previewQuality === 'fast'
        ? activeStats.target > 0 && activeStats.cached >= activeStats.target
          ? `256px モノクロ高速（${activeStats.target.toLocaleString()}f キャッシュ済）`
          : `256px モノクロ高速（先読み ${activeStats.cached.toLocaleString()} / ${activeStats.target.toLocaleString()}f）`
        : activeStats.target > 0 && activeStats.cached >= activeStats.target
          ? `元画質キャッシュ（${activeStats.target.toLocaleString()}f キャッシュ済）`
          : `元画質キャッシュ（先読み ${activeStats.cached.toLocaleString()} / ${activeStats.target.toLocaleString()}f）`;

    return (
      <section className="video-stage" aria-label="動画プレビュー">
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
            className={`stage-mode-badge mono ${
              previewQuality === 'fast' ? 'fast' : ''
            }`}
          >
            {badgeLabel}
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
