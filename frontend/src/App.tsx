import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { ClipSidebar } from './components/ClipSidebar';
import { TimelineDeck } from './components/TimelineDeck';
import { TopBar } from './components/TopBar';
import { TransportBar } from './components/TransportBar';
import { VideoStage, VideoStageHandle } from './components/VideoStage';
import {
  Clip,
  ExportProgressState,
  HandleFocus,
  PreviewQuality,
  VideoInfo,
} from './types/video';
import {
  clampFrame,
  frameToSeconds,
  getAvailableWindowPresets,
  getNextClipName,
} from './utils/timecode';

function isTextEditingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  return target.isContentEditable;
}

export const App: React.FC = () => {
  const [video, setVideo] = useState<VideoInfo | null>(null);
  const [baseStartIso, setBaseStartIso] = useState('');
  const [baseTimeSource, setBaseTimeSource] = useState<
    'metadata' | 'mtime' | 'manual'
  >('metadata');
  const [outputDir, setOutputDir] = useState('');

  const [clips, setClips] = useState<Clip[]>([]);
  const [selectedClipId, setSelectedClipId] = useState<string | null>(null);
  const [focusedHandle, setFocusedHandle] = useState<HandleFocus>(null);

  const [currentFrame, setCurrentFrame] = useState(0);
  const [isPlaying, setIsPlaying] = useState(false);
  const [previewQuality, setPreviewQuality] = useState<PreviewQuality>('fast');
  const [autoHqOnStop, setAutoHqOnStop] = useState(true);

  const [selectedPresetId, setSelectedPresetId] = useState('full');
  const [viewportStartSec, setViewportStartSec] = useState(0);

  const [exportState, setExportState] = useState<ExportProgressState | null>(
    null
  );
  const [uiError, setUiError] = useState<string | null>(null);

  const videoStageRef = useRef<VideoStageHandle | null>(null);
  const currentFrameRef = useRef<number>(0);
  const pendingFrameRef = useRef<number | null>(null);
  const rafFrameSyncRef = useRef<number | null>(null);
  const pendingHandleUpdateRef = useRef<{
    clipId: string;
    startFrame: number;
    endFrame: number;
  } | null>(null);
  const rafHandleSyncRef = useRef<number | null>(null);

  const maxFrame = video ? Math.max(0, video.total_frames - 1) : 0;
  const fps = video?.fps ?? 30;
  const durationSec = video ? Math.max(0.1, video.duration) : 10;

  const presets = useMemo(
    () => getAvailableWindowPresets(durationSec),
    [durationSec]
  );

  const activePreset = useMemo(
    () =>
      presets.find((p) => p.id === selectedPresetId) ??
      presets[presets.length - 1],
    [presets, selectedPresetId]
  );

  const ensureFrameVisible = useCallback(
    (frame: number) => {
      if (!video) return;
      const winSec = activePreset
        ? Math.min(durationSec, activePreset.sec)
        : durationSec;
      if (activePreset?.isFull || winSec >= durationSec - 0.001) return;

      const sec = frameToSeconds(frame, fps);
      setViewportStartSec((prev) => {
        if (sec < prev) {
          return Math.max(0, sec - winSec * 0.1);
        }
        if (sec > prev + winSec) {
          return Math.min(durationSec - winSec, sec - winSec * 0.9);
        }
        return prev;
      });
    },
    [video, activePreset, durationSec, fps]
  );

  const scheduleFrameStateSync = useCallback(
    (frame: number) => {
      pendingFrameRef.current = frame;
      if (rafFrameSyncRef.current !== null) return;
      rafFrameSyncRef.current = requestAnimationFrame(() => {
        rafFrameSyncRef.current = null;
        const f = pendingFrameRef.current;
        if (f !== null) {
          setCurrentFrame(f);
          ensureFrameVisible(f);
        }
      });
    },
    [ensureFrameVisible]
  );

  useEffect(() => {
    return () => {
      if (rafFrameSyncRef.current !== null) {
        cancelAnimationFrame(rafFrameSyncRef.current);
      }
      if (rafHandleSyncRef.current !== null) {
        cancelAnimationFrame(rafHandleSyncRef.current);
      }
    };
  }, []);

  const seekFrameImmediate = useCallback(
    (frame: number, delta?: number, isDragging?: boolean) => {
      const clamped = clampFrame(frame, maxFrame);
      currentFrameRef.current = clamped;
      videoStageRef.current?.paintFrameImmediate(clamped, delta, isDragging);
      scheduleFrameStateSync(clamped);
    },
    [maxFrame, scheduleFrameStateSync]
  );

  const seekFrame = useCallback(
    (frame: number) => {
      const clamped = clampFrame(frame, maxFrame);
      currentFrameRef.current = clamped;
      pendingFrameRef.current = clamped;
      setCurrentFrame(clamped);
      ensureFrameVisible(clamped);
    },
    [maxFrame, ensureFrameVisible]
  );

  const stepFramesFast = useCallback(
    (delta: number) => {
      if (!video) return;
      setIsPlaying(false);
      const next = clampFrame(currentFrameRef.current + delta, maxFrame);
      currentFrameRef.current = next;
      videoStageRef.current?.paintFrameImmediate(next, delta);
      scheduleFrameStateSync(next);
    },
    [video, maxFrame, scheduleFrameStateSync]
  );

  const handleFrameSyncFromPlayback = useCallback((frame: number) => {
    currentFrameRef.current = frame;
    pendingFrameRef.current = frame;
    setCurrentFrame(frame);
  }, []);

  const handlePlaybackEnd = useCallback(() => {
    setIsPlaying(false);
  }, []);

  const handleTogglePlay = useCallback(() => {
    setIsPlaying((p) => !p);
  }, []);

  const handleToggleAutoHqOnStop = useCallback(() => {
    setAutoHqOnStop((v) => !v);
  }, []);

  const handleTimelineSeekFrame = useCallback(
    (f: number, isDragging?: boolean) => {
      setIsPlaying(false);
      seekFrameImmediate(f, undefined, isDragging);
    },
    [seekFrameImmediate]
  );

  const handleTimelineSeekSettled = useCallback((f: number) => {
    videoStageRef.current?.notifySeekSettled(f);
  }, []);

  const handleSelectVideo = useCallback(async () => {
    setUiError(null);
    const api = window.pywebview?.api;
    if (!api) {
      setUiError('pywebview API が初期化されていません。');
      return;
    }
    try {
      const info = await api.select_video_file();
      if (!info) return;
      setIsPlaying(false);
      setVideo(info);
      setBaseStartIso(info.start_time_iso);
      setBaseTimeSource(info.start_time_source);
      setClips([]);
      setSelectedClipId(null);
      setFocusedHandle(null);
      currentFrameRef.current = 0;
      pendingFrameRef.current = 0;
      setCurrentFrame(0);
      setSelectedPresetId('full');
      setViewportStartSec(0);
      setExportState(null);
    } catch (err) {
      setUiError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const handleSelectOutputFolder = useCallback(async () => {
    const api = window.pywebview?.api;
    if (!api) return;
    try {
      const folder = await api.select_output_folder();
      if (folder) setOutputDir(folder);
    } catch (err) {
      setUiError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const handleUpdateBaseTime = useCallback((newIso: string) => {
    setBaseStartIso(newIso);
    setBaseTimeSource('manual');
  }, []);

  const handleSelectPreset = useCallback(
    (presetId: string) => {
      setSelectedPresetId(presetId);
      const target = presets.find((p) => p.id === presetId);
      if (!target || target.isFull) {
        setViewportStartSec(0);
        return;
      }
      const winSec = Math.min(durationSec, target.sec);
      const centerSec = frameToSeconds(currentFrameRef.current, fps);
      const nextStart = Math.max(
        0,
        Math.min(durationSec - winSec, centerSec - winSec / 2)
      );
      setViewportStartSec(nextStart);
    },
    [presets, durationSec, fps]
  );

  const handleUpdateClipRange = useCallback(
    (clipId: string, startFrame: number, endFrame: number) => {
      setClips((prev) =>
        prev.map((c) => {
          if (c.id !== clipId) return c;
          const s = clampFrame(startFrame, maxFrame);
          const e = Math.max(s, clampFrame(endFrame, maxFrame));
          return { ...c, startFrame: s, endFrame: e };
        })
      );
    },
    [maxFrame]
  );

  const handleNewCrop = useCallback(() => {
    if (!video) return;
    setIsPlaying(false);
    const defaultSpan = Math.max(1, Math.round(fps * 3));
    const startFrame = clampFrame(currentFrameRef.current, maxFrame);
    const endFrame = Math.min(maxFrame, startFrame + defaultSpan - 1);
    const newClip: Clip = {
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      name: getNextClipName(clips),
      startFrame,
      endFrame,
    };
    setClips((prev) => [...prev, newClip]);
    setSelectedClipId(newClip.id);
    setFocusedHandle(null);
  }, [video, fps, maxFrame, clips]);

  const handleSelectClip = useCallback(
    (clipId: string) => {
      setSelectedClipId(clipId);
      setFocusedHandle(null);
      const found = clips.find((c) => c.id === clipId);
      if (found) {
        setIsPlaying(false);
        seekFrame(found.startFrame);
      }
    },
    [clips, seekFrame]
  );

  const handleRenameClip = useCallback((clipId: string, name: string) => {
    setClips((prev) =>
      prev.map((c) => (c.id === clipId ? { ...c, name } : c))
    );
  }, []);

  const handleDeleteClip = useCallback(
    (clipId: string) => {
      setClips((prev) => {
        const next = prev.filter((c) => c.id !== clipId);
        if (selectedClipId === clipId) {
          setSelectedClipId(next[0]?.id ?? null);
          setFocusedHandle(null);
        }
        return next;
      });
    },
    [selectedClipId]
  );

  const handleSetInFromPlayhead = useCallback(() => {
    if (!selectedClipId) return;
    const frame = currentFrameRef.current;
    setClips((prev) =>
      prev.map((c) => {
        if (c.id !== selectedClipId) return c;
        const nextStart = Math.min(frame, c.endFrame);
        return { ...c, startFrame: nextStart };
      })
    );
  }, [selectedClipId]);

  const handleSetOutFromPlayhead = useCallback(() => {
    if (!selectedClipId) return;
    const frame = currentFrameRef.current;
    setClips((prev) =>
      prev.map((c) => {
        if (c.id !== selectedClipId) return c;
        const nextEnd = Math.max(frame, c.startFrame);
        return { ...c, endFrame: nextEnd };
      })
    );
  }, [selectedClipId]);

  const handleExportAll = useCallback(async () => {
    if (!video || clips.length === 0 || !outputDir) return;
    const api = window.pywebview?.api;
    if (!api) return;
    setIsPlaying(false);
    setUiError(null);
    try {
      const resp = await api.export_clips({
        input_path: video.file_path,
        output_dir: outputDir,
        fps: video.fps,
        fps_str: video.fps_str,
        has_audio: video.has_audio,
        base_start_iso: baseStartIso,
        clips: clips.map((c) => ({
          id: c.id,
          name: c.name.trim() || '1',
          start_frame: c.startFrame,
          end_frame: c.endFrame,
        })),
      });
      if (!resp.started && resp.reason) {
        setUiError(resp.reason);
      } else {
        const snapshot = await api.get_export_status();
        setExportState(snapshot);
      }
    } catch (err) {
      setUiError(err instanceof Error ? err.message : String(err));
    }
  }, [video, clips, outputDir, baseStartIso]);

  const handleOpenOutputFolder = useCallback(() => {
    if (!outputDir) return;
    window.pywebview?.api?.open_output_folder(outputDir);
  }, [outputDir]);

  // Listen to backend export progress pushes
  useEffect(() => {
    window.__onExportProgress = (state) => {
      setExportState(state);
    };
    return () => {
      window.__onExportProgress = undefined;
    };
  }, []);

  // Poll export status while running as safety net
  useEffect(() => {
    if (!exportState?.running) return;
    const id = window.setInterval(async () => {
      const snapshot = await window.pywebview?.api?.get_export_status();
      if (snapshot) setExportState(snapshot);
    }, 300);
    return () => window.clearInterval(id);
  }, [exportState?.running]);

  // Stabilized global keyboard handler (zero remove/add listener churn on frame stepping)
  const keyStateRef = useRef({
    video,
    selectedClipId,
    focusedHandle,
    clips,
    maxFrame,
    handleSetInFromPlayhead,
    handleSetOutFromPlayhead,
    handleUpdateClipRange,
    seekFrameImmediate,
    stepFramesFast,
  });
  keyStateRef.current = {
    video,
    selectedClipId,
    focusedHandle,
    clips,
    maxFrame,
    handleSetInFromPlayhead,
    handleSetOutFromPlayhead,
    handleUpdateClipRange,
    seekFrameImmediate,
    stepFramesFast,
  };

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (isTextEditingTarget(e.target)) return;
      const st = keyStateRef.current;
      if (!st.video) return;
      if (e.metaKey || e.altKey) return;

      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        e.preventDefault();
        const magnitude = e.ctrlKey ? 20 : e.shiftKey ? 10 : 1;
        const delta = (e.key === 'ArrowLeft' ? -1 : 1) * magnitude;

        if (st.focusedHandle && st.selectedClipId) {
          const target = st.clips.find((c) => c.id === st.selectedClipId);
          if (target) {
            setIsPlaying(false);
            const cur =
              pendingHandleUpdateRef.current?.clipId === target.id
                ? pendingHandleUpdateRef.current
                : {
                    clipId: target.id,
                    startFrame: target.startFrame,
                    endFrame: target.endFrame,
                  };
            let nextStart = cur.startFrame;
            let nextEnd = cur.endFrame;
            if (st.focusedHandle === 'in') {
              nextStart = Math.max(0, Math.min(cur.endFrame, cur.startFrame + delta));
              st.seekFrameImmediate(nextStart, delta);
            } else {
              nextEnd = Math.min(st.maxFrame, Math.max(cur.startFrame, cur.endFrame + delta));
              st.seekFrameImmediate(nextEnd, delta);
            }
            pendingHandleUpdateRef.current = {
              clipId: target.id,
              startFrame: nextStart,
              endFrame: nextEnd,
            };
            if (rafHandleSyncRef.current === null) {
              rafHandleSyncRef.current = requestAnimationFrame(() => {
                rafHandleSyncRef.current = null;
                const p = pendingHandleUpdateRef.current;
                pendingHandleUpdateRef.current = null;
                if (p) {
                  keyStateRef.current.handleUpdateClipRange(
                    p.clipId,
                    p.startFrame,
                    p.endFrame
                  );
                }
              });
            }
            return;
          }
        }

        st.stepFramesFast(delta);
        return;
      }

      if (e.ctrlKey) return;

      if (e.key === ' ') {
        e.preventDefault();
        setIsPlaying((p) => !p);
        return;
      }

      if (e.key === 'Escape') {
        setFocusedHandle(null);
        return;
      }

      if (e.key === 'i' || e.key === 'I') {
        if (st.selectedClipId) {
          e.preventDefault();
          st.handleSetInFromPlayhead();
        }
        return;
      }

      if (e.key === 'o' || e.key === 'O') {
        if (st.selectedClipId) {
          e.preventDefault();
          st.handleSetOutFromPlayhead();
        }
        return;
      }
    };

    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const effectiveExportState = useMemo(() => {
    if (!uiError) return exportState;
    return {
      running: false,
      completed: exportState?.completed ?? 0,
      total: exportState?.total ?? 0,
      current_clip_id: null,
      current_progress: 0,
      results: exportState?.results ?? {},
      output_dir: outputDir,
      error: uiError,
    };
  }, [uiError, exportState, outputDir]);

  return (
    <div className="app-shell">
      <TopBar
        video={video}
        baseStartIso={baseStartIso}
        baseTimeSource={baseTimeSource}
        outputDir={outputDir}
        isExporting={Boolean(exportState?.running)}
        onSelectVideo={handleSelectVideo}
        onSelectOutputFolder={handleSelectOutputFolder}
        onUpdateBaseTime={handleUpdateBaseTime}
      />

      <main className="workspace-grid">
        <div className="editor-column">
          <VideoStage
            ref={videoStageRef}
            video={video}
            currentFrame={currentFrame}
            isPlaying={isPlaying}
            previewQuality={previewQuality}
            autoHqOnStop={autoHqOnStop}
            onFrameSync={handleFrameSyncFromPlayback}
            onPlaybackEnd={handlePlaybackEnd}
            onSelectVideo={handleSelectVideo}
            onWheelStep={stepFramesFast}
          />

          <TransportBar
            video={video}
            baseStartIso={baseStartIso}
            currentFrame={currentFrame}
            isPlaying={isPlaying}
            previewQuality={previewQuality}
            autoHqOnStop={autoHqOnStop}
            hasSelectedClip={Boolean(selectedClipId)}
            onTogglePlay={handleTogglePlay}
            onStepFrames={stepFramesFast}
            onChangePreviewQuality={setPreviewQuality}
            onToggleAutoHqOnStop={handleToggleAutoHqOnStop}
            onSetInFromPlayhead={handleSetInFromPlayhead}
            onSetOutFromPlayhead={handleSetOutFromPlayhead}
            onNewCrop={handleNewCrop}
          />

          <TimelineDeck
            video={video}
            clips={clips}
            selectedClipId={selectedClipId}
            focusedHandle={focusedHandle}
            currentFrame={currentFrame}
            presets={presets}
            selectedPresetId={activePreset?.id ?? 'full'}
            viewportStartSec={viewportStartSec}
            onSelectPreset={handleSelectPreset}
            onChangeViewportStart={setViewportStartSec}
            onSeekFrame={handleTimelineSeekFrame}
            onSeekSettled={handleTimelineSeekSettled}
            onStepFrames={stepFramesFast}
            onSelectClip={handleSelectClip}
            onFocusHandle={setFocusedHandle}
            onUpdateClipRange={handleUpdateClipRange}
          />
        </div>

        <ClipSidebar
          video={video}
          baseStartIso={baseStartIso}
          clips={clips}
          selectedClipId={selectedClipId}
          outputDir={outputDir}
          exportState={effectiveExportState}
          onSelectClip={handleSelectClip}
          onRenameClip={handleRenameClip}
          onDeleteClip={handleDeleteClip}
          onExportAll={handleExportAll}
          onOpenOutputFolder={handleOpenOutputFolder}
        />
      </main>
    </div>
  );
};

export default App;
