import React, { useEffect, useMemo, useRef } from 'react';
import { Clip, HandleFocus, VideoInfo, WindowPreset } from '../types/video';
import {
  clampFrame,
  formatRulerTick,
  frameToSeconds,
  secondsToFrame,
} from '../utils/timecode';

interface TimelineDeckProps {
  video: VideoInfo | null;
  clips: Clip[];
  selectedClipId: string | null;
  focusedHandle: HandleFocus;
  currentFrame: number;
  presets: WindowPreset[];
  selectedPresetId: string;
  viewportStartSec: number;
  cachedRanges: Array<[number, number]>;
  onSelectPreset: (presetId: string) => void;
  onChangeViewportStart: (startSec: number) => void;
  onSeekFrame: (frame: number, isDragging?: boolean) => void;
  onSeekSettled?: (frame: number) => void;
  onStepFrames: (delta: number) => void;
  onSelectClip: (clipId: string) => void;
  onFocusHandle: (handle: HandleFocus) => void;
  onUpdateClipRange: (
    clipId: string,
    startFrame: number,
    endFrame: number,
    recordMode?: 'drag' | 'key' | 'immediate'
  ) => void;
  onClipDragStart?: () => void;
  onClipDragEnd?: () => void;
}

type DragMode =
  | { kind: 'playhead' }
  | { kind: 'in'; clipId: string }
  | { kind: 'out'; clipId: string }
  | null;

const TICK_STEPS = [0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600];

function chooseTickStep(spanSec: number): { minor: number; majorEvery: number } {
  const targetTicks = 8;
  const raw = Math.max(0.05, spanSec / targetTicks);
  const step = TICK_STEPS.find((s) => s >= raw) ?? 600;
  return { minor: step, majorEvery: 2 };
}

