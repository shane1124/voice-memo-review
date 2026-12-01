"""统一单守护核心服务（vmr serve）：单实例文件锁、四插槽执行器、热启停监听与 127.0.0.1 REST/SSE API。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import fcntl
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import queue
import re
import secrets as py_secrets
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.parse
import urllib.request
import uuid

from voice_review import __version__
from voice_review.analyzers import (
    AnalysisOutcome,
    AnalysisRequest,
    get_analyzer,
    test_analyzer_connection,
)
from voice_review.autostart import AutostartManager, consume_restart_token, spawn_restart_helper
from voice_review.config import (
    VoiceReviewConfig,
    config_to_dict,
    load_config,
    resolve_effective_worker_model,
    safe_rmtree,
    save_config_dict,
    strict_bool,
    validate_config_dict,
    validate_provider_combo,
)
from voice_review.diarizer import (
    FluidAudioDiarizer,
    NoSpeechDetectedError,
    VoiceprintStore,
    build_voiceprint_enroll_prompt,
    enrich_unmatched_with_quotes,
    replace_speaker_labels_in_markdown,
)
from voice_review.extensions import ExtensionManager
from voice_review.rules import RuleStudio
from voice_review.secrets import SecretStore, normalize_url_origin
from voice_review.sources import (
    DROP_AUDIO_EXTENSIONS,
    AudioCandidate,
    MultiSourceScanner,
    snapshot_directory_signatures,
)
from voice_review.state import RecordingState, StateStore
from voice_review.transcribers import (
    get_transcriber,
    prepare_audio_job,
    test_transcriber_connection,
)
from voice_review.voice_memos import AUDIO_EXTENSIONS, SHANGHAI_TZ, probe_duration_sec, sanitize_filename_stem


logger = logging.getLogger(__name__)
WEB_UI_DIR = Path(__file__).resolve().parent / "web_ui"
_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
MAX_AUDIO_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_VOICEPRINT_UPLOAD_BYTES = 32 * 1024 * 1024
_QUERY_TOKEN_REDACT_RE = re.compile(r"([?&]token=)[^&\s\"']+", re.I)


def _pin_current_secret_origins(cfg: VoiceReviewConfig, secrets: SecretStore) -> None:
    """将尚未记录 Origin 的旧版密钥仅锁定至官方默认供应商 Origin，绝不信任当前配置文件中的自定义地址。"""
    del cfg
    try:
        secrets.bind_all_unbound_defaults()
    except Exception:
        pass


def load_source_enable_baseline(vmr_home: Path) -> tuple[set[str], set[str]]:
    p = Path(vmr_home).expanduser().resolve() / ".source_baseline.json"
    if not p.is_file():
        return set(), set()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return set(), set()
        vm = {str(x) for x in (raw.get("voice_memos") or []) if isinstance(x, str)}
        dr = {str(x) for x in (raw.get("drop_folder") or []) if isinstance(x, str)}
        return vm, dr
    except Exception:
        return set(), set()


def update_source_enable_baseline(
    vmr_home: Path,
    *,
    vm_dir: Path | None = None,
    drop_dir: Path | None = None,
    clear_vm: bool = False,
    clear_drop: bool = False,
) -> None:
    home = Path(vmr_home).expanduser().resolve()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = home / ".source_baseline.json"
    vm_set, dr_set = load_source_enable_baseline(home)
    if clear_vm:
        vm_set = set()
    elif vm_dir is not None:
        vm_set.update(snapshot_directory_signatures(vm_dir, set(AUDIO_EXTENSIONS)))
    if clear_drop:
        dr_set = set()
    elif drop_dir is not None:
        dr_set.update(snapshot_directory_signatures(drop_dir, set(DROP_AUDIO_EXTENSIONS)))
    payload = json.dumps(
        {"voice_memos": sorted(vm_set), "drop_folder": sorted(dr_set)},
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".src-base-", suffix=".tmp", dir=str(home))
    tmp_p = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.chmod(tmp_p, 0o600)
        os.replace(tmp_p, p)
    except Exception:
        tmp_p.unlink(missing_ok=True)


def apply_source_transition_policy(
    prev_cfg: VoiceReviewConfig,
    merged: dict[str, Any],
    *,
    explicit_import_since: bool,
    import_history: bool,
) -> None:
    """启用监听源时严格区分「从现在起（默认跳过已有旧文件并刷新时间锚点）」与「显式导入历史」。"""
    src_tbl = merged.get("sources") if isinstance(merged.get("sources"), dict) else {}
    new_vm = strict_bool(src_tbl.get("voice_memos_enabled", prev_cfg.voice_memos_enabled), default=False)
    new_drop = strict_bool(src_tbl.get("drop_folder_enabled", prev_cfg.drop_folder_enabled), default=False)
    new_vm_dir = Path(str(src_tbl.get("recordings_dir") or prev_cfg.recordings_dir)).expanduser()
    new_drop_dir = Path(str(src_tbl.get("drop_folder_dir") or prev_cfg.drop_folder_dir)).expanduser()

    vm_turning_on = (not prev_cfg.voice_memos_enabled) and new_vm
    drop_turning_on = (not prev_cfg.drop_folder_enabled) and new_drop
    drop_dir_changed = new_drop and (str(new_drop_dir) != str(prev_cfg.drop_folder_dir))

    if import_history:
        if not explicit_import_since:
            merged["import_since"] = "2000-01-01T00:00:00+08:00"
        update_source_enable_baseline(
            prev_cfg.vmr_home,
            clear_vm=new_vm,
            clear_drop=new_drop,
        )
        return

    if vm_turning_on or drop_turning_on or drop_dir_changed:
        if not explicit_import_since:
            merged["import_since"] = datetime.now(SHANGHAI_TZ).replace(microsecond=0).isoformat()
        update_source_enable_baseline(
            prev_cfg.vmr_home,
            vm_dir=new_vm_dir if vm_turning_on else None,
            drop_dir=new_drop_dir if (drop_turning_on or drop_dir_changed) else None,
        )


def _build_secret_origins_for_config(cfg_dict: dict[str, Any], *, test_kind: str = "") -> dict[str, str]:
    tr = cfg_dict.get("transcriber") if isinstance(cfg_dict.get("transcriber"), dict) else {}
    an = cfg_dict.get("analyzer") if isinstance(cfg_dict.get("analyzer"), dict) else {}
    origins: dict[str, str] = {}
    t_prov = str(tr.get("provider") or "")
    a_prov = str(an.get("auto_provider") or "")
    t_gem_url = str(tr.get("base_url") or "https://generativelanguage.googleapis.com/v1beta")
    a_gem_url = str(an.get("base_url") or "https://generativelanguage.googleapis.com/v1beta")
    if t_prov == "openai-compatible-asr":
        origins["openai_asr_api_key"] = str(tr.get("base_url") or "https://api.openai.com/v1")
    if a_prov == "openai-compatible-llm":
        origins["openai_llm_api_key"] = str(an.get("base_url") or "https://api.openai.com/v1")
    if t_prov == "gemini-api":
        origins["gemini_transcriber_api_key"] = t_gem_url
    if a_prov == "gemini-llm":
        origins["gemini_analyzer_api_key"] = a_gem_url
    if test_kind == "analyzer" and a_prov == "gemini-llm":
        origins["gemini_api_key"] = a_gem_url
    elif test_kind == "transcriber" and t_prov == "gemini-api":
        origins["gemini_api_key"] = t_gem_url
    elif t_prov == "gemini-api" and a_prov != "gemini-llm":
        origins["gemini_api_key"] = t_gem_url
    elif a_prov == "gemini-llm" and t_prov != "gemini-api":
        origins["gemini_api_key"] = a_gem_url
    elif t_prov == "gemini-api" and a_prov == "gemini-llm":
        if normalize_url_origin(t_gem_url) == normalize_url_origin(a_gem_url):
            origins["gemini_api_key"] = t_gem_url
    return origins


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """过滤浏览器切页/刷新导致的良性连接断开堆栈，保持后台日志清爽。"""

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class DaemonAlreadyRunningError(RuntimeError):
    """同 VMR_HOME 下已有单实例守护进程在运行。"""


@dataclass(frozen=True)
class DaemonInfo:
    pid: int
    host: str
    port: int
    token: str

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def ui_url(self) -> str:
        return f"{self.base_url}/?token={self.token}"


def discover_running_daemon(vmr_home: Path) -> DaemonInfo | None:
    """读取 daemon.json 并严格校验仅回环地址、本机存活 PID 与 /api/v1/health 实例身份一致。"""
    info_path = Path(vmr_home).expanduser().resolve() / "daemon.json"
    if not info_path.is_file():
        return None
    try:
        raw = json.loads(info_path.read_text(encoding="utf-8"))
        host = str(raw.get("host") or "127.0.0.1").strip().lower()
        pid = int(raw["pid"])
        port = int(raw["port"])
        token = str(raw["token"]).strip()
        if host not in ("127.0.0.1", "localhost") or pid <= 0 or not (1 <= port <= 65535) or not token:
            return None
        os.kill(pid, 0)
        info = DaemonInfo(pid=pid, host="127.0.0.1", port=port, token=token)
    except Exception:
        return None
    try:
        with urllib.request.urlopen(f"{info.base_url}/api/v1/health", timeout=2.0) as resp:
            if resp.status == 200:
                health = json.loads(resp.read().decode("utf-8"))
                if isinstance(health, dict) and health.get("ok") is True and int(health.get("pid") or 0) == info.pid:
                    return info
    except Exception:
        return None
    return None


class EventBroadcaster:
    """线程安全的 SSE 事件广播器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: set[queue.Queue[str]] = set()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=128)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subs.discard(q)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self._lock:
            dead: list[queue.Queue[str]] = []
            for q in self._subs:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subs.discard(q)

    def close_all(self) -> None:
        with self._lock:
            for q in list(self._subs):
                try:
                    q.put_nowait("")
                except queue.Full:
                    pass
            self._subs.clear()


