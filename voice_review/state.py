"""轻量 SQLite 状态存储（原子条件领取、按实际磁盘产物精准恢复、区分等待工作流与可重试分析状态）。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Iterator

ACTIVE_IN_FLIGHT_STATUSES = ("preparing", "transcribing", "analyzing")


@dataclass(frozen=True)
class RecordingState:
    recording_id: str
    filename: str
    title: str
    recorded_at: str
    recorded_date: str
    duration_sec: float
    status: str
    transcript_path: str
    analysis_path: str
    workflow_script_path: str
    last_error: str
    source_kind: str = "voice_memos"
    audio_path: str = ""
    template_id: str = ""
    speakers_summary: str = ""
    retry_count: int = 0
    next_retry_at: float = 0.0
    progress_done: int = 0
    progress_total: int = 0
    batch_count: int = 0
    segment_count: int = 0
    auto_analyze: bool = True
    chat_url: str = ""

    def to_dict(self) -> dict:
        return {
            "recording_id": self.recording_id,
            "filename": self.filename,
            "title": self.title,
            "recorded_at": self.recorded_at,
            "recorded_date": self.recorded_date,
            "duration_sec": self.duration_sec,
            "status": self.status,
            "transcript_path": self.transcript_path,
            "analysis_path": self.analysis_path,
            "workflow_script_path": self.workflow_script_path,
            "last_error": self.last_error,
            "source_kind": self.source_kind,
            "audio_path": self.audio_path,
            "template_id": self.template_id,
            "speakers_summary": self.speakers_summary,
            "retry_count": self.retry_count,
            "next_retry_at": self.next_retry_at,
            "progress_done": self.progress_done,
            "progress_total": self.progress_total,
            "batch_count": self.batch_count,
            "segment_count": self.segment_count,
            "auto_analyze": self.auto_analyze,
            "chat_url": self.chat_url,
        }


_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("source_kind", "TEXT DEFAULT 'voice_memos'"),
    ("audio_path", "TEXT DEFAULT ''"),
    ("template_id", "TEXT DEFAULT ''"),
    ("speakers_summary", "TEXT DEFAULT ''"),
    ("retry_count", "INTEGER DEFAULT 0"),
    ("next_retry_at", "REAL DEFAULT 0"),
    ("progress_done", "INTEGER DEFAULT 0"),
    ("progress_total", "INTEGER DEFAULT 0"),
    ("batch_count", "INTEGER DEFAULT 0"),
    ("segment_count", "INTEGER DEFAULT 0"),
    ("auto_analyze", "INTEGER DEFAULT 1"),
    ("chat_url", "TEXT DEFAULT ''"),
    ("worker_pid", "INTEGER DEFAULT 0"),
    ("heartbeat_at", "REAL DEFAULT 0"),
)

_RETRY_BACKOFFS = (30.0, 120.0, 300.0)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _file_nonempty(raw_path: str) -> bool:
    """校验磁盘上的转录稿或工作流文件真实存在且包含非空白有效文本。"""
    if not raw_path:
        return False
    try:
        p = Path(raw_path).expanduser()
        if not p.is_file() or p.stat().st_size <= 0:
            return False
        with open(p, "rb") as fh:
            sample = fh.read(65536)
        return bool(sample.decode("utf-8", errors="replace").strip())
    except OSError:
        return False


def is_transcript_complete(
    transcript_path: str | Path | None,
    *,
    workflow_script_path: str | Path | None = None,
    job_dir: Path | None = None,
    state_db_path: Path | None = None,
    recording_id: str = "",
) -> bool:
    """校验转录稿正文完整可用，且不存在含未完成批次或失败状态的 V2 工作流清单。"""
    tr_str = str(transcript_path or "").strip()
    if not _file_nonempty(tr_str):
        return False
    try:
        tr_resolved = Path(tr_str).expanduser().resolve()
    except OSError:
        return False

    cand_dirs: list[Path] = []
    wf_str = str(workflow_script_path or "").strip()
    if wf_str:
        try:
            cand_dirs.append(Path(wf_str).expanduser().parent)
        except OSError:
            pass
    if job_dir is not None:
        cand_dirs.append(Path(job_dir))
    if state_db_path is not None and recording_id:
        try:
            cand_dirs.append(Path(state_db_path).expanduser().parent.parent / "work" / "v2_jobs" / recording_id)
        except OSError:
            pass

    seen: set[str] = set()
    for d in cand_dirs:
        key = str(d)
        if key in seen:
            continue
        seen.add(key)
        try:
            if not d.is_dir():
                continue
        except OSError:
            continue
        res_p = d / "v2_result.json"
        if res_p.is_file():
            try:
                meta = json.loads(res_p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return False
            if not isinstance(meta, dict):
                return False
            if meta.get("ok") is not True:
                return False
            failed = meta.get("failed_batches")
            if not isinstance(failed, list) or len(failed) > 0:
                return False
            turns = meta.get("turns")
            if not isinstance(turns, int) or isinstance(turns, bool) or turns <= 0:
                return False
            meta_tr = str(meta.get("transcript_path") or "").strip()
            if meta_tr:
                try:
                    if Path(meta_tr).expanduser().resolve() != tr_resolved:
                        return False
                except OSError:
                    return False
        elif (d / "manifest_v2.json").is_file() and wf_str:
            # 存在 V2 切片清单且仍挂着工作流引用但尚未生成 v2_result.json 时，拒绝将半截文件误判为完整转录稿
            return False
    return True


class StateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._init_db()
        try:
            if self.db_path.is_file():
                os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=8.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=8.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS recordings (
                    recording_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    title TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_date TEXT NOT NULL,
                    duration_sec REAL NOT NULL,
                    status TEXT NOT NULL,
                    transcript_path TEXT DEFAULT '',
                    analysis_path TEXT DEFAULT '',
                    workflow_script_path TEXT DEFAULT '',
                    last_error TEXT DEFAULT '',
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(recordings)").fetchall()}
            for col_name, col_def in _EXTRA_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE recordings ADD COLUMN {col_name} {col_def}")

    @staticmethod
    def _row_to_state(row: sqlite3.Row) -> RecordingState:
        keys = set(row.keys())
        return RecordingState(
            recording_id=str(row["recording_id"]),
            filename=str(row["filename"]),
            title=str(row["title"]),
            recorded_at=str(row["recorded_at"]),
            recorded_date=str(row["recorded_date"]),
            duration_sec=float(row["duration_sec"] or 0.0),
            status=str(row["status"]),
            transcript_path=str(row["transcript_path"] or ""),
            analysis_path=str(row["analysis_path"] or ""),
            workflow_script_path=str(row["workflow_script_path"] or ""),
            last_error=str(row["last_error"] or ""),
            source_kind=str(row["source_kind"] or "voice_memos") if "source_kind" in keys else "voice_memos",
            audio_path=str(row["audio_path"] or "") if "audio_path" in keys else "",
            template_id=str(row["template_id"] or "") if "template_id" in keys else "",
            speakers_summary=str(row["speakers_summary"] or "") if "speakers_summary" in keys else "",
            retry_count=int(row["retry_count"] or 0) if "retry_count" in keys else 0,
            next_retry_at=float(row["next_retry_at"] or 0.0) if "next_retry_at" in keys else 0.0,
            progress_done=int(row["progress_done"] or 0) if "progress_done" in keys else 0,
            progress_total=int(row["progress_total"] or 0) if "progress_total" in keys else 0,
            batch_count=int(row["batch_count"] or 0) if "batch_count" in keys else 0,
            segment_count=int(row["segment_count"] or 0) if "segment_count" in keys else 0,
            auto_analyze=bool(row["auto_analyze"]) if ("auto_analyze" in keys and row["auto_analyze"] is not None) else True,
            chat_url=str(row["chat_url"] or "") if "chat_url" in keys else "",
        )

    def get(self, recording_id: str) -> RecordingState | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone()
        return self._row_to_state(row) if row else None

    def count_active(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM recordings WHERE status IN ('preparing', 'transcribing', 'analyzing')"
            ).fetchone()
        return int(row["cnt"] or 0) if row else 0

    def upsert_discovered(
        self,
        *,
        recording_id: str,
        filename: str,
        title: str,
        recorded_at: str,
        recorded_date: str,
        duration_sec: float,
        source_kind: str = "voice_memos",
        audio_path: str = "",
        template_id: str = "",
        auto_analyze: bool = True,
    ) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO recordings
                (recording_id, filename, title, recorded_at, recorded_date, duration_sec, status,
                 source_kind, audio_path, template_id, auto_analyze, retry_count, next_retry_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'discovered', ?, ?, ?, ?, 0, 0, ?)
                """,
                (
                    recording_id,
                    filename,
                    title,
                    recorded_at,
                    recorded_date,
                    duration_sec,
                    source_kind,
                    audio_path,
                    template_id,
                    1 if auto_analyze else 0,
                    time.time(),
                ),
            )
            return cur.rowcount > 0

    def update(
        self,
        recording_id: str,
        *,
        status: str,
        transcript_path: str | None = None,
        analysis_path: str | None = None,
        workflow_script_path: str | None = None,
        last_error: str | None = None,
        speakers_summary: str | None = None,
        template_id: str | None = None,
        batch_count: int | None = None,
        segment_count: int | None = None,
        chat_url: str | None = None,
        next_retry_at: float | None = None,
        auto_analyze: bool | None = None,
        reset_retry: bool = False,
        expected_statuses: tuple[str, ...] | None = None,
    ) -> bool:
        fields = ["status = ?", "updated_at = ?"]
        vals: list = [status, time.time()]
        optional = {
            "transcript_path": transcript_path,
            "analysis_path": analysis_path,
            "workflow_script_path": workflow_script_path,
            "last_error": last_error,
            "speakers_summary": speakers_summary,
            "template_id": template_id,
            "batch_count": batch_count,
            "segment_count": segment_count,
            "chat_url": chat_url,
            "next_retry_at": next_retry_at,
        }
        for col, val in optional.items():
            if val is not None:
                fields.append(f"{col} = ?")
                vals.append(val)
        if auto_analyze is not None:
            fields.append("auto_analyze = ?")
            vals.append(1 if auto_analyze else 0)
        if status in ACTIVE_IN_FLIGHT_STATUSES:
            fields.extend(["worker_pid = ?", "heartbeat_at = ?"])
            vals.extend([os.getpid(), time.time()])
        else:
            fields.extend(["worker_pid = 0", "heartbeat_at = 0"])
        if reset_retry:
            fields.extend(["retry_count = 0", "next_retry_at = 0"])
        where_sql = "recording_id = ?"
        vals.append(recording_id)
        if expected_statuses:
            placeholders = ", ".join("?" for _ in expected_statuses)
            where_sql += f" AND status IN ({placeholders})"
            vals.extend(expected_statuses)
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE recordings SET {', '.join(fields)} WHERE {where_sql}", vals)
            return cur.rowcount > 0

    def update_progress(self, recording_id: str, done: int, total: int) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                "UPDATE recordings SET progress_done = ?, progress_total = ?, heartbeat_at = ?, updated_at = ? WHERE recording_id = ?",
                (max(0, int(done)), max(0, int(total)), now, now, recording_id),
            )

    def record_failure(
        self,
        recording_id: str,
        error: str,
        *,
        max_retries: int = 3,
        retry_stage: str = "discovered",
        now_ts: float | None = None,
    ) -> str:
        ts = time.time() if now_ts is None else float(now_ts)
        rec = self.get(recording_id)
        next_count = (rec.retry_count if rec else 0) + 1
        if next_count < max_retries:
            backoff = _RETRY_BACKOFFS[min(next_count - 1, len(_RETRY_BACKOFFS) - 1)]
            new_status = retry_stage
            next_retry_at = ts + backoff
        else:
            new_status = "failed"
            next_retry_at = 0.0
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE recordings
                SET status = ?, last_error = ?, retry_count = ?, next_retry_at = ?, worker_pid = 0, heartbeat_at = 0, updated_at = ?
                WHERE recording_id = ?
                """,
                (new_status, (error or "")[:800], next_count, next_retry_at, ts, recording_id),
            )
        return new_status

    def reset_in_flight(self, *, caller_pid: int | None = None) -> int:
        """按磁盘真实产物恢复已中断任务；若其他存活进程（CLI/MCP）仍持有有效心跳租约则严格保留不抢占。"""
        now = time.time()
        eff_caller = os.getpid() if caller_pid is None else int(caller_pid)
        changed = 0
        with self._immediate_tx() as conn:
            rows = conn.execute(
                "SELECT recording_id, status, transcript_path, workflow_script_path, auto_analyze, worker_pid, heartbeat_at FROM recordings WHERE status IN ('preparing', 'transcribing', 'analyzing')"
            ).fetchall()
            for r in rows:
                w_pid = int(r["worker_pid"] or 0) if "worker_pid" in r.keys() else 0
                hb_at = float(r["heartbeat_at"] or 0.0) if "heartbeat_at" in r.keys() else 0.0
                if (
                    w_pid > 0
                    and w_pid != eff_caller
                    and _pid_alive(w_pid)
                    and (now - hb_at) <= 3600.0
                ):
                    continue
                st = str(r["status"])
                t_ok = is_transcript_complete(
                    str(r["transcript_path"] or ""),
                    workflow_script_path=str(r["workflow_script_path"] or ""),
                    state_db_path=self.db_path,
                    recording_id=str(r["recording_id"]),
                )
                wf_ok = _file_nonempty(str(r["workflow_script_path"] or ""))
                auto_flag = bool(r["auto_analyze"]) if r["auto_analyze"] is not None else True
                clear_wf = False
                if t_ok:
                    # 无论中断于 analyzing 还是 transcribing 末尾，只要完整转录稿已落盘且无未完成批次，直接进入待分析态，避免重复计费转写
                    target_st = "transcribed" if auto_flag else "awaiting_analysis"
                    clear_wf = True
                elif st in ("analyzing", "transcribing") and wf_ok:
                    target_st = "prepared" if auto_flag else "awaiting_workflow"
                else:
                    target_st = "discovered"
                    if not wf_ok or st == "analyzing":
                        clear_wf = True
                if clear_wf:
                    conn.execute(
                        "UPDATE recordings SET status = ?, workflow_script_path = '', worker_pid = 0, heartbeat_at = 0, updated_at = ? WHERE recording_id = ?",
                        (target_st, now, r["recording_id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE recordings SET status = ?, worker_pid = 0, heartbeat_at = 0, updated_at = ? WHERE recording_id = ?",
                        (target_st, now, r["recording_id"]),
                    )
                changed += 1
        return changed

    _PENDING_WHERE_SQL = """
        (
            status = 'discovered'
            OR (status IN ('prepared', 'transcribed', 'sent') AND COALESCE(auto_analyze, 1) = 1)
        )
        AND (next_retry_at IS NULL OR next_retry_at <= ?)
    """

    def next_pending(self, *, now_ts: float | None = None) -> RecordingState | None:
        """只读查询最早一条满足自动执行条件且退避已到期的待办记录（排除等待宿主接手的 awaiting_workflow/awaiting_analysis 与 auto_analyze=0 的暂停任务）。"""
        ts = time.time() if now_ts is None else float(now_ts)
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM recordings
                WHERE {self._PENDING_WHERE_SQL}
                ORDER BY recorded_at ASC, recording_id ASC
                LIMIT 1
                """,
                (ts,),
            ).fetchone()
        return self._row_to_state(row) if row else None

    def claim_next_pending(self, *, now_ts: float | None = None) -> tuple[RecordingState, str] | None:
        """在 IMMEDIATE 事务中原子领取下一条可执行任务并写入运行态，彻底消除守护/CLI/MCP 并发重复执行。"""
        ts = time.time() if now_ts is None else float(now_ts)
        with self._immediate_tx() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM recordings
                WHERE {self._PENDING_WHERE_SQL}
                ORDER BY recorded_at ASC, recording_id ASC
                LIMIT 1
                """,
                (ts,),
            ).fetchone()
            if row is None:
                return None
            prior_status = str(row["status"])
            claim_status = "preparing" if prior_status == "discovered" else "analyzing"
            cur = conn.execute(
                "UPDATE recordings SET status = ?, last_error = '', worker_pid = ?, heartbeat_at = ?, updated_at = ? WHERE recording_id = ? AND status = ?",
                (claim_status, os.getpid(), ts, ts, row["recording_id"], prior_status),
            )
            if cur.rowcount == 0:
                return None
            updated = conn.execute("SELECT * FROM recordings WHERE recording_id = ?", (row["recording_id"],)).fetchone()
            assert updated is not None
            return self._row_to_state(updated), prior_status

    def try_claim_job(
        self,
        recording_id: str,
        *,
        target_status: str,
        allowed_from: tuple[str, ...] | None = None,
        respect_backoff: bool = True,
        now_ts: float | None = None,
    ) -> tuple[RecordingState | None, str]:
        """按 recording_id 条件原子占坑：拒绝运行中任务、退避未到期任务及不在 allowed_from 内的终态回退。"""
        ts = time.time() if now_ts is None else float(now_ts)
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone()
            if row is None:
                return None, "not_found"
            prior_status = str(row["status"])
            if prior_status in ACTIVE_IN_FLIGHT_STATUSES:
                return None, prior_status
            if allowed_from is not None and prior_status not in allowed_from:
                return None, prior_status
            if respect_backoff:
                retry_at = float(row["next_retry_at"] or 0.0) if "next_retry_at" in row.keys() else 0.0
                if retry_at > ts:
                    return None, "retry_backoff"
            cur = conn.execute(
                "UPDATE recordings SET status = ?, last_error = '', worker_pid = ?, heartbeat_at = ?, updated_at = ? WHERE recording_id = ? AND status = ?",
                (target_status, os.getpid(), ts, ts, recording_id, prior_status),
            )
            if cur.rowcount == 0:
                return None, prior_status
            updated = conn.execute("SELECT * FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone()
            assert updated is not None
            return self._row_to_state(updated), prior_status

    def try_reset_for_retry(self, recording_id: str) -> tuple[bool, str]:
        """在原子 IMMEDIATE 事务中将非运行态任务重置回 discovered，杜绝与并发领取产生竞态覆盖。"""
        now = time.time()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT status FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone()
            if row is None:
                return False, "not_found"
            st = str(row["status"])
            if st in ACTIVE_IN_FLIGHT_STATUSES:
                return False, st
            cur = conn.execute(
                "UPDATE recordings SET status = 'discovered', last_error = '', retry_count = 0, next_retry_at = 0, worker_pid = 0, heartbeat_at = 0, updated_at = ? WHERE recording_id = ? AND status = ?",
                (now, recording_id, st),
            )
            if cur.rowcount == 0:
                latest = conn.execute("SELECT status FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone()
                return False, str(latest["status"]) if latest else "not_found"
            return True, "discovered"

    def list_recent(self, *, limit: int = 50, status: str | None = None) -> list[RecordingState]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM recordings WHERE status = ? ORDER BY recorded_at DESC LIMIT ?",
                    (status, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM recordings ORDER BY recorded_at DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
        return [self._row_to_state(r) for r in rows]

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def list_meta_by_prefix(self, prefix: str) -> list[tuple[str, str]]:
        """全表查询指定前缀的 meta 记录（关联 recordings 按录制时间倒序，无条数截断窗口）。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.key AS m_key, m.value AS m_val
                FROM meta m
                LEFT JOIN recordings r ON m.key = (? || r.recording_id)
                WHERE m.key LIKE ?
                ORDER BY COALESCE(r.recorded_at, '') DESC, m.key DESC
                """,
                (prefix, f"{prefix}%"),
            ).fetchall()
        return [(str(r["m_key"]), str(r["m_val"])) for r in rows]

    def has_path_conflict(self, recording_id: str, transcript_path: str, analysis_path: str) -> bool:
        """检查是否有其他 recording_id 已占用相同转录稿或分析稿路径，防止极端哈希碰撞互相覆盖。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM recordings
                WHERE recording_id != ?
                  AND ((transcript_path != '' AND transcript_path = ?) OR (analysis_path != '' AND analysis_path = ?))
                LIMIT 1
                """,
                (recording_id, transcript_path, analysis_path),
            ).fetchone()
        return row is not None
