import React from 'react';
import { Pause, Play, Plus } from 'lucide-react';
import { PreviewQuality, VideoInfo } from '../types/video';
import {
  formatAbsoluteTime,
  formatRelativeTime,
  frameToSeconds,
} from '../utils/timecode';

interface TransportBarProps {
  video: VideoInfo | null;
  baseStartIso: string;
  currentFrame: number;
  isPlaying: boolean;
  previewQuality: PreviewQuality;
  autoHqOnStop: boolean;
  hasSelectedClip: boolean;
  onTogglePlay: () => void;
  onStepFrames: (delta: number) => void;
  onChangePreviewQuality: (quality: PreviewQuality) => void;
  onToggleAutoHqOnStop: () => void;
  onSetInFromPlayhead: () => void;
  onSetOutFromPlayhead: () => void;
  onNewCrop: () => void;
}

export const TransportBar: React.FC<TransportBarProps> = React.memo(({
  video,
  baseStartIso,
  currentFrame,
  isPlaying,
  previewQuality,
  autoHqOnStop,
  hasSelectedClip,
  onTogglePlay,
  onStepFrames,
  onChangePreviewQuality,
  onToggleAutoHqOnStop,
  onSetInFromPlayhead,
  onSetOutFromPlayhead,
  onNewCrop,
}) => {
  const fps = video?.fps ?? 30;
  const maxFrame = video ? Math.max(0, video.total_frames - 1) : 0;
  const elapsedSec = frameToSeconds(currentFrame, fps);
  const absTime = video
    ? formatAbsoluteTime(baseStartIso, elapsedSec).timeOnly
    : '--:--:--.---';

  return (
    <div className="transport-bar">
      <div className="readout-group">
        <div className="readout-cell">
          <span className="readout-label">フレーム</span>
          <span className="readout-value accent">
            {video ? `${currentFrame.toLocaleString()} / ${maxFrame.toLocaleString()}` : '-- / --'}
          </span>
        </div>

        <div className="readout-cell">
          <span className="readout-label">経過時刻</span>
          <span className="readout-value">
            {video ? formatRelativeTime(elapsedSec, video.duration >= 3600) : '--:--.---'}
          </span>
        </div>

        <div className="readout-cell">
          <span className="readout-label">絶対時刻（開始＋経過）</span>
          <span className="readout-value">{absTime}</span>
        </div>
      </div>

      <div className="transport-controls">
        <button
          type="button"
          className="btn btn-step"
          disabled={!video}
          onClick={() => onStepFrames(-10)}
          title="10フレーム戻る (Shift + ←)"
        >
          -10f
        </button>
        <button
          type="button"
          className="btn btn-step"
          disabled={!video}
          onClick={() => onStepFrames(-1)}
          title="1フレーム戻る (←)"
        >
          -1f
        </button>

        <button
          type="button"
          className="btn btn-icon"
          disabled={!video}
          onClick={onTogglePlay}
          title="再生 / 一時停止 (Space)"
          aria-label={isPlaying ? '一時停止' : '再生'}
        >
          {isPlaying ? <Pause size={15} /> : <Play size={15} />}
        </button>

        <button
          type="button"
          className="btn btn-step"
          disabled={!video}
          onClick={() => onStepFrames(1)}
          title="1フレーム進む (→)"
        >
          +1f
        </button>
        <button
          type="button"
          className="btn btn-step"
          disabled={!video}
          onClick={() => onStepFrames(10)}
          title="10フレーム進む (Shift + →)"
        >
          +10f
        </button>

        <div className="transport-divider" />

        <button
          type="button"
          className="btn btn-step btn-recessed"
          disabled={!video || !hasSelectedClip}
          onClick={onSetInFromPlayhead}
          title="現在位置を選択クリップの開始位置に設定 (I)"
        >
          開始 I
        </button>
        <button
          type="button"
          className="btn btn-step btn-recessed"
          disabled={!video || !hasSelectedClip}
          onClick={onSetOutFromPlayhead}
          title="現在位置を選択クリップの終了位置に設定 (O)"
        >
          終了 O
        </button>

        <div className="transport-divider" />

        <div
          className="range-segmented"
          role="group"
          aria-label="プレビュー画質切替"
        >
          <button
            type="button"
            className={`range-seg-btn ${
              previewQuality === 'fast' ? 'active' : ''
            }`}
            disabled={!video}
            onClick={() => onChangePreviewQuality('fast')}
            title="320px カラー全尺超高速キャッシュ（出力は元画質）"
          >
            高速
          </button>
          <button
            type="button"
            className={`range-seg-btn ${
              previewQuality === 'original' ? 'active' : ''
            }`}
            disabled={!video}
            onClick={() => onChangePreviewQuality('original')}
            title="元画質カラー先読みキャッシュ（移動中は320px高速ハイブリッド）"
          >
            元画質
          </button>
        </div>

        {previewQuality === 'fast' && (
          <button
            type="button"
            className={`btn btn-step ${autoHqOnStop ? 'btn-recessed' : ''}`}
            disabled={!video}
            onClick={onToggleAutoHqOnStop}
            aria-pressed={autoHqOnStop}
            title="停止時に現在の1フレームだけを自動で元画質にくっきり表示（移動中のラグゼロ）"
            style={
              autoHqOnStop
                ? {
                    borderColor: 'var(--accent-primary)',
                    color: 'var(--accent-primary)',
                  }
                : undefined
            }
          >
            停止時くっきり
          </button>
        )}
      </div>

      <button
        type="button"
        className="btn btn-primary"
        disabled={!video}
        onClick={onNewCrop}
      >
        <Plus size={15} strokeWidth={2} />
        <span>新規クロップ</span>
      </button>
    </div>
  );
});

TransportBar.displayName = 'TransportBar';