class PipelineExecutor:
    """四插槽统一执行器：预处理 → 转写 → 按策略分析，供守护、CLI 与 MCP 共享。"""

    def __init__(
        self,
        cfg: VoiceReviewConfig,
        *,
        store: StateStore | None = None,
        secrets: SecretStore | None = None,
        rules: RuleStudio | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store or StateStore(cfg.state_db)
        self.secrets = secrets or SecretStore(cfg.secrets_path)
        _pin_current_secret_origins(cfg, self.secrets)
        self.rules = rules or RuleStudio(cfg.rules_dir)
        self.rules.ensure_initialized()
        self.extensions = ExtensionManager.from_vmr_home(cfg.vmr_home)
        self._on_event = on_event

    def reload_config(self, cfg: VoiceReviewConfig) -> None:
        self.cfg = cfg
        self.secrets = SecretStore(cfg.secrets_path)
        self.rules = RuleStudio(cfg.rules_dir)
        self.rules.ensure_initialized()
        self.extensions = ExtensionManager.from_vmr_home(cfg.vmr_home)

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self._on_event:
            try:
                self._on_event(event, data)
            except Exception:
                pass

    def _resolve_audio_path(self, rec: RecordingState) -> Path:
        if rec.audio_path:
            p = Path(rec.audio_path).expanduser()
            if p.is_file():
                return p
        return self.cfg.recordings_dir / rec.filename

    def _build_paths(self, rec: RecordingState) -> tuple[Path, Path, Path]:
        import hashlib

        recorded_dt = datetime.fromisoformat(rec.recorded_at)
        day = recorded_dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
        base_stem = sanitize_filename_stem(recorded_dt, rec.title, rec.recording_id)
        if rec.transcript_path and rec.analysis_path:
            return Path(rec.transcript_path), Path(rec.analysis_path), self.cfg.work_dir / "v2_jobs" / rec.recording_id

        t_cand = Path(rec.transcript_path) if rec.transcript_path else (self.cfg.transcripts_dir / day / f"{base_stem}｜转录稿.md")
        a_cand = Path(rec.analysis_path) if rec.analysis_path else (self.cfg.output_dir / day / f"{base_stem}｜分析稿.md")
        if self.store.has_path_conflict(rec.recording_id, str(t_cand), str(a_cand)) or (
            not rec.transcript_path and t_cand.exists()
        ) or (not rec.analysis_path and a_cand.exists()):
            full_hex = hashlib.sha256(rec.recording_id.encode("utf-8")).hexdigest()[:24].upper()
            for idx in range(1, 100):
                sfx = f"{full_hex}" if idx == 1 else f"{full_hex}_{idx}"
                alt_stem = f"{base_stem}_{sfx}"
                alt_t = self.cfg.transcripts_dir / day / f"{alt_stem}｜转录稿.md"
                alt_a = self.cfg.output_dir / day / f"{alt_stem}｜分析稿.md"
                if not self.store.has_path_conflict(rec.recording_id, str(alt_t), str(alt_a)) and not alt_t.exists() and not alt_a.exists():
                    t_cand, a_cand = alt_t, alt_a
                    break
        job_dir = self.cfg.work_dir / "v2_jobs" / rec.recording_id
        return t_cand, a_cand, job_dir

    def process_one(
        self,
        rec: RecordingState,
        *,
        auto_analyze: bool = True,
        already_claimed_from: str | None = None,
    ) -> str:
        if already_claimed_from is not None:
            prior_status = already_claimed_from
        else:
            fresh = self.store.get(rec.recording_id)
            if fresh is None:
                return "failed"
            rec = fresh
            if rec.status in ("discovered", "prepared", "transcribed", "sent", "awaiting_analysis", "awaiting_workflow"):
                if not auto_analyze and rec.status in ("prepared", "awaiting_workflow"):
                    ok_paused = self.store.update(
                        rec.recording_id,
                        status="prepared",
                        auto_analyze=False,
                        last_error="",
                        expected_statuses=("prepared", "awaiting_workflow"),
                    )
                    if not ok_paused:
                        latest = self.store.get(rec.recording_id)
                        return latest.status if latest is not None else "analyzing"
                    self._emit("job", {"recording_id": rec.recording_id, "status": "prepared"})
                    return "prepared"
                claim_target = "preparing" if rec.status == "discovered" else "analyzing"
                claimed, prior_status = self.store.try_claim_job(
                    rec.recording_id,
                    target_status=claim_target,
                    allowed_from=("discovered", "prepared", "transcribed", "sent", "awaiting_analysis", "awaiting_workflow"),
                )
                if claimed is None:
                    return prior_status
                rec = claimed
            else:
                return rec.status

        audio_path = self._resolve_audio_path(rec)
        transcript_path, analysis_path, job_dir = self._build_paths(rec)
        template_id = rec.template_id or self.cfg.default_template_id

        use_agy_cli = strict_bool(self.cfg.transcriber_settings.get("use_agy_cli", False), default=False)
        w_model = resolve_effective_worker_model(
            self.cfg.transcriber_settings,
            v2_worker_model=(
                self.cfg.segmenter.worker_model
                if (self.cfg.v2_worker_model_explicit or self.cfg.segmenter.worker_model != "flash")
                else ""
            ),
            use_agy_cli=use_agy_cli,
        )
        ok_combo, combo_msg = validate_provider_combo(
            self.cfg.transcriber_provider,
            self.cfg.analyzer_auto_provider if auto_analyze else "antigravity-agentapi",
            use_agy_cli=use_agy_cli,
            worker_model=w_model,
        )
        if not ok_combo:
            self.store.update(rec.recording_id, status="failed", last_error=combo_msg)
            self._emit("job", {"recording_id": rec.recording_id, "status": "failed", "error": combo_msg})
            return "failed"

        stage = prior_status
        if stage in ("discovered", "preparing"):
            self.store.update(rec.recording_id, status="preparing", last_error="")
            self._emit("job", {"recording_id": rec.recording_id, "status": "preparing"})
            glossary = self.rules.get_glossary() or self.cfg.asr_context
            try:
                recorded_dt = datetime.fromisoformat(rec.recorded_at)
                prep = prepare_audio_job(
                    audio_path,
                    cfg=self.cfg,
                    job_dir=job_dir,
                    transcript_path=transcript_path,
                    title=rec.title,
                    recorded_at=recorded_dt,
                    asr_context=glossary,
                )
            except NoSpeechDetectedError as exc:
                self.store.update(rec.recording_id, status="skipped", last_error=str(exc), reset_retry=True)
                safe_rmtree(job_dir)
                self._emit("job", {"recording_id": rec.recording_id, "status": "skipped", "error": str(exc)})
                return "skipped"
            except Exception as exc:
                st = self.store.record_failure(rec.recording_id, str(exc), retry_stage="discovered")
                self._emit("job", {"recording_id": rec.recording_id, "status": st, "error": str(exc)})
                return st

            if prep.unmatched_speakers:
                self._save_unmatched_speakers(rec.recording_id, prep.unmatched_speakers)
            self.store.update(
                rec.recording_id,
                status="transcribing",
                transcript_path=str(prep.transcript_path),
                analysis_path=str(analysis_path),
                speakers_summary=prep.speakers_summary,
                batch_count=len(prep.batches),
                segment_count=len(prep.segments),
                last_error="",
            )
            self.store.update_progress(rec.recording_id, 0, max(1, len(prep.batches)))
            self._emit("job", {"recording_id": rec.recording_id, "status": "transcribing", "done": 0, "total": len(prep.batches)})

            def _on_prog(done: int, total: int) -> None:
                self.store.update_progress(rec.recording_id, done, total)
                self._emit("progress", {"recording_id": rec.recording_id, "done": done, "total": total})

            try:
                transcriber = get_transcriber(self.cfg, self.secrets)
                outcome = transcriber.transcribe(prep, on_progress=_on_prog, cleanup_clips=True)
            except Exception as exc:
                st = self.store.record_failure(rec.recording_id, str(exc), retry_stage="discovered")
                self._emit("job", {"recording_id": rec.recording_id, "status": st, "error": str(exc)})
                return st

            if outcome.transcript_path.is_file():
                existing_unmatched = self.get_unmatched_speakers(rec.recording_id, include_embeddings=True)
                if existing_unmatched:
                    try:
                        t_txt = outcome.transcript_path.read_text(encoding="utf-8")
                        self._save_unmatched_speakers(
                            rec.recording_id,
                            enrich_unmatched_with_quotes(existing_unmatched, t_txt),
                        )
                    except OSError:
                        pass

            will_pause = (not auto_analyze) or (
                self.cfg.analyzer_auto_provider in ("none", "mcp-host", "workbuddy-poller")
            )
            wf_str = str(outcome.workflow_script_path) if outcome.workflow_script_path else ""
            if will_pause:
                if (not auto_analyze) or self.cfg.analyzer_auto_provider == "none":
                    self.store.set_meta(f"transcribe_only:{rec.recording_id}", "1")
                if outcome.mode == "delegated_workflow":
                    pause_st = "prepared" if not auto_analyze else "awaiting_workflow"
                    pause_auto = False
                else:
                    pause_st = "awaiting_analysis"
                    pause_auto = auto_analyze
                self.store.update(
                    rec.recording_id,
                    status=pause_st,
                    transcript_path=str(outcome.transcript_path),
                    analysis_path=str(analysis_path),
                    workflow_script_path=wf_str,
                    speakers_summary=outcome.speakers_summary,
                    batch_count=outcome.batch_count,
                    segment_count=outcome.segment_count,
                    auto_analyze=pause_auto,
                    last_error="",
                    reset_retry=True,
                )
                self._emit("job", {"recording_id": rec.recording_id, "status": pause_st})
                return pause_st

            # 连续保持运行态：直接由 transcribing 切换至 analyzing，杜绝中间落入可被第二并发入口抢占的静态状态
            self.store.update(
                rec.recording_id,
                status="analyzing",
                transcript_path=str(outcome.transcript_path),
                analysis_path=str(analysis_path),
                workflow_script_path=wf_str,
                speakers_summary=outcome.speakers_summary,
                batch_count=outcome.batch_count,
                segment_count=outcome.segment_count,
                auto_analyze=auto_analyze,
                last_error="",
            )
            stage = "analyzing"
            rec = self.store.get(rec.recording_id) or rec

        if stage in ("prepared", "transcribed", "sent", "awaiting_analysis", "awaiting_workflow", "analyzing"):
            if stage != "analyzing" and (not auto_analyze or self.cfg.analyzer_auto_provider in ("none", "mcp-host", "workbuddy-poller")):
                if (not auto_analyze) or self.cfg.analyzer_auto_provider == "none":
                    self.store.set_meta(f"transcribe_only:{rec.recording_id}", "1")
                if stage in ("prepared", "awaiting_workflow"):
                    pause_st = "prepared" if not auto_analyze else "awaiting_workflow"
                    self.store.update(rec.recording_id, status=pause_st, auto_analyze=False, last_error="", reset_retry=True)
                    self._emit("job", {"recording_id": rec.recording_id, "status": pause_st})
                    return pause_st
                self.store.update(rec.recording_id, status="awaiting_analysis", last_error="", reset_retry=True)
                self._emit("job", {"recording_id": rec.recording_id, "status": "awaiting_analysis"})
                return "awaiting_analysis"

            res = self.run_analysis_only(rec.recording_id, template_id=template_id, already_claimed=True)
            if res.ok and res.status == "done":
                safe_rmtree(job_dir)
                if rec.source_kind == "drop_folder" and self.cfg.drop_folder_archive_done and audio_path.is_file():
                    arch_dir = audio_path.parent / "_processed"
                    arch_dir.mkdir(parents=True, exist_ok=True)
                    dst_arch = arch_dir / audio_path.name
                    short_tag = rec.recording_id[-8:] if len(rec.recording_id) >= 8 else uuid.uuid4().hex[:8]
                    for idx in range(0, 100):
                        cand_arch = (
                            dst_arch
                            if idx == 0
                            else (arch_dir / f"{audio_path.stem}_{short_tag}{'' if idx == 1 else f'_{idx}'}{audio_path.suffix}")
                        )
                        if cand_arch.exists():
                            continue
                        try:
                            os.link(str(audio_path), str(cand_arch))
                            audio_path.unlink(missing_ok=True)
                            break
                        except FileExistsError:
                            continue
                        except OSError:
                            if not cand_arch.exists():
                                try:
                                    shutil.move(str(audio_path), str(cand_arch))
                                except OSError:
                                    pass
                            break
            return res.status

        return rec.status

    def run_analysis_only(
        self,
        recording_id: str,
        *,
        template_id: str | None = None,
        override_provider: str | None = None,
        already_claimed: bool = False,
        respect_backoff: bool = True,
    ) -> AnalysisOutcome:
        from voice_review.state import is_transcript_complete

        if not already_claimed:
            claimed, prior_st = self.store.try_claim_job(
                recording_id,
                target_status="analyzing",
                respect_backoff=respect_backoff,
            )
            if claimed is None:
                if prior_st == "not_found":
                    return AnalysisOutcome(False, "failed", None, error=f"未找到记录：{recording_id}")
                if prior_st == "retry_backoff":
                    return AnalysisOutcome(False, prior_st, None, error="该记录仍处于失败退避冷却期，暂不提前自动重试")
                return AnalysisOutcome(False, prior_st, None, error=f"该记录当前正在处理中（{prior_st}），请勿重复提交")
            rec = claimed
        else:
            rec = self.store.get(recording_id)
            if rec is None:
                return AnalysisOutcome(False, "failed", None, error=f"未找到记录：{recording_id}")
        transcript_path, analysis_path, job_dir = self._build_paths(rec)
        wf_path = Path(rec.workflow_script_path) if rec.workflow_script_path else None

        def _has_usable_file(p: Path | None) -> bool:
            if p is None or not p.is_file():
                return False
            try:
                return bool(p.read_text(encoding="utf-8", errors="replace").strip())
            except OSError:
                return False

        def _has_complete_transcript() -> bool:
            return is_transcript_complete(
                transcript_path,
                workflow_script_path=wf_path,
                job_dir=job_dir,
                state_db_path=self.store.db_path,
                recording_id=recording_id,
            )

        t_usable = _has_complete_transcript()
        wf_usable = _has_usable_file(wf_path)
        if t_usable and wf_path is not None:
            # 只要转录稿正文已完整落盘且无失败批次，无论旧工作流脚本是否还在磁盘都直接走纯文本分析，绝不重新触发转写工作流
            wf_path = None
            self.store.update(recording_id, status="analyzing", workflow_script_path="", last_error="")
        elif wf_path is None and not t_usable:
            retry_st_missing = "prepared" if (job_dir / "run_v2_transcribe.py").is_file() else "discovered"
            wf_recover = str(job_dir / "run_v2_transcribe.py") if retry_st_missing == "prepared" else ""
            err_msg = f"转录稿不存在、内容为空或存在未完成批次：{transcript_path}"
            new_st_m = self.store.record_failure(recording_id, err_msg, retry_stage=retry_st_missing)
            if wf_recover:
                self.store.update(recording_id, status=new_st_m, workflow_script_path=wf_recover)
            return AnalysisOutcome(False, new_st_m, None, error=err_msg)
        elif wf_path is not None and not wf_usable:
            self.store.update(recording_id, status="discovered", workflow_script_path="", last_error=f"工作流脚本不存在：{wf_path}")
            return AnalysisOutcome(False, "failed", None, error=f"工作流脚本不存在：{wf_path}")

        eff_tpl_id = template_id or rec.template_id or self.rules.get_template().id
        self.store.update(recording_id, status="analyzing", template_id=eff_tpl_id, last_error="")
        self._emit("job", {"recording_id": recording_id, "status": "analyzing"})

        try:
            analyzer = get_analyzer(self.cfg, self.secrets, self.store, self.rules, override_provider=override_provider)
            if wf_path is not None and not t_usable:
                use_agy_cli = strict_bool(self.cfg.transcriber_settings.get("use_agy_cli", False), default=False)
                if self.cfg.transcriber_provider == "antigravity-flash" and use_agy_cli:
                    from voice_review.workflow_builder import (
                        DEFAULT_AGY_MODEL,
                        resolve_agy_unattended_flag,
                        run_v2_via_agy_cli,
                    )

                    run_v2_via_agy_cli(
                        wf_path,
                        transcript_path,
                        agy_bin=str(self.cfg.transcriber_settings.get("agy_bin") or ""),
                        model=str(self.cfg.transcriber_settings.get("agy_model") or DEFAULT_AGY_MODEL),
                        timeout_sec=float(self.cfg.transcriber_settings.get("agy_timeout_sec") or 1800.0),
                        allow_unattended_permissions=resolve_agy_unattended_flag(self.cfg.transcriber_settings),
                    )
                    t_usable = _has_complete_transcript()
                    if not t_usable:
                        raise RuntimeError("V2 转写工作流仍存在未完成批次，拒绝使用部分稿分析")
                    wf_path = None
                    self.store.update(recording_id, status="analyzing", workflow_script_path="", last_error="")
                elif getattr(analyzer, "provider_id", "") not in ("antigravity-agentapi", "mcp-host"):
                    raise RuntimeError("V2 转写工作流存在未完成批次，当前分析引擎无法代跑工作流，拒绝使用不完整草稿生成分析")

            extra_list = list(
                self.extensions.run_before_prompt(
                    {
                        "recording_id": rec.recording_id,
                        "title": rec.title,
                        "recorded_at": rec.recorded_at,
                        "duration_sec": rec.duration_sec,
                        "speakers_summary": rec.speakers_summary,
                        "transcript_path": str(transcript_path),
                        "analysis_path": str(analysis_path),
                        "template_id": eff_tpl_id,
                        "vmr_home": str(self.cfg.vmr_home),
                        "output_dir": str(self.cfg.output_dir),
                    }
                )
            )
            unmatched = self.get_unmatched_speakers(rec.recording_id, include_embeddings=False)
            if unmatched:
                vp_prompt = build_voiceprint_enroll_prompt(unmatched, recording_id=rec.recording_id)
                if vp_prompt:
                    extra_list.append(vp_prompt)
            extra_sections = tuple(extra_list)

            outcome = analyzer.analyze(
                AnalysisRequest(
                    recording_id=rec.recording_id,
                    title=rec.title,
                    recorded_at=rec.recorded_at,
                    duration_sec=rec.duration_sec,
                    speakers_summary=rec.speakers_summary,
                    transcript_path=transcript_path,
                    analysis_path=analysis_path,
                    template_id=eff_tpl_id,
                    workflow_script_path=wf_path,
                    batch_count=rec.batch_count,
                    segment_count=rec.segment_count,
                    extra_prompt_sections=extra_sections,
                )
            )
        except Exception as exc:
            outcome = AnalysisOutcome(ok=False, status="failed", analysis_path=None, error=str(exc))
        if outcome.ok:
            final_analysis_path = str(outcome.analysis_path) if outcome.analysis_path else rec.analysis_path
            ok_updated = self.store.update(
                recording_id,
                status=outcome.status,
                analysis_path=final_analysis_path,
                workflow_script_path="" if outcome.status == "done" else None,
                chat_url=outcome.chat_url or None,
                last_error="",
                reset_retry=True,
                expected_statuses=("analyzing",),
            )
            if not ok_updated:
                return AnalysisOutcome(False, "failed", None, error="任务所有权在分析期间已变更，已放弃过期状态写回")
            self._emit("job", {"recording_id": recording_id, "status": outcome.status, "chat_url": outcome.chat_url})
            if outcome.status == "done" and final_analysis_path:
                self.extensions.run_after_analysis(
                    {
                        "recording_id": rec.recording_id,
                        "title": rec.title,
                        "recorded_at": rec.recorded_at,
                        "duration_sec": rec.duration_sec,
                        "transcript_path": str(transcript_path),
                        "analysis_path": final_analysis_path,
                        "template_id": eff_tpl_id,
                        "vmr_home": str(self.cfg.vmr_home),
                        "output_dir": str(self.cfg.output_dir),
                    }
                )
        else:
            if wf_path is not None:
                retry_st = "prepared" if _has_usable_file(wf_path) else "discovered"
            else:
                retry_st = "transcribed" if _has_complete_transcript() else "discovered"
            new_st = self.store.record_failure(recording_id, outcome.error, retry_stage=retry_st)
            self._emit("job", {"recording_id": recording_id, "status": new_st, "error": outcome.error})
        return outcome

    def _unmatched_meta_key(self, recording_id: str) -> str:
        return f"unmatched_vp:{recording_id}"

    def _save_unmatched_speakers(self, recording_id: str, items: list[dict[str, Any]]) -> None:
        self.store.set_meta(self._unmatched_meta_key(recording_id), json.dumps(items, ensure_ascii=False))

    def get_unmatched_speakers(self, recording_id: str, *, include_embeddings: bool = False) -> list[dict[str, Any]]:
        raw = self.store.get_meta(self._unmatched_meta_key(recording_id))
        if not raw:
            return []
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(items, list):
            return []
        out: list[dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict) or not it.get("sid"):
                continue
            if include_embeddings:
                out.append(dict(it))
            else:
                out.append({k: v for k, v in it.items() if k != "embedding"})
        return out

    def list_unmatched_recording_ids(self, *, limit: int | None = None) -> list[str]:
        """从全量 meta 表扫描所有仍存在待确认说话人的录音 ID，绝不因历史记录超过 50 条窗口而漏判歧义。"""
        prefix = "unmatched_vp:"
        out: list[str] = []
        for m_key, _ in self.store.list_meta_by_prefix(prefix):
            rec_id = m_key[len(prefix) :]
            if not rec_id:
                continue
            if self.get_unmatched_speakers(rec_id, include_embeddings=False):
                out.append(rec_id)
                if limit is not None and len(out) >= max(1, int(limit)):
                    break
        return out

    def find_latest_unmatched_recording_id(self) -> str | None:
        ids = self.list_unmatched_recording_ids(limit=1)
        return ids[0] if ids else None

    def confirm_unmatched_voiceprints(
        self,
        recording_id: str,
        mappings: dict[str, str],
        *,
        rewrite_docs: bool = True,
    ) -> dict[str, Any]:
        """根据用户确认的 {SPEAKER_XX: 备注名} 幂等入库声纹，并在完成文稿字面量回填后才消费待确认项。"""
        clean_map = {str(k).strip(): str(v).strip() for k, v in (mappings or {}).items() if str(k).strip() and str(v).strip()}
        if not clean_map:
            return {"ok": False, "error": "未提供有效的说话人备注映射（例如 {\"SPEAKER_00\": \"我\"}）"}

        candidates = self.get_unmatched_speakers(recording_id, include_embeddings=True)
        by_sid = {str(c.get("sid")): c for c in candidates}
        vp_store = VoiceprintStore(self.cfg.voiceprints_path)

        saved: list[dict[str, Any]] = []
        missing: list[str] = []
        applied_map: dict[str, str] = {}
        for sid, name in clean_map.items():
            cand = by_sid.get(sid)
            vec = cand.get("embedding") if isinstance(cand, dict) else None
            if not isinstance(vec, list) or not vec:
                missing.append(sid)
                continue
            samples = vp_store.add_embedding(
                name,
                [float(x) for x in vec],
                sample_key=f"{recording_id}:{sid}",
            )
            saved.append({"sid": sid, "name": name, "samples": samples})
            applied_map[sid] = name

        if not saved:
            return {
                "ok": False,
                "error": f"未在该条录音的待登记声纹中找到对应说话人：{', '.join(missing)}",
            }

        rewritten: list[str] = []
        rec = self.store.get(recording_id)
        if rewrite_docs and rec is not None:
            for field_name, raw_p in (("transcript", rec.transcript_path), ("analysis", rec.analysis_path)):
                if raw_p and replace_speaker_labels_in_markdown(Path(raw_p), applied_map):
                    rewritten.append(field_name)
            if rec.speakers_summary:
                new_sum = rec.speakers_summary
                for sid, name in applied_map.items():
                    rep_label = f"{sid}（已登记：{name}）"
                    new_sum = re.sub(
                        rf"(?<![A-Za-z0-9_]){re.escape(sid)}(?![A-Za-z0-9_])",
                        lambda _m, rep=rep_label: rep,
                        new_sum,
                    )
                self.store.update(recording_id, status=rec.status, speakers_summary=new_sum)

        remaining = [c for c in candidates if str(c.get("sid")) not in applied_map]
        self._save_unmatched_speakers(recording_id, remaining)

        return {
            "ok": True,
            "recording_id": recording_id,
            "saved": saved,
            "missing": missing,
            "rewritten": rewritten,
            "remaining_unmatched": [{k: v for k, v in c.items() if k != "embedding"} for c in remaining],
            "message": f"已记住 {len(saved)} 位说话人声纹（{'、'.join(s['name'] for s in saved)}），下次录音将自动识别！",
        }

    def submit_single_file(
        self,
        audio_path: Path,
        *,
        title: str = "",
        template_id: str = "",
        source_kind: str = "single_file",
        auto_analyze: bool = True,
    ) -> RecordingState:
        src = Path(audio_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"音频文件不存在：{src}")
        now_dt = datetime.now(SHANGHAI_TZ).replace(microsecond=0)
        dur = probe_duration_sec(src, self.cfg.ffprobe_bin) or 0.0
        rec_id = f"job_{uuid.uuid4().hex[:12]}"
        self.store.upsert_discovered(
            recording_id=rec_id,
            filename=src.name,
            title=(title or src.stem).strip() or "上传录音",
            recorded_at=now_dt.isoformat(),
            recorded_date=now_dt.strftime("%Y-%m-%d"),
            duration_sec=dur,
            source_kind=source_kind,
            audio_path=str(src),
            template_id=template_id or self.cfg.default_template_id,
            auto_analyze=auto_analyze,
        )
        rec = self.store.get(rec_id)
        assert rec is not None
        self._emit("job", {"recording_id": rec_id, "status": "discovered", "title": rec.title})
        return rec


class _DaemonLock:
    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fp = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fp.close()
            raise DaemonAlreadyRunningError(f"已有 voice-memo-review 实例正在运行（锁文件：{self.lock_path}）") from exc
        fp.seek(0)
        fp.truncate()
        fp.write(f"{os.getpid()}\n")
        fp.flush()
        self._fp = fp

    def release(self) -> None:
        if self._fp is not None:
            try:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
                self._fp.close()
            except OSError:
                pass
            self._fp = None


class VmrDaemon:
    """统一单守护：单实例锁 + 后台热启停监听 + 本地 127.0.0.1 REST/SSE API。"""

    def __init__(
        self,
        cfg: VoiceReviewConfig,
        *,
        host: str = "127.0.0.1",
        port: int | None = None,
        start_watcher: bool = True,
    ) -> None:
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("安全策略禁止绑定非回环地址，仅允许 127.0.0.1")
        self.cfg = cfg
        self.host = "127.0.0.1"
        self._requested_port = cfg.ui_port if port is None else int(port)
        self.port = 0
        self.token = consume_restart_token(cfg.vmr_home) or py_secrets.token_urlsafe(24)
        self._start_watcher = start_watcher
        self._autostart = AutostartManager.default(cfg.vmr_home)

        self.broadcaster = EventBroadcaster()
        self.store = StateStore(cfg.state_db)
        self.secrets = SecretStore(cfg.secrets_path)
        _pin_current_secret_origins(cfg, self.secrets)
        self.rules = RuleStudio(cfg.rules_dir)
        self.rules.ensure_initialized()
        try:
            self.rules.set_default_template(cfg.default_template_id)
        except Exception:
            pass
        self.executor = PipelineExecutor(
            cfg,
            store=self.store,
            secrets=self.secrets,
            rules=self.rules,
            on_event=self.broadcaster.publish,
        )

        self._lock = _DaemonLock(cfg.vmr_home / "daemon.lock")
        self._info_path = cfg.vmr_home / "daemon.json"
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._wake_w_fd: int = -1
        self._cfg_lock = threading.RLock()
        self._pending: dict[str, AudioCandidate] = {}
        self._scanner = self._build_scanner(cfg)

        self._httpd: ThreadingHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None
        self._update_thread: threading.Thread | None = None

    def active_jobs_count(self) -> int:
        return self.store.count_active()

    def schedule_graceful_restart(self, *, use_launchd: bool, disable_launchd_before_exit: bool = False) -> None:
        """延迟 0.35s 待 HTTP 响应发回浏览器后，启动脱离接力进程并优雅关闭当前守护。"""
        def _do() -> None:
            time.sleep(0.35)
            try:
                if disable_launchd_before_exit:
                    # 先准备接力进程，再移除 launchd 注册并退出，确保控制台不断联
                    spawn_restart_helper(
                        vmr_bin=self._autostart.vmr_bin,
                        vmr_home=self.cfg.vmr_home,
                        old_pid=os.getpid(),
                        token=self.token,
                        use_launchd=False,
                    )
                    self._autostart.disable(unload_now=True)
                else:
                    spawn_restart_helper(
                        vmr_bin=self._autostart.vmr_bin,
                        vmr_home=self.cfg.vmr_home,
                        old_pid=os.getpid(),
                        token=self.token,
                        use_launchd=use_launchd,
                    )
            except Exception as exc:
                logger.warning("触发热重启接力异常：%s", exc)
            finally:
                self._stop_event.set()
                self.wake_worker()

        threading.Thread(target=_do, daemon=True, name="vmr-restart-trigger").start()

    def _update_check_loop(self) -> None:
        """方案 B：启动 15 秒后静默检查一次（可被 stop 中断），随后每 24 小时检查一次，零干扰不撞限流。"""
        if self._stop_event.wait(timeout=15.0):
            return
        while not self._stop_event.is_set():
            try:
                from voice_review.updater import SelfUpdater
                upd = SelfUpdater.default(self.cfg)
                info = upd.check_latest(use_cache=True)
                if info.ok and info.has_update:
                    self.broadcaster.publish("update", info.to_dict())
            except Exception:
                pass
            if self._stop_event.wait(timeout=86400.0):
                break

    def _build_scanner(self, cfg: VoiceReviewConfig) -> MultiSourceScanner:
        since_dt = datetime.fromisoformat(cfg.import_since)
        if since_dt.tzinfo is None:
            since_dt = since_dt.replace(tzinfo=SHANGHAI_TZ)
        vm_base, drop_base = load_source_enable_baseline(cfg.vmr_home)
        return MultiSourceScanner(
            voice_memos_enabled=cfg.voice_memos_enabled,
            recordings_dir=cfg.recordings_dir,
            drop_folder_enabled=cfg.drop_folder_enabled,
            drop_folder_dir=cfg.drop_folder_dir,
            import_since=since_dt,
            min_duration_sec=cfg.min_duration_sec,
            debounce_sec=cfg.debounce_sec,
            ffprobe_bin=cfg.ffprobe_bin,
            vm_baseline_signatures=vm_base,
            drop_baseline_signatures=drop_base,
        )

    def _write_daemon_info(self) -> None:
        self._info_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"pid": os.getpid(), "host": self.host, "port": self.port, "token": self.token},
            ensure_ascii=False,
        )
        fd, tmp_name = tempfile.mkstemp(prefix=".daemon-", suffix=".tmp", dir=str(self._info_path.parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._info_path)
            os.chmod(self._info_path, 0o600)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def reload_from_disk(self) -> VoiceReviewConfig:
        with self._cfg_lock:
            new_cfg = load_config(self.cfg.config_path, vmr_home=self.cfg.vmr_home)
            self.cfg = new_cfg
            self.secrets = SecretStore(new_cfg.secrets_path)
            self.rules = RuleStudio(new_cfg.rules_dir)
            self.executor.reload_config(new_cfg)
            self._scanner = self._build_scanner(new_cfg)
            # 关闭某个来源后立即清空该来源尚未稳定的待入队缓存，杜绝关闭后残留入队
            for k in list(self._pending):
                cand = self._pending[k]
                if cand.source_kind == "voice_memos" and not new_cfg.voice_memos_enabled:
                    self._pending.pop(k, None)
                elif cand.source_kind == "drop_folder" and not new_cfg.drop_folder_enabled:
                    self._pending.pop(k, None)
            self._wake_event.set()
            return new_cfg

    def _sync_poller_template_path(self, active_tpl_path: Path) -> None:
        poller_dir = self.cfg.vmr_home / "workbuddy-poller"
        if not poller_dir.is_dir():
            return
        want_poller_enabled = self.cfg.analyzer_auto_provider == "workbuddy-poller"
        for fname in ("config.json", "active_config.json"):
            p = poller_dir / fname
            if not p.is_file():
                continue
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(obj, dict):
                    continue
                changed = False
                if obj.get("poller_enabled") != want_poller_enabled:
                    obj["poller_enabled"] = want_poller_enabled
                    changed = True
                if obj.get("follow_default_template", True) is not False and obj.get("template_path") != str(active_tpl_path):
                    obj["template_path"] = str(active_tpl_path)
                    changed = True
                if changed:
                    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.chmod(p, 0o600)
            except Exception:
                continue

    def _sync_default_template_to_config(self) -> None:
        try:
            active_tpl = self.rules.get_template()
            active_default = active_tpl.id
        except Exception:
            return
        if active_default and active_default != self.cfg.default_template_id:
            merged = config_to_dict(self.cfg)
            merged["default_template_id"] = active_default
            cfg_target = self.cfg.config_path or (self.cfg.vmr_home / "config.toml")
            save_config_dict(cfg_target, merged)
            self.reload_from_disk()
        self._sync_poller_template_path(active_tpl.path)

    def wake_worker(self) -> None:
        self._wake_event.set()
        fd = self._wake_w_fd
        if fd >= 0:
            try:
                os.write(fd, b"w")
            except OSError:
                pass

    def _scan_sources(self) -> int:
        if not self._start_watcher:
            return 0
        with self._cfg_lock:
            scanner = self._scanner
            vm_on = self.cfg.voice_memos_enabled
            drop_on = self.cfg.drop_folder_enabled
            if not (vm_on or drop_on):
                self._pending.clear()
                return 0
            try:
                default_tpl = self.rules.get_template().id
            except Exception:
                default_tpl = self.cfg.default_template_id
        now = time.monotonic()
        for cand in scanner.scan_candidates():
            if self.store.get(cand.recording_id) is None:
                self._pending[cand.recording_id] = cand
        enqueued = 0
        for rec_id in list(self._pending):
            cand = self._pending[rec_id]
            with self._cfg_lock:
                still_enabled = (
                    (cand.source_kind == "voice_memos" and self.cfg.voice_memos_enabled)
                    or (cand.source_kind == "drop_folder" and self.cfg.drop_folder_enabled)
                )
            if not still_enabled:
                self._pending.pop(rec_id, None)
                continue
            if self.store.get(rec_id) is not None:
                self._pending.pop(rec_id, None)
                continue
            if scanner.is_file_stable(cand, now_mono=now):
                inserted = self.store.upsert_discovered(
                    recording_id=cand.recording_id,
                    filename=cand.filename,
                    title=cand.title,
                    recorded_at=cand.recorded_at.isoformat(),
                    recorded_date=cand.recorded_date,
                    duration_sec=cand.duration_sec,
                    source_kind=cand.source_kind,
                    audio_path=str(cand.audio_path),
                    template_id=default_tpl,
                )
                if inserted:
                    enqueued += 1
                    self.broadcaster.publish("job", {"recording_id": cand.recording_id, "status": "discovered", "title": cand.title})
                self._pending.pop(rec_id, None)
        return enqueued

    def _worker_loop(self) -> None:
        kq = select.kqueue() if hasattr(select, "kqueue") else None
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        self._wake_w_fd = wake_w
        watch_fds: dict[Path, int] = {}

        def _sync_kqueue() -> None:
            if kq is None or not self._start_watcher:
                return
            with self._cfg_lock:
                desired = set(self._scanner.watch_paths())
            for old_p in list(watch_fds):
                if old_p not in desired:
                    try:
                        os.close(watch_fds.pop(old_p))
                    except OSError:
                        pass
            for p in desired:
                if p in watch_fds or not p.exists():
                    continue
                try:
                    fd = os.open(str(p), getattr(os, "O_EVTONLY", os.O_RDONLY))
                    ev = select.kevent(
                        fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                        fflags=(
                            select.KQ_NOTE_WRITE
                            | select.KQ_NOTE_EXTEND
                            | select.KQ_NOTE_RENAME
                            | select.KQ_NOTE_DELETE
                        ),
                    )
                    kq.control([ev], 0, 0)
                    watch_fds[p] = fd
                except OSError:
                    pass

        try:
            if kq is not None:
                kq.control(
                    [select.kevent(wake_r, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR)],
                    0,
                    0,
                )
            last_ext_tick = 0.0
            while not self._stop_event.is_set():
                # 源扫描与队列消费彻底异常隔离：即使无全盘权限也绝不阻塞投放箱或手动上传任务
                try:
                    _sync_kqueue()
                    self._scan_sources()
                except Exception as exc:
                    logger.warning("后台源扫描异常（已隔离，不影响队列消费）：%s", exc)

                try:
                    while not self._stop_event.is_set():
                        claimed = self.store.claim_next_pending()
                        if claimed is None:
                            break
                        nxt, prior_status = claimed
                        self.executor.process_one(nxt, auto_analyze=nxt.auto_analyze, already_claimed_from=prior_status)
                except Exception as exc:
                    logger.exception("后台队列任务处理异常：%s", exc)

                # 本地私有扩展低频定时心跳（默认每 60s 触发一次，无扩展时零开销）
                now_mono = time.monotonic()
                if now_mono - last_ext_tick >= 60.0:
                    last_ext_tick = now_mono
                    try:
                        self.executor.extensions.run_daemon_tick(
                            {
                                "now_ts": time.time(),
                                "vmr_home": str(self.cfg.vmr_home),
                                "output_dir": str(self.cfg.output_dir),
                                "cfg": self.cfg,
                                "store": self.store,
                                "rules": self.rules,
                                "broadcaster": self.broadcaster,
                            }
                        )
                    except Exception as exc:
                        logger.warning("本地扩展心跳异常（已隔离）：%s", exc)

                wait_sec = 2.0 if self._pending else (30.0 if kq is not None else 5.0)
                if kq is not None:
                    try:
                        events = kq.control(None, 8, wait_sec)
                        for ev in events:
                            if ev.ident == wake_r:
                                try:
                                    os.read(wake_r, 256)
                                except OSError:
                                    pass
                            elif ev.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME):
                                for p_key, fd in list(watch_fds.items()):
                                    if fd == ev.ident:
                                        try:
                                            os.close(fd)
                                        except OSError:
                                            pass
                                        watch_fds.pop(p_key, None)
                    except OSError:
                        self._wake_event.wait(timeout=min(wait_sec, 5.0))
                else:
                    self._wake_event.wait(timeout=wait_sec)
                self._wake_event.clear()
        finally:
            self._wake_w_fd = -1
            for fd in watch_fds.values():
                try:
                    os.close(fd)
                except OSError:
                    pass
            if kq is not None:
                try:
                    kq.close()
                except OSError:
                    pass
            for fd in (wake_r, wake_w):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _make_handler(self):
        daemon = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                msg = _QUERY_TOKEN_REDACT_RE.sub(r"\1***", format % args)
                logger.debug("HTTP %s", msg)

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _send_bytes(self, code: int, data: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _check_security(self, *, query_token: str = "") -> bool:
                raw_host = (self.headers.get("Host") or "").strip()
                host_name = (urllib.parse.urlsplit(f"//{raw_host}").hostname or "").lower() if raw_host else ""
                if not host_name or host_name not in _ALLOWED_HOSTS:
                    self._send_json(403, {"error": "缺失或非法 Host 请求头"})
                    return False
                origin = (self.headers.get("Origin") or "").strip()
                if origin:
                    parsed = urllib.parse.urlparse(origin)
                    o_scheme = (parsed.scheme or "").lower()
                    o_host = (parsed.hostname or "").lower()
                    o_port = parsed.port or (443 if o_scheme == "https" else 80)
                    if o_scheme != "http" or o_host not in _ALLOWED_HOSTS or (daemon.port and o_port != daemon.port):
                        self._send_json(403, {"error": "跨站或异端口 Origin 已被拒绝"})
                        return False
                supplied = (self.headers.get("X-VMR-Token") or query_token or "").strip()
                if not supplied or not hmac.compare_digest(supplied, daemon.token):
                    self._send_json(403, {"error": "缺少或无效的会话令牌（X-VMR-Token）"})
                    return False
                return True

            def _read_json(self) -> dict[str, Any] | None:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0:
                    return {}
                if length > MAX_JSON_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "JSON 请求体超出大小上限（2MB）"})
                    return None
                raw = self.rfile.read(length)
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"ok": False, "error": f"无效 JSON 请求体：{exc}"})
                    return None
                if not isinstance(parsed, dict):
                    self._send_json(400, {"ok": False, "error": "JSON 请求体必须为对象"})
                    return None
                return parsed

            def _stream_body_to_file(self, dst: Path, length: int) -> None:
                remaining = length
                with open(dst, "wb") as fh:
                    while remaining > 0:
                        chunk = self.rfile.read(min(262144, remaining))
                        if not chunk:
                            raise ConnectionError("客户端上传流提前中断")
                        fh.write(chunk)
                        remaining -= len(chunk)

            def _serve_static(self, rel_path: str) -> None:
                ui_root = WEB_UI_DIR.resolve()
                target = (ui_root / rel_path).resolve()
                if not target.is_relative_to(ui_root) or not target.is_file():
                    self._send_json(404, {"error": "资源不存在"})
                    return
                ext_map = {
                    ".html": "text/html; charset=utf-8",
                    ".js": "application/javascript; charset=utf-8",
                    ".css": "text/css; charset=utf-8",
                    ".svg": "image/svg+xml",
                }
                self._send_bytes(200, target.read_bytes(), ext_map.get(target.suffix.lower(), "application/octet-stream"))

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                q_tok = (qs.get("token") or [""])[0]

                if path == "/api/v1/health":
                    self._send_json(200, {"ok": True, "version": __version__, "pid": os.getpid()})
                    return
                if path in ("/", "/index.html"):
                    self._serve_static("index.html")
                    return
                if path.startswith("/assets/"):
                    self._serve_static(path[len("/assets/") :])
                    return

                if not self._check_security(query_token=q_tok):
                    return

                if path == "/api/v1/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    q = daemon.broadcaster.subscribe()
                    try:
                        self.wfile.write(b"event: hello\ndata: {\"ok\": true}\n\n")
                        self.wfile.flush()
                        while not daemon._stop_event.is_set():
                            try:
                                chunk = q.get(timeout=15.0)
                                if not chunk:
                                    break
                                self.wfile.write(chunk.encode("utf-8"))
                                self.wfile.flush()
                            except queue.Empty:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                    except OSError:
                        pass
                    finally:
                        daemon.broadcaster.unsubscribe(q)
                    return

                if path == "/api/v1/status":
                    cfg = daemon.cfg
                    autostart_st = daemon._autostart.status()
                    from voice_review.updater import SelfUpdater
                    from voice_review.workflow_builder import DEFAULT_AGY_MODEL, resolve_agy_cli_binary
                    cached_upd = SelfUpdater.default(cfg).read_cached_update()
                    use_agy_cli = strict_bool(cfg.transcriber_settings.get("use_agy_cli", False), default=False)
                    agy_cli_ready = bool(resolve_agy_cli_binary(str(cfg.transcriber_settings.get("agy_bin") or "")))
                    self._send_json(
                        200,
                        {
                            "version": __version__,
                            "pid": os.getpid(),
                            "port": daemon.port,
                            "watching": daemon._start_watcher and (cfg.voice_memos_enabled or cfg.drop_folder_enabled),
                            "voice_memos_enabled": cfg.voice_memos_enabled,
                            "drop_folder_enabled": cfg.drop_folder_enabled,
                            "drop_folder_dir": str(cfg.drop_folder_dir),
                            "autostart_supported": autostart_st.supported,
                            "autostart_enabled": autostart_st.enabled,
                            "autostart_loaded": autostart_st.loaded,
                            "active_jobs": daemon.active_jobs_count(),
                            "preprocessor_mode": cfg.preprocessor_mode,
                            "transcriber_provider": cfg.transcriber_provider,
                            "use_agy_cli": use_agy_cli,
                            "agy_model": str(cfg.transcriber_settings.get("agy_model") or DEFAULT_AGY_MODEL),
                            "agy_cli_ready": agy_cli_ready,
                            "analyzer_auto_provider": cfg.analyzer_auto_provider,
                            "fluidaudio_ready": cfg.fluidaudio_bin is not None,
                            "ffmpeg_ready": bool(shutil.which(cfg.ffmpeg_bin) or Path(cfg.ffmpeg_bin).is_file()),
                            "agentapi_ready": cfg.agentapi_bin.is_file(),
                            "codex_ready": bool(shutil.which(cfg.codex_bin) or Path(cfg.codex_bin).is_file()),
                            "claude_ready": bool(shutil.which(cfg.claude_bin) or Path(cfg.claude_bin).is_file()),
                            "update_available": bool(cached_upd and cached_upd.has_update),
                            "latest_version": cached_upd.latest_version if cached_upd else __version__,
                            "release_notes": cached_upd.release_notes if cached_upd else "",
                            "release_url": cached_upd.release_url if cached_upd else "",
                        },
                    )
                    return

                if path == "/api/v1/autostart":
                    self._send_json(200, daemon._autostart.status().to_dict())
                    return

                if path == "/api/v1/config":
                    self._send_json(
                        200,
                        {
                            "config": config_to_dict(daemon.cfg),
                            "secrets": daemon.secrets.masked_all(),
                        },
                    )
                    return

                if path == "/api/v1/jobs":
                    status_filter = (qs.get("status") or [None])[0]
                    limit = int((qs.get("limit") or ["50"])[0])
                    jobs = [r.to_dict() for r in daemon.store.list_recent(limit=limit, status=status_filter)]
                    self._send_json(200, {"jobs": jobs})
                    return

                m_content = re.fullmatch(r"/api/v1/jobs/([^/]+)/content", path)
                if m_content:
                    rec_id = urllib.parse.unquote(m_content.group(1))
                    rec = daemon.store.get(rec_id)
                    if rec is None:
                        self._send_json(404, {"error": "记录不存在"})
                        return
                    t_text = Path(rec.transcript_path).read_text(encoding="utf-8") if rec.transcript_path and Path(rec.transcript_path).is_file() else ""
                    a_text = Path(rec.analysis_path).read_text(encoding="utf-8") if rec.analysis_path and Path(rec.analysis_path).is_file() else ""
                    unmatched = daemon.executor.get_unmatched_speakers(rec_id, include_embeddings=False)
                    self._send_json(200, {"job": rec.to_dict(), "transcript": t_text, "analysis": a_text, "unmatched_speakers": unmatched})
                    return

                if path == "/api/v1/templates":
                    self._send_json(200, {"templates": [t.to_dict() for t in daemon.rules.list_templates()]})
                    return

                if path == "/api/v1/rules/meta":
                    self._send_json(
                        200,
                        {
                            "glossary": daemon.rules.get_glossary(raw=True),
                            "persona": daemon.rules.get_persona(raw=True),
                        },
                    )
                    return

                if path == "/api/v1/voiceprints":
                    vp = VoiceprintStore(daemon.cfg.voiceprints_path)
                    self._send_json(
                        200,
                        {"voiceprints": [{"name": n, "samples": c} for n, c in vp.list_summary()]},
                    )
                    return

                if path == "/api/v1/integrations":
                    try:
                        from voice_review.installer import ClientInstaller
                        inst = ClientInstaller.default()
                        detected = {k: v.to_dict() for k, v in inst.detect_clients().items()}
                        self._send_json(200, {"clients": detected})
                    except Exception as exc:
                        self._send_json(200, {"clients": {}, "error": str(exc)})
                    return

                if path == "/api/v1/extensions":
                    exts = [e.to_dict() for e in daemon.executor.extensions.list_extensions()]
                    self._send_json(200, {"extensions": exts})
                    return

                if path == "/api/v1/update/check":
                    try:
                        from voice_review.updater import SelfUpdater
                        upd = SelfUpdater.default(daemon.cfg)
                        use_cache = (qs.get("cached") or ["0"])[0] in ("1", "true", "yes")
                        info = upd.check_latest(use_cache=use_cache)
                        self._send_json(200, info.to_dict())
                    except Exception as exc:
                        self._send_json(200, {"ok": False, "current_version": __version__, "error": str(exc)})
                    return

                self._send_json(404, {"error": f"未知接口：{path}"})

            def do_PUT(self) -> None:  # noqa: N802
                if not self._check_security():
                    return
                path = urllib.parse.urlparse(self.path).path
                body = self._read_json()
                if body is None:
                    return

                if path == "/api/v1/config":
                    with daemon._cfg_lock:
                        _pin_current_secret_origins(daemon.cfg, daemon.secrets)
                        merged = config_to_dict(daemon.cfg)
                        secrets_patch = body.pop("secrets", None)
                        delete_secrets = list(body.pop("delete_secrets", None) or [])
                        import_history = strict_bool(body.pop("import_history", False), default=False)
                        explicit_since = "import_since" in body and bool(str(body.get("import_since") or "").strip())
                        for k, v in body.items():
                            if k == "transcriber" and isinstance(v, dict):
                                new_tp = str(v.get("provider") or daemon.cfg.transcriber_provider).strip().lower()
                                if new_tp == daemon.cfg.transcriber_provider:
                                    base_tr = dict(merged.get("transcriber") or {})
                                    base_tr.update(v)
                                    base_tr["provider"] = new_tp
                                    merged["transcriber"] = base_tr
                                else:
                                    merged["transcriber"] = dict(v, provider=new_tp)
                            elif k == "analyzer" and isinstance(v, dict):
                                new_ap = str(v.get("auto_provider") or daemon.cfg.analyzer_auto_provider).strip().lower()
                                if new_ap == daemon.cfg.analyzer_auto_provider:
                                    base_an = dict(merged.get("analyzer") or {})
                                    base_an.update(v)
                                    base_an["auto_provider"] = new_ap
                                    merged["analyzer"] = base_an
                                else:
                                    merged["analyzer"] = dict(v, auto_provider=new_ap)
                            elif isinstance(v, dict) and isinstance(merged.get(k), dict):
                                merged[k].update(v)
                            else:
                                merged[k] = v

                        ok, msg = validate_config_dict(merged)
                        if not ok:
                            self._send_json(400, {"ok": False, "error": msg})
                            return

                        apply_source_transition_policy(
                            daemon.cfg,
                            merged,
                            explicit_import_since=explicit_since,
                            import_history=import_history,
                        )

                        try:
                            secret_origins = _build_secret_origins_for_config(merged)
                            norm_origins = {sk: normalize_url_origin(u) for sk, u in secret_origins.items() if u.strip()}
                        except ValueError as exc:
                            self._send_json(400, {"ok": False, "error": str(exc)})
                            return

                        # 先在内存/临时文件完成候选配置全量解析校验，通过后再提交密钥与磁盘配置
                        try:
                            with tempfile.TemporaryDirectory(prefix="vmr-cfg-check-") as cdir:
                                chk_p = Path(cdir) / "config.toml"
                                save_config_dict(chk_p, merged)
                                load_config(chk_p, vmr_home=daemon.cfg.vmr_home)
                        except Exception as exc:
                            self._send_json(400, {"ok": False, "error": f"配置校验未通过：{exc}"})
                            return

                        patch_dict = dict(secrets_patch) if isinstance(secrets_patch, dict) else {}
                        legacy_gem = str(patch_dict.get("gemini_api_key") or "").strip()
                        if legacy_gem and "****" not in legacy_gem:
                            tr_d = merged.get("transcriber") if isinstance(merged.get("transcriber"), dict) else {}
                            an_d = merged.get("analyzer") if isinstance(merged.get("analyzer"), dict) else {}
                            tp_now = str(tr_d.get("provider") or "")
                            ap_now = str(an_d.get("auto_provider") or "")
                            if tp_now == "gemini-api" and ap_now == "gemini-llm" and "gemini_api_key" not in norm_origins:
                                self._send_json(
                                    400,
                                    {
                                        "ok": False,
                                        "error": "转写与分析使用了不同的 Gemini 服务地址，请分别传入 gemini_transcriber_api_key 与 gemini_analyzer_api_key",
                                    },
                                )
                                return
                            if tp_now == "gemini-api" and "gemini_transcriber_api_key" not in patch_dict:
                                patch_dict["gemini_transcriber_api_key"] = legacy_gem
                            if ap_now == "gemini-llm" and "gemini_analyzer_api_key" not in patch_dict:
                                patch_dict["gemini_analyzer_api_key"] = legacy_gem

                        if "default_template_id" in body and str(merged.get("default_template_id") or "").strip():
                            try:
                                synced_tpl = daemon.rules.set_default_template(str(merged["default_template_id"]).strip())
                                merged["default_template_id"] = synced_tpl.id
                            except Exception as exc:
                                self._send_json(400, {"ok": False, "error": str(exc)})
                                return

                        # 跨 Origin 修改 base_url 且未提供新明文 Key 时，立即清除旧供应商密钥绑定，杜绝复用旧凭证
                        for sk, new_orig in norm_origins.items():
                            supplied_val = str(patch_dict.get(sk) or "").strip()
                            has_new_plain = bool(supplied_val and "****" not in supplied_val)
                            old_orig = daemon.secrets.get_origin(sk)
                            if not has_new_plain and old_orig and old_orig != new_orig:
                                if sk not in delete_secrets:
                                    delete_secrets.append(sk)

                        try:
                            if patch_dict or delete_secrets:
                                daemon.secrets.update_many(
                                    patch_dict,
                                    delete_keys=delete_secrets,
                                    origins=norm_origins,
                                )
                            cfg_target = daemon.cfg.config_path or (daemon.cfg.vmr_home / "config.toml")
                            save_config_dict(cfg_target, merged)
                            new_cfg = daemon.reload_from_disk()
                            try:
                                daemon._sync_poller_template_path(daemon.rules.get_template().path)
                            except Exception:
                                pass
                        except Exception as exc:
                            self._send_json(400, {"ok": False, "error": str(exc)})
                            return

                    self._send_json(
                        200,
                        {"ok": True, "config": config_to_dict(new_cfg), "secrets": daemon.secrets.masked_all()},
                    )
                    return

                if path == "/api/v1/rules/meta":
                    if "glossary" in body:
                        daemon.rules.save_glossary(str(body.get("glossary") or ""))
                    if "persona" in body:
                        daemon.rules.save_persona(str(body.get("persona") or ""))
                    self._send_json(200, {"ok": True})
                    return

                m_ext = re.fullmatch(r"/api/v1/extensions/([^/]+)", path)
                if m_ext:
                    try:
                        ext_id = urllib.parse.unquote(m_ext.group(1))
                        updated = daemon.executor.extensions.set_enabled(ext_id, body.get("enabled", True) is True)
                        self._send_json(200, {"ok": True, "extension": updated.to_dict()})
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                if path == "/api/v1/autostart":
                    want = strict_bool(body.get("enabled", False), default=False)
                    st_before = daemon._autostart.status()
                    if not st_before.supported:
                        self._send_json(400, {"ok": False, "error": "开机自启目前仅支持 macOS（launchd）"})
                        return
                    if want:
                        daemon._autostart.write_plist()
                        if not st_before.loaded:
                            # 交由 launchd 接管并沿用当前会话令牌
                            daemon.schedule_graceful_restart(use_launchd=True)
                            self._send_json(
                                200,
                                {
                                    "ok": True,
                                    "enabled": True,
                                    "restarting": True,
                                    "message": "已开启开机自启，正在交由 macOS 后台接管…",
                                },
                            )
                            return
                        self._send_json(200, {"ok": True, "enabled": True, "restarting": False, "message": "开机自启已启用"})
                        return
                    else:
                        if st_before.loaded:
                            daemon.schedule_graceful_restart(use_launchd=False, disable_launchd_before_exit=True)
                            self._send_json(
                                200,
                                {
                                    "ok": True,
                                    "enabled": False,
                                    "restarting": True,
                                    "message": "已关闭开机自启（本次控制台保持在线）",
                                },
                            )
                            return
                        ok_dis, msg_dis = daemon._autostart.disable(unload_now=False)
                        self._send_json(200 if ok_dis else 400, {"ok": ok_dis, "enabled": False, "restarting": False, "message": msg_dis})
                        return

                self._send_json(404, {"error": f"未知接口：{path}"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_security():
                    return
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                if path == "/api/v1/jobs/upload":
                    qs = urllib.parse.parse_qs(parsed.query)
                    raw_name = (qs.get("filename") or ["upload.m4a"])[0]
                    safe_name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", Path(raw_name).name) or "upload.m4a"
                    template_id = (qs.get("template_id") or [""])[0]
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0:
                        self._send_json(400, {"error": "上传音频为空"})
                        return
                    if length > MAX_AUDIO_UPLOAD_BYTES:
                        self._send_json(413, {"error": "上传音频超出大小限制（最大 512MB）"})
                        return
                    up_dir = daemon.cfg.work_dir / "uploads"
                    up_dir.mkdir(parents=True, exist_ok=True)
                    dst = up_dir / f"{uuid.uuid4().hex[:8]}_{safe_name}"
                    try:
                        self._stream_body_to_file(dst, length)
                    except Exception as exc:
                        dst.unlink(missing_ok=True)
                        self._send_json(400, {"error": f"接收上传音频失败：{exc}"})
                        return
                    rec = daemon.executor.submit_single_file(dst, title=Path(raw_name).stem, template_id=template_id)
                    daemon.wake_worker()
                    self._send_json(200, {"ok": True, "recording_id": rec.recording_id, "job": rec.to_dict()})
                    return

                if path == "/api/v1/voiceprints/upload":
                    qs = urllib.parse.parse_qs(parsed.query)
                    name = (qs.get("name") or [""])[0].strip()
                    raw_name = (qs.get("filename") or ["sample.m4a"])[0]
                    if not name:
                        self._send_json(400, {"error": "请填写说话人姓名"})
                        return
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0:
                        self._send_json(400, {"error": "上传样音为空"})
                        return
                    if length > MAX_VOICEPRINT_UPLOAD_BYTES:
                        self._send_json(413, {"error": "声纹样音超出大小限制（最大 32MB，建议上传 10~30 秒清晰片段）"})
                        return
                    safe_vp_name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", Path(raw_name).name) or "sample.m4a"
                    with tempfile.TemporaryDirectory(prefix="vmr-vp-") as td:
                        tmp_audio = Path(td) / safe_vp_name
                        try:
                            self._stream_body_to_file(tmp_audio, length)
                            diarizer = FluidAudioDiarizer(
                                fluidaudio_bin=daemon.cfg.fluidaudio_bin,
                                ffmpeg_bin=daemon.cfg.ffmpeg_bin,
                                voiceprints_path=daemon.cfg.voiceprints_path,
                            )
                            count, talk_sec = diarizer.enroll_from_audio(name, tmp_audio)
                        except Exception as exc:
                            self._send_json(400, {"ok": False, "error": str(exc)})
                            return
                    self._send_json(200, {"ok": True, "name": name, "samples": count, "talk_sec": round(talk_sec, 1)})
                    return

                body = self._read_json()
                if body is None:
                    return

                if path == "/api/v1/jobs/wake":
                    daemon.wake_worker()
                    self._send_json(200, {"ok": True})
                    return

                if path == "/api/v1/jobs/submit":
                    audio_p = Path(str(body.get("audio_path") or "")).expanduser()
                    try:
                        rec = daemon.executor.submit_single_file(
                            audio_p,
                            title=str(body.get("title") or ""),
                            template_id=str(body.get("template_id") or ""),
                            auto_analyze=bool(body.get("auto_analyze", True)),
                        )
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    daemon.wake_worker()
                    self._send_json(200, {"ok": True, "recording_id": rec.recording_id, "job": rec.to_dict()})
                    return

                m_ana = re.fullmatch(r"/api/v1/jobs/([^/]+)/analyze", path)
                if m_ana:
                    rec_id = urllib.parse.unquote(m_ana.group(1))
                    res = daemon.executor.run_analysis_only(
                        rec_id,
                        template_id=body.get("template_id"),
                        override_provider=body.get("provider"),
                        respect_backoff=False,
                    )
                    self._send_json(200 if res.ok else 400, {"ok": res.ok, "status": res.status, "error": res.error})
                    return

                m_vp_confirm = re.fullmatch(r"/api/v1/jobs/([^/]+)/voiceprints", path)
                if m_vp_confirm:
                    rec_id = urllib.parse.unquote(m_vp_confirm.group(1))
                    mappings = body.get("mappings") if isinstance(body.get("mappings"), dict) else {}
                    rewrite_docs = bool(body.get("rewrite_docs", True))
                    res = daemon.executor.confirm_unmatched_voiceprints(rec_id, mappings, rewrite_docs=rewrite_docs)
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                m_open_chat = re.fullmatch(r"/api/v1/jobs/([^/]+)/open-chat", path)
                if m_open_chat:
                    from voice_review.analyzers import open_job_desktop_chat

                    rec_id = urllib.parse.unquote(m_open_chat.group(1))
                    rec = daemon.store.get(rec_id)
                    if rec is None:
                        self._send_json(404, {"ok": False, "error": "记录不存在"})
                        return
                    ok_open, msg_open = open_job_desktop_chat(daemon.cfg, rec.chat_url)
                    self._send_json(200 if ok_open else 400, {"ok": ok_open, "message": msg_open})
                    return

                m_retry = re.fullmatch(r"/api/v1/jobs/([^/]+)/retry", path)
                if m_retry:
                    rec_id = urllib.parse.unquote(m_retry.group(1))
                    ok_rst, rst_st = daemon.store.try_reset_for_retry(rec_id)
                    if not ok_rst:
                        if rst_st == "not_found":
                            self._send_json(404, {"ok": False, "error": "记录不存在"})
                        else:
                            self._send_json(200, {"ok": True, "already_running": True, "status": rst_st})
                        return
                    daemon.wake_worker()
                    self._send_json(200, {"ok": True})
                    return

                if path == "/api/v1/providers/claude-login":
                    from voice_review.config import check_claude_auth_status

                    exe, logged_in, _ = check_claude_auth_status(daemon.cfg.claude_bin)
                    if not exe:
                        self._send_json(400, {"ok": False, "message": "未检测到官方 Claude 桌面版，请先安装 Claude 桌面版"})
                        return
                    if logged_in is True:
                        self._send_json(200, {"ok": True, "already_logged_in": True, "message": "官方 Claude 账号已登录，可直接自动弹出桌面对话"})
                        return
                    try:
                        subprocess.Popen(
                            [exe, "auth", "login", "--claudeai"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "already_logged_in": False,
                                "message": "已在浏览器打开官方 Claude 授权页；点「允许」完成后，点击「测试连通」确认即可自动弹出桌面对话",
                            },
                        )
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "message": f"启动官方 Claude 授权失败：{exc}"})
                    return

                if path == "/api/v1/providers/test":
                    kind = str(body.get("kind") or "transcriber")
                    _pin_current_secret_origins(daemon.cfg, daemon.secrets)
                    test_cfg = daemon.cfg
                    test_secrets = daemon.secrets
                    if isinstance(body.get("transcriber"), dict) or isinstance(body.get("analyzer"), dict) or isinstance(body.get("secrets"), dict):
                        with tempfile.TemporaryDirectory(prefix="vmr-test-") as tdir:
                            td = Path(tdir)
                            tmp_dict = config_to_dict(daemon.cfg)
                            if isinstance(body.get("transcriber"), dict):
                                bt = body["transcriber"]
                                ntp = str(bt.get("provider") or daemon.cfg.transcriber_provider).strip().lower()
                                if ntp == daemon.cfg.transcriber_provider:
                                    merged_tr = dict(tmp_dict.get("transcriber") or {})
                                    merged_tr.update(bt)
                                    merged_tr["provider"] = ntp
                                    tmp_dict["transcriber"] = merged_tr
                                else:
                                    tmp_dict["transcriber"] = dict(bt, provider=ntp)
                            if isinstance(body.get("analyzer"), dict):
                                ba = body["analyzer"]
                                nap = str(ba.get("auto_provider") or daemon.cfg.analyzer_auto_provider).strip().lower()
                                if nap == daemon.cfg.analyzer_auto_provider:
                                    merged_an = dict(tmp_dict.get("analyzer") or {})
                                    merged_an.update(ba)
                                    merged_an["auto_provider"] = nap
                                    tmp_dict["analyzer"] = merged_an
                                else:
                                    tmp_dict["analyzer"] = dict(ba, auto_provider=nap)
                            try:
                                test_origins = _build_secret_origins_for_config(tmp_dict, test_kind=kind)
                                norm_test_origins = {sk: normalize_url_origin(u) for sk, u in test_origins.items() if u.strip()}
                            except ValueError as exc:
                                self._send_json(200, {"ok": False, "message": str(exc)})
                                return
                            tmp_cfg_p = td / "config.toml"
                            save_config_dict(tmp_cfg_p, tmp_dict)
                            test_cfg = load_config(tmp_cfg_p, vmr_home=td)
                            if daemon.secrets.path.is_file():
                                shutil.copy2(daemon.secrets.path, test_cfg.secrets_path)
                                os.chmod(test_cfg.secrets_path, 0o600)
                            test_secrets = SecretStore(test_cfg.secrets_path)
                            if isinstance(body.get("secrets"), dict):
                                test_sec_patch = dict(body["secrets"])
                                leg_test_gem = str(test_sec_patch.get("gemini_api_key") or "").strip()
                                if leg_test_gem and "****" not in leg_test_gem:
                                    if kind == "analyzer" and "gemini_analyzer_api_key" not in test_sec_patch:
                                        test_sec_patch["gemini_analyzer_api_key"] = leg_test_gem
                                    elif kind != "analyzer" and "gemini_transcriber_api_key" not in test_sec_patch:
                                        test_sec_patch["gemini_transcriber_api_key"] = leg_test_gem
                                test_secrets.update_many(test_sec_patch, origins=norm_test_origins)
                            if kind == "analyzer":
                                ok, msg = test_analyzer_connection(test_cfg, test_secrets)
                            else:
                                ok, msg = test_transcriber_connection(test_cfg, test_secrets)
                            self._send_json(200, {"ok": ok, "message": msg})
                            return
                    if kind == "analyzer":
                        ok, msg = test_analyzer_connection(test_cfg, test_secrets)
                    else:
                        ok, msg = test_transcriber_connection(test_cfg, test_secrets)
                    self._send_json(200, {"ok": ok, "message": msg})
                    return

                if path == "/api/v1/templates":
                    try:
                        is_def = body.get("is_default", False) is True
                        tpl = daemon.rules.save_template(
                            str(body.get("id") or ""),
                            name=str(body.get("name") or ""),
                            description=str(body.get("description") or ""),
                            body=str(body.get("body") or ""),
                            is_default=is_def,
                        )
                        daemon._sync_default_template_to_config()
                        tpl = daemon.rules.get_template(tpl.id)
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, "template": tpl.to_dict()})
                    return

                if path == "/api/v1/templates/preview":
                    try:
                        draft_body = body.get("body")
                        sample_title = str(body.get("title") or "示例项目周会")
                        sample_rec_at = datetime.now(SHANGHAI_TZ).replace(microsecond=0).isoformat()
                        extra_secs = daemon.executor.extensions.run_before_prompt(
                            {
                                "recording_id": "preview",
                                "title": sample_title,
                                "recorded_at": sample_rec_at,
                                "duration_sec": 1800.0,
                                "speakers_summary": "- SPEAKER_00 -> 已确认真名：说话人A（约 15.0 分钟）",
                                "transcript_path": str(daemon.cfg.transcripts_dir / "示例｜转录稿.md"),
                                "analysis_path": str(daemon.cfg.output_dir / "示例｜分析稿.md"),
                                "template_id": str(body.get("template_id") or daemon.cfg.default_template_id),
                                "vmr_home": str(daemon.cfg.vmr_home),
                                "output_dir": str(daemon.cfg.output_dir),
                                "is_preview": True,
                            }
                        )
                        if isinstance(draft_body, str) and draft_body.strip():
                            tpl_name = str(body.get("name") or body.get("template_id") or "当前编辑模板")
                            persona = daemon.rules.get_persona()
                            parts = [
                                "## 录音元数据",
                                f"- **录制时间**：{sample_rec_at}",
                                f"- **标题**：{sample_title}",
                                "- **音频时长**：30分00秒",
                                f"- **选用分析模板**：{tpl_name}（草稿实时预览）",
                                "- **声纹与说话人概况**：",
                                "- SPEAKER_00 -> 已确认真名：说话人A（约 15.0 分钟）",
                            ]
                            if persona:
                                parts.extend(["", "## 用户背景说明", persona])
                            for sec in extra_secs:
                                parts.extend(["", sec])
                            parts.extend(["", f"## 分析规则（模板：{tpl_name}）", draft_body.strip()])
                            parts.extend(["", "## 完整转录稿正文", str(body.get("sample_transcript") or "## 00:00:05 **说话人A**\n（此处将填入完整转录稿正文）")])
                            prompt = "\n".join(parts).strip() + "\n"
                        else:
                            prompt = daemon.rules.compose_analysis_prompt(
                                template_id=body.get("template_id"),
                                title=sample_title,
                                recorded_at=sample_rec_at,
                                duration_sec=1800.0,
                                speakers_summary="- SPEAKER_00 -> 已确认真名：说话人A（约 15.0 分钟）",
                                transcript_text=str(body.get("sample_transcript") or "## 00:00:05 **说话人A**\n（此处将填入完整转录稿正文）"),
                                extra_sections=extra_secs,
                            )
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, "prompt": prompt})
                    return

                m_reset = re.fullmatch(r"/api/v1/templates/([^/]+)/reset", path)
                if m_reset:
                    try:
                        tpl = daemon.rules.reset_builtin_template(urllib.parse.unquote(m_reset.group(1)))
                        daemon._sync_default_template_to_config()
                        tpl = daemon.rules.get_template(tpl.id)
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, "template": tpl.to_dict()})
                    return

                if path == "/api/v1/integrations/install":
                    try:
                        from voice_review.installer import ClientInstaller
                        targets = body.get("targets")
                        res = ClientInstaller.default().install(targets=targets)
                        failed = [k for k, v in res.items() if not v.ok]
                        all_ok = len(failed) == 0
                        err_msg = "；".join(f"{k}: {res[k].message}" for k in failed) if failed else ""
                        self._send_json(
                            200 if all_ok else 400,
                            {"ok": all_ok, "error": err_msg, "results": {k: v.to_dict() for k, v in res.items()}},
                        )
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                if path == "/api/v1/integrations/uninstall":
                    try:
                        from voice_review.installer import ClientInstaller
                        targets = body.get("targets")
                        res = ClientInstaller.default().uninstall(targets=targets)
                        failed = [k for k, v in res.items() if not v.ok]
                        all_ok = len(failed) == 0
                        err_msg = "；".join(f"{k}: {res[k].message}" for k in failed) if failed else ""
                        self._send_json(
                            200 if all_ok else 400,
                            {"ok": all_ok, "error": err_msg, "results": {k: v.to_dict() for k, v in res.items()}},
                        )
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                if path == "/api/v1/update/apply":
                    try:
                        force = bool(body.get("force", False))
                        auto_restart = bool(body.get("auto_restart", True))
                        busy_cnt = daemon.active_jobs_count()
                        if busy_cnt > 0 and not force:
                            self._send_json(
                                409,
                                {
                                    "ok": False,
                                    "busy": True,
                                    "error": f"当前有 {busy_cnt} 条录音正在转写或分析，为防止中断请等待完成后再一键更新。",
                                },
                            )
                            return
                        from voice_review.updater import SelfUpdater
                        upd = SelfUpdater.default(daemon.cfg)
                        info = upd.check_latest(use_cache=False)
                        if not info.ok or not info.download_url:
                            self._send_json(400, {"ok": False, "error": info.error or "当前无可用下载包"})
                            return
                        res = upd.apply_update(info.download_url, info.sha256)
                        if not res.ok:
                            self._send_json(400, res.to_dict())
                            return
                        payload = res.to_dict()
                        if auto_restart:
                            use_ld = daemon._autostart.status().enabled
                            daemon.schedule_graceful_restart(use_launchd=use_ld)
                            payload["restarting"] = True
                            payload["message"] = (res.message + "；正在自动重启后台守护并刷新页面…")
                        self._send_json(200, payload)
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                self._send_json(404, {"error": f"未知接口：{path}"})

            def do_DELETE(self) -> None:  # noqa: N802
                if not self._check_security():
                    return
                path = urllib.parse.urlparse(self.path).path
                m_tpl = re.fullmatch(r"/api/v1/templates/([^/]+)", path)
                if m_tpl:
                    ok = daemon.rules.delete_template(urllib.parse.unquote(m_tpl.group(1)))
                    if ok:
                        daemon._sync_default_template_to_config()
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                m_vp = re.fullmatch(r"/api/v1/voiceprints/([^/]+)", path)
                if m_vp:
                    vp = VoiceprintStore(daemon.cfg.voiceprints_path)
                    ok = vp.delete(urllib.parse.unquote(m_vp.group(1)))
                    self._send_json(200 if ok else 404, {"ok": ok})
                    return
                self._send_json(404, {"error": f"未知接口：{path}"})

        return _Handler

    def start_in_thread(self) -> DaemonInfo:
        self._lock.acquire()
        try:
            self._stop_event.clear()
            handler_cls = self._make_handler()
            try:
                self._httpd = _QuietThreadingHTTPServer((self.host, self._requested_port), handler_cls)
            except OSError:
                self._httpd = _QuietThreadingHTTPServer((self.host, 0), handler_cls)
            self._httpd.daemon_threads = True
            self.port = int(self._httpd.server_address[1])
            self._write_daemon_info()
            self.store.reset_in_flight(caller_pid=os.getpid())

            self._http_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="vmr-http")
            self._http_thread.start()
            self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="vmr-worker")
            self._worker_thread.start()
            self._update_thread = threading.Thread(target=self._update_check_loop, daemon=True, name="vmr-update-check")
            self._update_thread.start()
            return DaemonInfo(pid=os.getpid(), host=self.host, port=self.port, token=self.token)
        except Exception:
            self._lock.release()
            raise

    def stop(self) -> None:
        self._stop_event.set()
        self.wake_worker()
        self.broadcaster.close_all()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=3.0)
            self._worker_thread = None
        if self._http_thread is not None:
            self._http_thread.join(timeout=3.0)
            self._http_thread = None
        if self._update_thread is not None:
            self._update_thread.join(timeout=2.0)
            self._update_thread = None
        try:
            self._info_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._lock.release()

    def serve_forever(self) -> None:
        info = self.start_in_thread()
        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, lambda *_: self._stop_event.set())
        signal.signal(signal.SIGTERM, lambda *_: self._stop_event.set())
        logger.info("voice-memo-review 单守护已启动（PID=%d，控制台=%s）", info.pid, info.base_url)
        try:
            while not self._stop_event.is_set():
                time.sleep(0.5)
        finally:
            self.stop()
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
