import React from 'react';
import { Pause, Play, Plus, Redo2, Undo2 } from 'lucide-react';
import { VideoInfo } from '../types/video';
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
  canUndo: boolean;
  canRedo: boolean;
  isExporting: boolean;
  onTogglePlay: () => void;
  onUndo: () => void;
  onRedo: () => void;
  onNewCrop: () => void;
}

export const TransportBar: React.FC<TransportBarProps> = React.memo(({
  video,
  baseStartIso,
  currentFrame,
  isPlaying,
  canUndo,
  canRedo,
  isExporting,
  onTogglePlay,
  onUndo,
  onRedo,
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
          className="btn btn-icon"
          disabled={!video}
          onClick={onTogglePlay}
          title="再生 / 一時停止 (Space)"
          aria-label={isPlaying ? '一時停止' : '再生'}
        >
          {isPlaying ? <Pause size={15} /> : <Play size={15} />}
        </button>

        <div className="transport-divider" />

        <button
          type="button"
          className="btn btn-icon"
          disabled={!video || !canUndo || isExporting}
          onClick={onUndo}
          title="元に戻す (Ctrl+Z)"
          aria-label="元に戻す"
        >
          <Undo2 size={15} />
        </button>

        <button
          type="button"
          className="btn btn-icon"
          disabled={!video || !canRedo || isExporting}
          onClick={onRedo}
          title="やり直す (Ctrl+Y)"
          aria-label="やり直す"
        >
          <Redo2 size={15} />
        </button>
      </div>

      <button
        type="button"
        className="btn btn-primary"
        disabled={!video || isExporting}
        onClick={onNewCrop}
      >
        <Plus size={15} strokeWidth={2} />
        <span>新規クロップ</span>
      </button>
    </div>
  );
});

TransportBar.displayName = 'TransportBar';
