import React from 'react';
import { Download, FolderCheck, Trash2 } from 'lucide-react';
import { Clip, ExportProgressState, VideoInfo } from '../types/video';
import {
  formatAbsoluteTime,
  formatRelativeTime,
  frameToSeconds,
} from '../utils/timecode';

interface ClipSidebarProps {
  video: VideoInfo | null;
  baseStartIso: string;
  clips: Clip[];
  selectedClipId: string | null;
  outputDir: string;
  exportState: ExportProgressState | null;
  onSelectClip: (clipId: string) => void;
  onRenameClip: (clipId: string, name: string) => void;
  onRenameClipStart?: () => void;
  onRenameClipEnd?: () => void;
  onResetClipName?: (clipId: string) => void;
  onDeleteClip: (clipId: string) => void;
  onExportAll: () => void;
  onOpenOutputFolder: () => void;
}

export const ClipSidebar: React.FC<ClipSidebarProps> = React.memo(({
  video,
  baseStartIso,
  clips,
  selectedClipId,
  outputDir,
  exportState,
  onSelectClip,
  onRenameClip,
  onRenameClipStart,
  onRenameClipEnd,
  onResetClipName,
  onDeleteClip,
  onExportAll,
  onOpenOutputFolder,
}) => {
  const fps = video?.fps ?? 30;
  const isExporting = Boolean(exportState?.running);

  const totalClips = exportState?.total ?? 0;
  const completedClips = exportState?.completed ?? 0;
  const resultsList = Object.values(exportState?.results ?? {});
  const overallPct =
    totalClips > 0
      ? Math.min(
          100,
          Math.round(
            (resultsList.reduce(
              (acc, r) =>
                acc +
                (r.status === 'done' || r.status === 'error'
                  ? 1
                  : r.progress ?? 0),
              0
            ) /
              totalClips) *
              100
          )
        )
      : 0;

  const hasFinishedAny =
    !isExporting &&
    Boolean(exportState) &&
    Object.values(exportState?.results ?? {}).some((r) => r.status === 'done');

  return (
    <aside className="clip-sidebar" aria-label="クリップ一覧">
      <div className="sidebar-header">
        <span className="sidebar-title">クリップ一覧</span>
        <span className="sidebar-count">{clips.length} 件</span>
      </div>

      <div className="clip-list">
        {clips.length === 0 ? (
          <div className="clip-empty-note">
            動画を読み込んだあと、切り出したい位置で「新規クロップ」を押すとここに追加されます。名前は直接編集できます。
          </div>
        ) : (
          clips.map((clip) => {
            const startSec = frameToSeconds(clip.startFrame, fps);
            const endSec = frameToSeconds(clip.endFrame + 1, fps);
            const frameCount = clip.endFrame - clip.startFrame + 1;
            const absStart = video
              ? formatAbsoluteTime(baseStartIso, startSec).timeOnly
              : '--:--:--.---';
            const res = exportState?.results?.[clip.id];
            const isSelected = clip.id === selectedClipId;

            return (
              <div
                key={clip.id}
                className={`clip-row ${isSelected ? 'selected' : ''}`}
                onClick={() => onSelectClip(clip.id)}
              >
                <div className="clip-row-top">
                  <input
                    type="text"
                    className="clip-name-input"
                    value={clip.name}
                    disabled={isExporting}
                    aria-label="クリップ名"
                    onClick={(e) => e.stopPropagation()}
                    onFocus={() => onRenameClipStart?.()}
                    onChange={(e) => onRenameClip(clip.id, e.target.value)}
                    onBlur={(e) => {
                      if (!e.target.value.trim()) {
                        onResetClipName?.(clip.id);
                      }
                      onRenameClipEnd?.();
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === 'Escape') {
                        e.currentTarget.blur();
                      }
                    }}
                  />

                  <button
                    type="button"
                    className="clip-delete-btn"
                    disabled={isExporting}
                    title="このクリップを削除"
                    aria-label={`${clip.name} を削除`}
                    onClick={(e) => {
                      e.stopPropagation();
                      onDeleteClip(clip.id);
                    }}
                  >
                    <Trash2 size={14} strokeWidth={1.75} />
                  </button>
                </div>

                <div className="clip-row-meta">
                  <span>
                    {formatRelativeTime(startSec)} ~ {formatRelativeTime(endSec)}
                  </span>
                  <span>{frameCount} f</span>
                </div>

                <div className="clip-row-abs">
                  <span className="mono">開始 {absStart}</span>
                  {res?.status === 'done' && (
                    <span className="clip-status-badge done">
                      出力済 ({res.frame_count}f)
                    </span>
                  )}
                  {res?.status === 'exporting' && (
                    <span className="clip-status-badge exporting">
                      {Math.round((res.progress ?? 0) * 100)}%
                    </span>
                  )}
                  {res?.status === 'error' && (
                    <span
                      className="clip-status-badge error"
                      title={res.error || 'エラー'}
                    >
                      失敗
                    </span>
                  )}
                </div>
              </div>
            );
          })
        )}
      </div>

      <div className="sidebar-footer">
        {exportState?.error && (
          <div className="error-banner">{exportState.error}</div>
        )}

        {(isExporting || hasFinishedAny) && totalClips > 0 && (
          <div className="export-progress-wrap">
            <div className="export-progress-track">
              <div
                className="export-progress-fill"
                style={{ width: `${overallPct}%` }}
              />
            </div>
            <div className="export-progress-text mono">
              <span>
                {isExporting ? '書き出し中...' : '書き出し完了'}
              </span>
              <span>
                {completedClips} / {totalClips} ({overallPct}%)
              </span>
            </div>
          </div>
        )}

        {!outputDir && clips.length > 0 && (
          <div className="export-hint">
            上部の「出力フォルダ」から保存先を指定してください。
          </div>
        )}

        <div className="export-actions">
          <button
            type="button"
            className="btn btn-primary"
            disabled={!video || clips.length === 0 || !outputDir || isExporting}
            onClick={onExportAll}
          >
            <Download size={15} strokeWidth={1.75} />
            <span>{isExporting ? '出力中...' : 'すべて出力'}</span>
          </button>

          {hasFinishedAny && outputDir && (
            <button
              type="button"
              className="btn"
              onClick={onOpenOutputFolder}
              title="出力フォルダを開く"
            >
              <FolderCheck size={15} strokeWidth={1.75} />
              <span>開く</span>
            </button>
          )}
        </div>
      </div>
    </aside>
  );
});

ClipSidebar.displayName = 'ClipSidebar';
