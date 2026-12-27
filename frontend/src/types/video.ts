export interface VideoInfo {
  file_path: string;
  file_name: string;
  file_size: number;
  width: number;
  height: number;
  fps: number;
  fps_str: string;
  duration: number;
  total_frames: number;
  has_audio: boolean;
  codec_name: string;
  pix_fmt?: string;
  color_range?: string;
  color_space?: string;
  color_primaries?: string;
  color_transfer?: string;
  start_time_iso: string;
  start_time_source: 'metadata' | 'mtime' | 'manual';
  token: string;
  scrub_step: number;
  video_url: string;
  stream_url: string;
  frame_url_template: string;
  prefetch_url_template: string;
  fine_url_template: string;
  batch_url_template: string;
  stride_url_template?: string;
  drag_map_url: string;
  stats_url_template?: string;
}

export interface CacheStats {
  scrubCount: number;
  scrubTotal: number;
  scrubStep: number;
  fineCount: number;
  dragCount: number;
  totalFrames: number;
  ramBytes: number;
  hwAccel: string;
  cachedRanges: Array<[number, number]>;
}

export interface Clip {
  id: string;
  name: string;
  startFrame: number;
  endFrame: number;
  isCustomName?: boolean;
}

export type HandleFocus = 'in' | 'out' | null;

export interface WindowPreset {
  id: string;
  label: string;
  sec: number;
  isFull?: boolean;
}

export interface ExportItemResult {
  status: 'pending' | 'exporting' | 'done' | 'error';
  progress?: number;
  output_path?: string;
  output_name?: string;
  frame_count?: number;
  creation_time?: string;
  creation_date_local?: string;
  error?: string;
}

export interface ExportProgressState {
  running: boolean;
  completed: number;
  total: number;
  current_clip_id: string | null;
  current_progress: number;
  results: Record<string, ExportItemResult>;
  output_dir: string;
  error: string | null;
}

export interface PyWebViewApi {
  select_video_file: () => Promise<VideoInfo | null>;
  load_video_path: (filePath: string) => Promise<VideoInfo>;
  select_output_folder: () => Promise<string | null>;
  get_export_status: () => Promise<ExportProgressState>;
  export_clips: (payload: {
    input_path: string;
    output_dir: string;
    fps: number;
    fps_str: string;
    has_audio: boolean;
    base_start_iso: string;
    color_info?: Record<string, string>;
    clips: Array<{
      id: string;
      name: string;
      start_frame: number;
      end_frame: number;
    }>;
  }) => Promise<{ started: boolean; reason?: string }>;
  open_output_folder: (folderPath: string) => Promise<boolean>;
}

declare global {
  interface Window {
    pywebview?: {
      api: PyWebViewApi;
    };
    __onExportProgress?: (state: ExportProgressState) => void;
  }
}
