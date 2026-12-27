import React, { useEffect, useRef, useState } from 'react';
import {
  CalendarClock,
  FolderOpen,
  Info,
  RotateCcw,
  Upload,
  X,
} from 'lucide-react';
import { VideoInfo } from '../types/video';
import {
  formatAbsoluteTime,
  formatFileSize,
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
  onResetBaseTime: () => void;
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
  onResetBaseTime,
}) => {
  const [modalOpen, setModalOpen] = useState(false);
  const [draftDateTime, setDraftDateTime] = useState('');
  const [draftMillis, setDraftMillis] = useState('000');
  const folderPathRef = useRef<HTMLDivElement | null>(null);

  // Scroll output folder path to the end so the target folder name is immediately visible
  useEffect(() => {
    const el = folderPathRef.current;
    if (el) {
      el.scrollLeft = el.scrollWidth;
    }
  }, [outputDir]);

  // Close modal cleanly with Escape (capture phase so App shortcut handler doesn't interfere)
  useEffect(() => {
    if (!modalOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        setModalOpen(false);
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [modalOpen]);

  // Close modal if video is removed
  useEffect(() => {
    if (!video && modalOpen) {
      setModalOpen(false);
    }
  }, [video, modalOpen]);

  const openModal = () => {
    const parts = splitIsoForEditor(baseStartIso);
    setDraftDateTime(parts.dateTimeLocal);
    setDraftMillis(parts.millis);
    setModalOpen(true);
  };

  const applyTime = () => {
    const iso = joinEditorToIso(draftDateTime, draftMillis);
    if (iso) {
      onUpdateBaseTime(iso);
    }
    setModalOpen(false);
  };

  const handleResetTime = () => {
    if (!video) return;
    onResetBaseTime();
    const parts = splitIsoForEditor(video.start_time_iso);
    setDraftDateTime(parts.dateTimeLocal);
    setDraftMillis(parts.millis);
  };

  const handleFolderWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    const el = folderPathRef.current;
    if (!el || el.scrollWidth <= el.clientWidth) return;
    if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
      e.preventDefault();
      el.scrollLeft += e.deltaY;
    }
  };

  const formattedBase = video
    ? formatAbsoluteTime(baseStartIso, 0).full
    : '--:--:--.---';

  return (
    <>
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
            <>
              <span className="file-name" title={video.file_path}>
                {video.file_name}
              </span>

              <button
                type="button"
                className="btn meta-trigger-btn"
                onClick={openModal}
                title={`動画メタデータ・基準時刻を確認・設定（現在: ${SOURCE_LABELS[baseTimeSource]}）`}
              >
                <Info size={14} strokeWidth={1.75} />
                <span>メタデータ</span>
                {baseTimeSource !== 'metadata' && (
                  <span
                    className={`meta-status-dot ${baseTimeSource}`}
                    aria-hidden="true"
                  />
                )}
              </button>
            </>
          )}
        </div>

        <div className="top-bar-right">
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
            ref={folderPathRef}
            className="folder-path-pill"
            onWheel={handleFolderWheel}
            title={outputDir || '未選択（右下の出力前に指定してください）'}
          >
            {outputDir || '未選択'}
          </div>
        </div>
      </header>

      {modalOpen && video && (
        <div
          className="modal-backdrop"
          onClick={() => setModalOpen(false)}
          role="presentation"
        >
          <div
            className="meta-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="meta-modal-title"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="meta-modal-header">
              <div className="meta-modal-title-wrap">
                <Info size={16} strokeWidth={1.75} />
                <h2 id="meta-modal-title" className="meta-modal-title">
                  動画メタデータ
                </h2>
              </div>
              <button
                type="button"
                className="btn btn-icon"
                onClick={() => setModalOpen(false)}
                aria-label="閉じる"
              >
                <X size={16} strokeWidth={1.75} />
              </button>
            </div>

            <section className="meta-modal-section">
              <div className="meta-section-title">詳細情報</div>
              <div className="meta-detail-grid">
                <div className="meta-detail-item full">
                  <span className="meta-detail-label">ファイル名</span>
                  <span className="meta-detail-value mono">{video.file_name}</span>
                </div>
                <div className="meta-detail-item full">
                  <span className="meta-detail-label">ファイルパス</span>
                  <span className="meta-detail-value mono meta-path-value">
                    {video.file_path}
                  </span>
                </div>
                <div className="meta-detail-item">
                  <span className="meta-detail-label">ファイルサイズ</span>
                  <span className="meta-detail-value mono">
                    {formatFileSize(video.file_size)}
                  </span>
                </div>
                <div className="meta-detail-item">
                  <span className="meta-detail-label">解像度</span>
                  <span className="meta-detail-value mono">
                    {video.width} × {video.height}
                  </span>
                </div>
                <div className="meta-detail-item">
                  <span className="meta-detail-label">フレームレート</span>
                  <span className="meta-detail-value mono">
                    {Number(video.fps.toFixed(3))} fps ({video.fps_str})
                  </span>
                </div>
                <div className="meta-detail-item">
                  <span className="meta-detail-label">動画の長さ</span>
                  <span className="meta-detail-value mono">
                    {formatRelativeTime(video.duration, video.duration >= 3600)}
                  </span>
                </div>
                <div className="meta-detail-item">
                  <span className="meta-detail-label">総フレーム数</span>
                  <span className="meta-detail-value mono">
                    {video.total_frames.toLocaleString()} f
                  </span>
                </div>
                <div className="meta-detail-item">
                  <span className="meta-detail-label">コーデック</span>
                  <span className="meta-detail-value mono">
                    {(video.codec_name || '不明').toUpperCase()}
                  </span>
                </div>
                <div className="meta-detail-item">
                  <span className="meta-detail-label">音声</span>
                  <span className="meta-detail-value">
                    {video.has_audio ? 'あり' : 'なし'}
                  </span>
                </div>
              </div>
            </section>

            <section className="meta-modal-section">
              <div className="meta-section-header">
                <span className="meta-section-title">
                  <CalendarClock size={14} strokeWidth={1.75} />
                  <span>基準時刻（動画開始時刻）</span>
                </span>
                <span className={`source-tag ${baseTimeSource}`}>
                  {SOURCE_LABELS[baseTimeSource]}
                </span>
              </div>

              <div className="meta-time-current mono">{formattedBase}</div>

              <div className="popover-row" style={{ marginBottom: 0 }}>
                <input
                  type="datetime-local"
                  step="1"
                  className="popover-input"
                  style={{ flex: 1 }}
                  disabled={isExporting}
                  value={draftDateTime}
                  onChange={(e) => setDraftDateTime(e.target.value)}
                />
                <input
                  type="number"
                  min={0}
                  max={999}
                  className="popover-input"
                  style={{ width: 68 }}
                  disabled={isExporting}
                  value={draftMillis}
                  onChange={(e) => setDraftMillis(e.target.value)}
                  aria-label="ミリ秒"
                />
                <span className="mono" style={{ fontSize: 11.5 }}>
                  ms
                </span>
              </div>
            </section>

            <div className="meta-modal-footer">
              <button
                type="button"
                className="btn"
                disabled={isExporting || baseTimeSource !== 'manual'}
                onClick={handleResetTime}
                title="読み込み元の時刻に戻す"
              >
                <RotateCcw size={14} strokeWidth={1.75} />
                <span>元の時刻に戻す</span>
              </button>

              <div className="meta-modal-footer-right">
                <button
                  type="button"
                  className="btn"
                  onClick={() => setModalOpen(false)}
                >
                  閉じる
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={isExporting}
                  onClick={applyTime}
                >
                  反映
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
});

TopBar.displayName = 'TopBar';
