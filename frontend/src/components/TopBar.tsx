import React, { useState } from 'react';
import { CalendarClock, FolderOpen, Upload } from 'lucide-react';
import { VideoInfo } from '../types/video';
import {
  formatAbsoluteTime,
  formatRelativeTime,
  joinEditorToIso,
  splitIsoForEditor,
} from '../utils/timecode';

interface TopBarProps {
  video: VideoInfo | null;
  baseStartIso: string;
  baseTimeSource: 'metadata' | 'mtime' | 'manual';
  outputDir: string;
  isExporting: boolean;
  onSelectVideo: () => void;
  onSelectOutputFolder: () => void;
  onUpdateBaseTime: (newIso: string) => void;
}

const SOURCE_LABELS: Record<'metadata' | 'mtime' | 'manual', string> = {
  metadata: 'メタデータ',
  mtime: '更新日時',
  manual: '手動設定',
};

export const TopBar: React.FC<TopBarProps> = React.memo(({
  video,
  baseStartIso,
  baseTimeSource,
  outputDir,
  isExporting,
  onSelectVideo,
  onSelectOutputFolder,
  onUpdateBaseTime,
}) => {
  const [editingTime, setEditingTime] = useState(false);
  const [draftDateTime, setDraftDateTime] = useState('');
  const [draftMillis, setDraftMillis] = useState('000');

  const openEditor = () => {
    const parts = splitIsoForEditor(baseStartIso);
    setDraftDateTime(parts.dateTimeLocal);
    setDraftMillis(parts.millis);
    setEditingTime(true);
  };

  const applyTime = () => {
    const iso = joinEditorToIso(draftDateTime, draftMillis);
    if (iso) {
      onUpdateBaseTime(iso);
    }
    setEditingTime(false);
  };

  const formattedBase = video
    ? formatAbsoluteTime(baseStartIso, 0).full
    : '--:--:--.---';

  return (
    <header className="top-bar">
      <div className="top-bar-left">
        <div className="app-brand">
          <span className="app-brand-mark" aria-hidden="true" />
          <span>MOV-CUT</span>
        </div>

        <button
          type="button"
          className="btn btn-primary"
          onClick={onSelectVideo}
          disabled={isExporting}
        >
          <Upload size={15} strokeWidth={1.75} />
          <span>ファイル入力</span>
        </button>

        {video && (
          <div className="file-meta-strip">
            <span className="file-name" title={video.file_path}>
              {video.file_name}
            </span>
            <span className="spec-chip mono">
              {video.width}×{video.height}
            </span>
            <span className="spec-chip mono">
              {Number(video.fps.toFixed(3))} fps
            </span>
            <span className="spec-chip mono">
              {formatRelativeTime(video.duration)}
            </span>
          </div>
        )}
      </div>

      <div className="top-bar-right">
        {video && (
          <div className="base-time-box">
            <button
              type="button"
              className="base-time-trigger"
              onClick={() => (editingTime ? setEditingTime(false) : openEditor())}
              title="元動画の開始時刻（クリックして手動補正）"
            >
              <CalendarClock size={14} strokeWidth={1.75} />
              <span>基準時刻</span>
              <span className="mono">{formattedBase}</span>
              <span className={`source-tag ${baseTimeSource}`}>
                {SOURCE_LABELS[baseTimeSource]}
              </span>
            </button>

            {editingTime && (
              <div className="popover-panel" role="dialog" aria-label="基準時刻の補正">
                <div className="popover-title">動画開始時刻を手動補正</div>
                <div className="popover-row">
                  <input
                    type="datetime-local"
                    step="1"
                    className="popover-input"
                    style={{ flex: 1 }}
                    value={draftDateTime}
                    onChange={(e) => setDraftDateTime(e.target.value)}
                  />
                  <input
                    type="number"
                    min={0}
                    max={999}
                    className="popover-input"
                    style={{ width: 64 }}
                    value={draftMillis}
                    onChange={(e) => setDraftMillis(e.target.value)}
                    aria-label="ミリ秒"
                  />
                  <span className="mono" style={{ fontSize: 11 }}>
                    ms
                  </span>
                </div>
                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 6 }}>
                  <button
                    type="button"
                    className="btn"
                    onClick={() => setEditingTime(false)}
                  >
                    キャンセル
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={applyTime}
                  >
                    反映
                  </button>
                </div>
              </div>
            )}
          </div>
        )}

        <button
          type="button"
          className="btn"
          onClick={onSelectOutputFolder}
          disabled={isExporting}
        >
          <FolderOpen size={15} strokeWidth={1.75} />
          <span>出力フォルダ</span>
        </button>

        <div
          className="folder-path-pill"
          title={outputDir || '未選択（右下の出力前に指定してください）'}
        >
          {outputDir || '未選択'}
        </div>
      </div>
    </header>
  );
});

TopBar.displayName = 'TopBar';