export const TimelineDeck: React.FC<TimelineDeckProps> = React.memo(({
  video,
  clips,
  selectedClipId,
  focusedHandle,
  currentFrame,
  presets,
  selectedPresetId,
  viewportStartSec,
  cachedRanges,
  onSelectPreset,
  onChangeViewportStart,
  onSeekFrame,
  onSeekSettled,
  onStepFrames,
  onSelectClip,
  onFocusHandle,
  onUpdateClipRange,
  onClipDragStart,
  onClipDragEnd,
}) => {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const overviewRef = useRef<HTMLDivElement | null>(null);
  const dragModeRef = useRef<DragMode>(null);
  const pendingDragRef = useRef<{ clientX: number; mode: DragMode } | null>(null);
  const dragRafRef = useRef<number | null>(null);
  const overviewDragRef = useRef<{ offsetRatio: number } | null>(null);

  useEffect(() => {
    return () => {
      if (dragRafRef.current !== null) {
        cancelAnimationFrame(dragRafRef.current);
      }
    };
  }, []);

  const fps = video?.fps ?? 30;
  const durationSec = video ? Math.max(0.1, video.duration) : 10;
  const maxFrame = video ? Math.max(0, video.total_frames - 1) : 0;

  const activePreset =
    presets.find((p) => p.id === selectedPresetId) ??
    presets[presets.length - 1];
  const windowSec = activePreset
    ? Math.min(durationSec, activePreset.sec)
    : durationSec;
  const isFullView = !activePreset || activePreset.isFull || windowSec >= durationSec - 0.001;

  const visStart = isFullView
    ? 0
    : Math.max(0, Math.min(durationSec - windowSec, viewportStartSec));
  const visEnd = isFullView ? durationSec : visStart + windowSec;

  const selectedClip = clips.find((c) => c.id === selectedClipId) ?? null;

  const secToPct = (sec: number): number => {
    const span = Math.max(0.0001, visEnd - visStart);
    return ((sec - visStart) / span) * 100;
  };

  const clientXToFrame = (clientX: number): number => {
    const el = viewportRef.current;
    if (!el) return currentFrame;
    const rect = el.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const sec = visStart + ratio * (visEnd - visStart);
    return secondsToFrame(sec, fps, maxFrame);
  };

  const applyDragAt = (clientX: number, mode: DragMode) => {
    if (!video || !mode) return;
    const frame = clientXToFrame(clientX);

    if (mode.kind === 'playhead') {
      onSeekFrame(frame, true);
      return;
    }

    const target = clips.find((c) => c.id === mode.clipId);
    if (!target) return;

    if (mode.kind === 'in') {
      const nextStart = Math.min(frame, target.endFrame);
      onUpdateClipRange(target.id, nextStart, target.endFrame, 'drag');
      onSeekFrame(nextStart, true);
    } else if (mode.kind === 'out') {
      const nextEnd = Math.max(frame, target.startFrame);
      onUpdateClipRange(target.id, target.startFrame, nextEnd, 'drag');
      onSeekFrame(nextEnd, true);
    }
  };

  const scheduleDragApply = (clientX: number, mode: DragMode) => {
    pendingDragRef.current = { clientX, mode };
    if (dragRafRef.current !== null) return;
    dragRafRef.current = requestAnimationFrame(() => {
      dragRafRef.current = null;
      const pending = pendingDragRef.current;
      pendingDragRef.current = null;
      if (pending && pending.mode) {
        applyDragAt(pending.clientX, pending.mode);
      }
    });
  };

  const handleViewportPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!video || e.button !== 0) return;
    onFocusHandle(null);
    dragModeRef.current = { kind: 'playhead' };
    e.currentTarget.setPointerCapture(e.pointerId);
    applyDragAt(e.clientX, dragModeRef.current);
  };

  const handleViewportPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!dragModeRef.current) return;
    scheduleDragApply(e.clientX, dragModeRef.current);
  };

  const handleViewportPointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (dragModeRef.current) {
      if (dragRafRef.current !== null) {
        cancelAnimationFrame(dragRafRef.current);
        dragRafRef.current = null;
      }
      if (pendingDragRef.current) {
        applyDragAt(pendingDragRef.current.clientX, dragModeRef.current);
        pendingDragRef.current = null;
      }
      dragModeRef.current = null;
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
      onClipDragEnd?.();
      onSeekSettled?.(clientXToFrame(e.clientX));
    }
  };

  const handleCaliperPointerDown = (
    e: React.PointerEvent<HTMLButtonElement>,
    clip: Clip,
    kind: 'in' | 'out'
  ) => {
    if (!video || e.button !== 0) return;
    e.stopPropagation();
    onSelectClip(clip.id);
    onFocusHandle(kind);
    onClipDragStart?.();
    dragModeRef.current = { kind, clipId: clip.id };
    e.currentTarget.setPointerCapture(e.pointerId);
    onSeekFrame(kind === 'in' ? clip.startFrame : clip.endFrame);
  };

  const handleCaliperPointerMove = (e: React.PointerEvent<HTMLButtonElement>) => {
    if (!dragModeRef.current) return;
    e.stopPropagation();
    scheduleDragApply(e.clientX, dragModeRef.current);
  };

  const handleCaliperPointerUp = (e: React.PointerEvent<HTMLButtonElement>) => {
    if (dragModeRef.current) {
      e.stopPropagation();
      if (dragRafRef.current !== null) {
        cancelAnimationFrame(dragRafRef.current);
        dragRafRef.current = null;
      }
      if (pendingDragRef.current) {
        applyDragAt(pendingDragRef.current.clientX, dragModeRef.current);
        pendingDragRef.current = null;
      }
      dragModeRef.current = null;
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
      onClipDragEnd?.();
      onSeekSettled?.(clientXToFrame(e.clientX));
    }
  };

  const handleWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    if (!video) return;
    const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
    if (delta === 0) return;
    e.preventDefault();
    if (isFullView) {
      const magnitude = e.ctrlKey ? 20 : e.shiftKey ? 10 : 1;
      onStepFrames(Math.sign(delta) * magnitude);
      return;
    }
    const shift = Math.sign(delta) * windowSec * 0.15;
    const nextStart = Math.max(
      0,
      Math.min(durationSec - windowSec, visStart + shift)
    );
    onChangeViewportStart(nextStart);
  };

  // Overview pan bar dragging
  const updateOverviewAt = (clientX: number, offsetRatio: number) => {
    const el = overviewRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const clickRatio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const desiredStartRatio = clickRatio - offsetRatio;
    const nextStart = Math.max(
      0,
      Math.min(durationSec - windowSec, desiredStartRatio * durationSec)
    );
    onChangeViewportStart(nextStart);
  };

  const handleOverviewPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!video || isFullView || e.button !== 0) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const clickRatio = (e.clientX - rect.left) / rect.width;
    const thumbStartRatio = visStart / durationSec;
    const thumbWidthRatio = windowSec / durationSec;

    const insideThumb =
      clickRatio >= thumbStartRatio &&
      clickRatio <= thumbStartRatio + thumbWidthRatio;
    const offsetRatio = insideThumb
      ? clickRatio - thumbStartRatio
      : thumbWidthRatio / 2;

    overviewDragRef.current = { offsetRatio };
    e.currentTarget.setPointerCapture(e.pointerId);
    updateOverviewAt(e.clientX, offsetRatio);
  };

  const handleOverviewPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!overviewDragRef.current) return;
    updateOverviewAt(e.clientX, overviewDragRef.current.offsetRatio);
  };

  const handleOverviewPointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (overviewDragRef.current) {
      overviewDragRef.current = null;
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    }
  };

  const ticks = useMemo(() => {
    if (!video) return [];
    const span = visEnd - visStart;
    const { minor, majorEvery } = chooseTickStep(span);
    const firstIndex = Math.ceil(visStart / minor);
    const lastIndex = Math.floor(visEnd / minor);
    const list: Array<{ sec: number; pct: number; major: boolean; label: string }> =
      [];
    for (let idx = firstIndex; idx <= lastIndex; idx += 1) {
      const sec = idx * minor;
      const major = idx % majorEvery === 0;
      list.push({
        sec,
        pct: ((sec - visStart) / Math.max(0.0001, span)) * 100,
        major,
        label: major ? formatRulerTick(sec, span) : '',
      });
    }
    return list;
  }, [video, visStart, visEnd]);

  const playheadSec = frameToSeconds(clampFrame(currentFrame, maxFrame), fps);
  const playheadPct = secToPct(playheadSec);
  const playheadVisible = playheadPct >= -0.5 && playheadPct <= 100.5;

  return (
    <section className="timeline-deck" aria-label="タイムライン">
      <div className="timeline-header">
        <div className="timeline-status">
          {focusedHandle && selectedClip ? (
            <button
              type="button"
              className="handle-focus-pill"
              onClick={() => onFocusHandle(null)}
              title="クリックして再生ヘッド操作に戻す"
            >
              <span>
                {focusedHandle === 'in' ? '開始ハンドル選択中' : '終了ハンドル選択中'}
              </span>
              <span className="mono">
                ({focusedHandle === 'in' ? selectedClip.startFrame : selectedClip.endFrame}f)
              </span>
              <span>— 矢印キーで直接調整</span>
            </button>
          ) : selectedClip ? (
            <span>
              選択中 <strong className="mono">{selectedClip.name}</strong>：
              <span className="mono">
                {selectedClip.startFrame}f ~ {selectedClip.endFrame}f (
                {selectedClip.endFrame - selectedClip.startFrame + 1}f)
              </span>
            </span>
          ) : (
            <span>矢印キーで1f移動（Shiftで10f / Ctrlで20f）</span>
          )}
        </div>

        {video && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <span style={{ fontSize: 11.5, color: 'var(--ink-secondary)' }}>
              表示範囲
            </span>
            <div className="range-segmented" role="group" aria-label="タイムライン表示範囲">
              {presets.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  className={`range-seg-btn ${
                    preset.id === activePreset?.id ? 'active' : ''
                  }`}
                  onClick={() => onSelectPreset(preset.id)}
                >
                  {preset.label}
                </button>
              ))}
            </div>
          </div>
        )}
      </div>

      <div
        ref={viewportRef}
        className="timeline-viewport"
        onPointerDown={handleViewportPointerDown}
        onPointerMove={handleViewportPointerMove}
        onPointerUp={handleViewportPointerUp}
        onWheel={handleWheel}
      >
        <div className="timeline-ruler">
          {ticks.map((t) => (
            <div
              key={t.sec.toFixed(4)}
              className={`ruler-tick ${t.major ? 'major' : ''}`}
              style={{ left: `${t.pct}%` }}
            >
              {t.label && <span className="ruler-tick-label">{t.label}</span>}
            </div>
          ))}
        </div>

        <div className="timeline-tracks">
          {video &&
            clips.map((clip) => {
              const startSec = frameToSeconds(clip.startFrame, fps);
              const endSec = frameToSeconds(clip.endFrame + 1, fps);
              if (endSec < visStart || startSec > visEnd) return null;

              const leftPct = Math.max(0, secToPct(startSec));
              const rightPct = Math.min(100, secToPct(endSec));
              const widthPct = Math.max(0.25, rightPct - leftPct);
              const isSelected = clip.id === selectedClipId;

              const inPct = secToPct(startSec);
              const outPct = secToPct(endSec);

              return (
                <React.Fragment key={clip.id}>
                  <div
                    className={`clip-band ${isSelected ? 'selected' : ''}`}
                    style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                    onPointerDown={(e) => {
                      if (e.button !== 0) return;
                      e.stopPropagation();
                      if (!isSelected) {
                        onSelectClip(clip.id);
                        onFocusHandle(null);
                        onSeekFrame(clip.startFrame);
                      } else {
                        // Clicking inside selected band scrubs playhead cleanly
                        onFocusHandle(null);
                        dragModeRef.current = { kind: 'playhead' };
                        viewportRef.current?.setPointerCapture(e.pointerId);
                        applyDragAt(e.clientX, dragModeRef.current);
                      }
                    }}
                    title={`${clip.name} (${clip.startFrame}f ~ ${clip.endFrame}f)`}
                  >
                    <span className="clip-band-label">{clip.name}</span>
                  </div>

                  {isSelected && inPct >= -2 && inPct <= 102 && (
                    <button
                      type="button"
                      className={`caliper-handle ${
                        focusedHandle === 'in' ? 'focused' : ''
                      }`}
                      style={{ left: `${inPct}%` }}
                      aria-label="開始ハンドル"
                      onPointerDown={(e) =>
                        handleCaliperPointerDown(e, clip, 'in')
                      }
                      onPointerMove={handleCaliperPointerMove}
                      onPointerUp={handleCaliperPointerUp}
                    >
                      {focusedHandle === 'in' && (
                        <span className="caliper-handle-tag">
                          {clip.startFrame}f
                        </span>
                      )}
                      <span className="caliper-handle-bar" />
                    </button>
                  )}

                  {isSelected && outPct >= -2 && outPct <= 102 && (
                    <button
                      type="button"
                      className={`caliper-handle ${
                        focusedHandle === 'out' ? 'focused' : ''
                      }`}
                      style={{ left: `${outPct}%` }}
                      aria-label="終了ハンドル"
                      onPointerDown={(e) =>
                        handleCaliperPointerDown(e, clip, 'out')
                      }
                      onPointerMove={handleCaliperPointerMove}
                      onPointerUp={handleCaliperPointerUp}
                    >
                      {focusedHandle === 'out' && (
                        <span className="caliper-handle-tag">
                          {clip.endFrame}f
                        </span>
                      )}
                      <span className="caliper-handle-bar" />
                    </button>
                  )}
                </React.Fragment>
              );
            })}
        </div>

        {video && cachedRanges.length > 0 && (
          <div className="timeline-buffer-track" aria-hidden="true">
            {cachedRanges.map(([lo, hi]) => {
              const startSec = frameToSeconds(lo, fps);
              const endSec = frameToSeconds(hi + 1, fps);
              if (endSec < visStart || startSec > visEnd) return null;
              const leftPct = Math.max(0, secToPct(startSec));
              const rightPct = Math.min(100, secToPct(endSec));
              const widthPct = Math.max(0.15, rightPct - leftPct);
              return (
                <div
                  key={`${lo}-${hi}`}
                  className="timeline-buffer-seg"
                  style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                />
              );
            })}
          </div>
        )}

        {video && playheadVisible && (
          <div className="playhead-needle" style={{ left: `${playheadPct}%` }}>
            <div className="playhead-cap" />
          </div>
        )}
      </div>

      {video && !isFullView && (
        <div
          ref={overviewRef}
          className="overview-bar"
          onPointerDown={handleOverviewPointerDown}
          onPointerMove={handleOverviewPointerMove}
          onPointerUp={handleOverviewPointerUp}
          title="全体マップ（ドラッグして表示範囲を移動）"
        >
          <div className="overview-buffer-track" aria-hidden="true">
            {cachedRanges.map(([lo, hi]) => {
              const left = (frameToSeconds(lo, fps) / durationSec) * 100;
              const right = (frameToSeconds(hi + 1, fps) / durationSec) * 100;
              return (
                <div
                  key={`${lo}-${hi}`}
                  className="overview-buffer-seg"
                  style={{
                    left: `${Math.max(0, left)}%`,
                    width: `${Math.max(0.15, Math.min(100, right) - Math.max(0, left))}%`,
                  }}
                />
              );
            })}
          </div>
          {clips.map((clip) => {
            const left = (frameToSeconds(clip.startFrame, fps) / durationSec) * 100;
            const right =
              (frameToSeconds(clip.endFrame + 1, fps) / durationSec) * 100;
            return (
              <div
                key={clip.id}
                className="overview-clip-mark"
                style={{
                  left: `${left}%`,
                  width: `${Math.max(0.4, right - left)}%`,
                }}
              />
            );
          })}
          <div
            className="overview-playhead"
            style={{ left: `${(playheadSec / durationSec) * 100}%` }}
          />
          <div
            className="overview-thumb"
            style={{
              left: `${(visStart / durationSec) * 100}%`,
              width: `${Math.max(2, (windowSec / durationSec) * 100)}%`,
            }}
          />
        </div>
      )}
    </section>
  );
});

TimelineDeck.displayName = 'TimelineDeck';
