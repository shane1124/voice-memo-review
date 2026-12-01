"""voice-memo-review：规则显化、四插槽可插拔的录音自动分析引擎与跨 AI 插件（保持既有顶级导出完全向后兼容）。"""
from __future__ import annotations

from voice_review.config import VoiceReviewConfig, load_config
from voice_review.diarizer import (
    DiarizationResult,
    FluidAudioDiarizer,
    NoSpeechDetectedError,
    SpeakerProfile,
    VoiceprintStore,
    cosine_similarity,
    find_fluidaudio_bin,
)
from voice_review.segmenter import (
    Segment,
    SegmenterConfig,
    SplitIdCheck,
    clean_and_merge_segments,
    cut_segments_to_mp3,
    pack_batches,
)
from voice_review.workflow_builder import (
    V2JobResult,
    compute_auto_worker_pool_size,
    estimate_workflow_conversations,
    prepare_v2_job,
    render_workflow_script,
    resolve_agy_cli_binary,
    run_v2_via_agy_cli,
    sanitize_transcript_field,
)

__version__ = "1.0.0"

__all__ = [
    "DiarizationResult",
    "FluidAudioDiarizer",
    "NoSpeechDetectedError",
    "Segment",
    "SegmenterConfig",
    "SpeakerProfile",
    "SplitIdCheck",
    "V2JobResult",
    "VoiceReviewConfig",
    "VoiceprintStore",
    "__version__",
    "clean_and_merge_segments",
    "compute_auto_worker_pool_size",
    "cosine_similarity",
    "cut_segments_to_mp3",
    "estimate_workflow_conversations",
    "find_fluidaudio_bin",
    "load_config",
    "pack_batches",
    "prepare_v2_job",
    "render_workflow_script",
    "resolve_agy_cli_binary",
    "run_v2_via_agy_cli",
    "sanitize_transcript_field",
]
