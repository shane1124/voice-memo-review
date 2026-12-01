"""声纹分离与本地声纹库管理（FluidAudio Core ML + 纯标准库余弦相似度）。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any, Iterator


DEFAULT_MATCH_THRESHOLD = 0.80
DEFAULT_MATCH_MARGIN = 0.15
DEFAULT_HIGH_SCORE_THRESHOLD = 0.84
DEFAULT_HIGH_SCORE_MARGIN = 0.08
DEFAULT_SPLIT_CANDIDATE_THRESHOLD = 0.78
DEFAULT_HINT_THRESHOLD = 0.62
FLUIDAUDIO_MODELS_DIR = Path("~/Library/Application Support/FluidAudio/Models/speaker-diarization")


class NoSpeechDetectedError(RuntimeError):
    """录音中未检测到有效人声（纯静音/环境底噪），供状态机优雅跳过而不按异常重试。"""


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """纯 Python 标准库计算两个向量的余弦相似度，无需安装 numpy。"""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = math.fsum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(math.fsum(a * a for a in vec_a))
    norm_b = math.sqrt(math.fsum(b * b for b in vec_b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def find_fluidaudio_bin(configured: Path | str | None = None) -> Path | None:
    """按优先级探测本机 fluidaudiocli 可执行文件路径。"""
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(str(configured)).expanduser())
    env_val = os.environ.get("FLUIDAUDIO_BIN", "").strip()
    if env_val:
        candidates.append(Path(env_val).expanduser())
    which_val = shutil.which("fluidaudiocli")
    if which_val:
        candidates.append(Path(which_val))
    for extra in (
        Path("/opt/homebrew/bin/fluidaudiocli"),
        Path("/usr/local/bin/fluidaudiocli"),
        Path.home() / ".local/bin/fluidaudiocli",
    ):
        candidates.append(extra)

    for path in candidates:
        try:
            if path.is_file() and os.access(path, os.X_OK):
                return path.resolve()
        except OSError:
            continue
    return None


@dataclass(frozen=True)
class SpeakerProfile:
    sid: str
    raw_id: str
    label: str
    confirmed: bool
    top1_name: str
    top1_score: float
    top2_name: str
    top2_score: float
    talk_sec: float


@dataclass(frozen=True)
class DiarizationResult:
    raw_segments: list[tuple[float, float, str]]  # (start_sec, end_sec, SPEAKER_XX)
    speakers: dict[str, SpeakerProfile]
    raw_embeddings: dict[str, list[float]]  # sid -> embedding vector
    diarization_json: Path | None = None

    def summary_text(self) -> str:
        lines: list[str] = []
        for sid in sorted(self.speakers):
            sp = self.speakers[sid]
            mins = sp.talk_sec / 60.0
            if sp.confirmed:
                lines.append(f"- {sid} -> 已确认真名：{sp.label}（相似度 {sp.top1_score:.2f}，约 {mins:.1f} 分钟）")
            elif sp.top1_score >= DEFAULT_HINT_THRESHOLD and sp.top1_name:
                lines.append(
                    f"- {sid} -> 未达自动阈值（最像 {sp.top1_name} {sp.top1_score:.2f}，次像 {sp.top2_name} {sp.top2_score:.2f}，约 {mins:.1f} 分钟）"
                )
            else:
                lines.append(f"- {sid} -> 未知/外部说话人（约 {mins:.1f} 分钟）")
        return "\n".join(lines) if lines else "未识别到有效说话人"


class VoiceprintStore:
    """本机声纹库（JSON 格式，兼容多种常见 embedding 结构，强制 0600 权限与文件锁）。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_p = self.path.parent / f".{self.path.name}.lock"
        fd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_raw_dict(self, *, strict_on_corrupt: bool = False, tighten_permissions: bool = True) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        if tighten_permissions:
            try:
                st = self.path.stat()
                if (st.st_mode & 0o077) != 0:
                    os.chmod(self.path, 0o600)
            except OSError:
                pass
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if strict_on_corrupt:
                bak = self.path.with_name(f"{self.path.name}.corrupt.{int(time.time())}.bak")
                backed_up = False
                try:
                    shutil.copy2(self.path, bak)
                    os.chmod(bak, 0o600)
                    backed_up = True
                except OSError:
                    pass
                note = f"已备份原件至 {bak.name}" if backed_up else "已保留原件"
                raise ValueError(f"声纹库 {self.path.name} 格式损坏，{note}并拒绝覆盖：{exc}") from exc
            return {}
        if not isinstance(raw, dict):
            if strict_on_corrupt:
                raise ValueError(f"声纹库 {self.path.name} 顶层不是 JSON 对象，拒绝覆盖")
            return {}
        return raw

    def _atomic_save(self, payload_obj: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(payload_obj, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".vp-", suffix=".tmp", dir=str(self.path.parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def load(self, *, tighten_permissions: bool = True) -> dict[str, list[list[float]]]:
        raw = self._read_raw_dict(strict_on_corrupt=False, tighten_permissions=tighten_permissions)
        normalized: dict[str, list[list[float]]] = {}
        for name, val in raw.items():
            vecs = self._extract_vectors(val)
            if vecs:
                normalized[str(name)] = vecs
        return normalized

    @staticmethod
    def _extract_vectors(val: Any) -> list[list[float]]:
        if isinstance(val, dict):
            for key in ("embeddings", "vectors", "samples"):
                if isinstance(val.get(key), list):
                    return VoiceprintStore._extract_vectors(val[key])
            if isinstance(val.get("embedding"), list):
                return VoiceprintStore._extract_vectors(val["embedding"])
            # 兼容 {录音标签: [256维向量], ...} 可追溯字典格式
            out: list[list[float]] = []
            for sub in val.values():
                if isinstance(sub, list) and sub and isinstance(sub[0], (int, float)):
                    out.append([float(x) for x in sub])
            return out
        if isinstance(val, list) and val:
            if isinstance(val[0], (int, float)):
                return [[float(x) for x in val]]
            if isinstance(val[0], list):
                out = []
                for item in val:
                    if isinstance(item, list) and item and isinstance(item[0], (int, float)):
                        out.append([float(x) for x in item])
                return out
        return []

    def add_embedding(
        self,
        name: str,
        vector: list[float],
        *,
        max_samples: int = 12,
        sample_key: str | None = None,
    ) -> int:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("说话人名称不能为空")
        if not vector:
            raise ValueError("声纹向量为空")

        rounded = [round(float(x), 6) for x in vector]
        with self._file_lock():
            existing_raw = self._read_raw_dict(strict_on_corrupt=True)
            cur_entry = existing_raw.get(clean_name)
            if sample_key and (cur_entry is None or isinstance(cur_entry, dict)):
                # 保留 {录音标签: [256维向量]} 可追溯字典结构，支持按录音与说话人幂等登记
                labeled: dict[str, list[float]] = {}
                if isinstance(cur_entry, dict):
                    for k, v in cur_entry.items():
                        if isinstance(v, list) and v and isinstance(v[0], (int, float)):
                            labeled[str(k)] = [round(float(x), 6) for x in v]
                labeled[str(sample_key).strip()] = rounded
                while len(labeled) > max_samples:
                    oldest_key = next(iter(labeled))
                    del labeled[oldest_key]
                existing_raw[clean_name] = labeled
                total_count = len(labeled)
            else:
                vecs = self._extract_vectors(cur_entry)
                vecs.append(rounded)
                if len(vecs) > max_samples:
                    vecs = vecs[-max_samples:]
                existing_raw[clean_name] = vecs
                total_count = len(vecs)
            self._atomic_save(existing_raw)
        return total_count

    def delete(self, name: str) -> bool:
        with self._file_lock():
            raw = self._read_raw_dict(strict_on_corrupt=True)
            if name not in raw:
                return False
            del raw[name]
            self._atomic_save(raw)
            return True

    def list_summary(self, *, tighten_permissions: bool = True) -> list[tuple[str, int]]:
        data = self.load(tighten_permissions=tighten_permissions)
        return sorted(((k, len(v)) for k, v in data.items()), key=lambda x: x[0])


def extract_unmatched_speakers(
    diar_res: DiarizationResult,
    *,
    min_talk_sec: float = 8.0,
    max_count: int = 8,
) -> list[dict[str, Any]]:
    """提取尚未匹配到本机声纹库、且有效发言达到阈值的主要说话人（含 256 维向量供后续零样音建档）。"""
    items: list[dict[str, Any]] = []
    for sid, sp in diar_res.speakers.items():
        if sp.confirmed:
            continue
        if sp.talk_sec < min_talk_sec:
            continue
        vec = diar_res.raw_embeddings.get(sid)
        if not vec:
            continue
        items.append(
            {
                "sid": sid,
                "talk_sec": round(float(sp.talk_sec), 1),
                "top1_name": sp.top1_name if sp.top1_score >= DEFAULT_SPLIT_CANDIDATE_THRESHOLD else "",
                "top1_score": round(float(sp.top1_score), 2) if sp.top1_score >= DEFAULT_SPLIT_CANDIDATE_THRESHOLD else 0.0,
                "sample_quote": "",
                "embedding": [round(float(x), 6) for x in vec],
            }
        )
    items.sort(key=lambda x: float(x["talk_sec"]), reverse=True)
    return items[:max_count]


def enrich_unmatched_with_quotes(
    candidates: list[dict[str, Any]],
    transcript_text: str,
) -> list[dict[str, Any]]:
    """从落盘转录稿中为每位未登记说话人摘取 1 句代表性原话，方便用户一眼辨认是谁。"""
    if not candidates or not transcript_text:
        return candidates
    want = {str(c.get("sid") or "") for c in candidates if c.get("sid")}
    quotes: dict[str, str] = {}
    blocks = re.split(r"(?m)^##\s+", transcript_text)
    for blk in blocks[1:]:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        head = lines[0]
        matched_sid = ""
        for sid in want:
            if f"**{sid}**" in head or re.search(rf"(?<![A-Za-z0-9_]){re.escape(sid)}(?![A-Za-z0-9_])", head):
                matched_sid = sid
                break
        if not matched_sid:
            continue
        body_lines = [ln for ln in lines[1:] if not ln.startswith(">")]
        if not body_lines:
            continue
        sent = re.sub(r"\s+", " ", " ".join(body_lines)).strip()
        if not sent:
            continue
        prev = quotes.get(matched_sid, "")
        # 优先挑长度在 12~48 字之间的清晰完整原话，避免单字“嗯/对”
        if not prev or (len(prev) < 12 and len(sent) > len(prev)):
            quotes[matched_sid] = sent[:46] + ("…" if len(sent) > 46 else "")
    enriched: list[dict[str, Any]] = []
    for c in candidates:
        item = dict(c)
        sid = str(item.get("sid") or "")
        if sid in quotes:
            item["sample_quote"] = quotes[sid]
        enriched.append(item)
    return enriched


def build_voiceprint_enroll_prompt(
    candidates: list[dict[str, Any]],
    *,
    recording_id: str = "",
) -> str:
    """拼装文末声纹建档轻提问指引：让 AI 在分析末尾顺嘴询问用户是否记录未登记说话人备注。"""
    if not candidates:
        return ""
    rows: list[str] = []
    for c in candidates:
        sid = str(c.get("sid") or "")
        sec = float(c.get("talk_sec") or 0.0)
        dur = f"{sec / 60.0:.1f} 分钟" if sec >= 60 else f"{int(round(sec))} 秒"
        quote = str(c.get("sample_quote") or "").strip()
        hint = f"（近似已有声纹：{c['top1_name']} {float(c['top1_score']):.2f}）" if c.get("top1_name") else ""
        quote_txt = f"，原话示例：「{quote}」" if quote else ""
        rows.append(f"- `{sid}`（发言约 {dur}{hint}{quote_txt}）")
    rec_note = f"（当前录音 ID：`{recording_id}`）" if recording_id else ""
    cli_flag = f" --recording-id {shlex.quote(recording_id)}" if recording_id else ""
    return (
        "## 文末附带：说话人声纹建档提问（请务必保留在分析正文最末尾）\n"
        f"本次录音检测到 **{len(candidates)} 位**尚未登记到本机声纹库的主要说话人{rec_note}：\n"
        + "\n".join(rows)
        + "\n\n"
        "请在完成上面的正式分析后，在回复最末尾用简短友好的中文附一段 **「🎙️ 是否记录说话人声纹？」** 提问：\n"
        f"1. 告诉用户本次识别到 **{len(candidates)} 位主要说话人** 尚未备注，列出上面每位代号、大致发言时长与原话示例；\n"
        "2. 明确说明：**记录备注后，声音特征会直接保存在本机声纹库，下一次再录到他们时系统就会自动认出并标出姓名**（不需要记录直接忽略即可）；\n"
        "3. 告诉用户只需直接回复备注即可（例如：「`SPEAKER_00` 是我，`SPEAKER_01` 是王总」）。\n"
        f"   - *（给 AI 的执行方式：收到用户备注后，若当前会话已加载 MCP 工具请调 `vmr_manage_voiceprints(action=\"confirm_from_recording\", ...)`；若在定时任务或未加载 MCP 的会话中，直接运行单行命令即可秒存声纹并回填真名：`~/.local/bin/vmr voiceprint confirm{cli_flag} SPEAKER_00=\"姓名\"`）*\n"
    )


def replace_speaker_labels_in_markdown(path: Path, mappings: dict[str, str]) -> bool:
    """将落盘转录稿/分析稿中的 SPEAKER_XX 代号按字面量安全替换为确认后的备注真名（免疫反斜杠转义异常）。"""
    if not path or not path.is_file() or not mappings:
        return False
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return False
    updated = raw
    for sid, name in mappings.items():
        clean_sid = str(sid or "").strip()
        clean_name = str(name or "").strip()
        if not clean_sid or not clean_name:
            continue
        updated = re.sub(
            rf"(?<![A-Za-z0-9_]){re.escape(clean_sid)}(?![A-Za-z0-9_])",
            lambda _m, rep=clean_name: rep,
            updated,
        )
        updated = updated.replace(f"{clean_name}，身份待确认", clean_name)
        updated = updated.replace(f"{clean_name}（身份待确认）", clean_name)
        updated = updated.replace(f"{clean_name} -> 未知/外部说话人", clean_name)
    if not re.search(r"\bSPEAKER_\d+\b", updated):
        updated = updated.replace("（身份均未登记）", "")
        updated = updated.replace("(身份均未登记)", "")
    if updated == raw:
        return False
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_p = Path(tmp_name)
    try:
        mode = os.stat(path).st_mode & 0o777
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(updated)
        os.chmod(tmp_p, mode)
        os.replace(tmp_p, path)
    except Exception:
        tmp_p.unlink(missing_ok=True)
        raise
    return True


def _mean_normalize(vectors: list[list[float]]) -> list[float]:
    """对同一个人多条样本向量求均值并执行 L2 归一化。"""
    if not vectors:
        return []
    dim = len(vectors[0])
    valid = [v for v in vectors if len(v) == dim]
    if not valid:
        return []
    acc = [math.fsum(v[i] for v in valid) / len(valid) for i in range(dim)]
    norm = math.sqrt(math.fsum(x * x for x in acc))
    return [x / norm for x in acc] if norm > 0.0 else acc


def _compute_segment_centroids(
    segs: list[dict[str, Any]],
    order: dict[str, str],
) -> dict[str, list[float]]:
    """从 FluidAudio 每段自带的 embedding 按时长加权平均并 L2 归一化，求每个 SPEAKER_XX 的质心向量。"""
    sums: dict[str, list[float]] = {}
    for item in segs:
        emb = item.get("embedding")
        if not (isinstance(emb, list) and emb and isinstance(emb[0], (int, float))):
            continue
        raw_id = str(item.get("speakerId", "0"))
        sid = order.get(raw_id)
        if not sid:
            continue
        start = float(item.get("startTimeSeconds", 0.0))
        end = float(item.get("endTimeSeconds", start))
        weight = max(0.01, end - start)
        if sid not in sums:
            sums[sid] = [float(x) * weight for x in emb]
        elif len(sums[sid]) == len(emb):
            acc = sums[sid]
            for idx, x in enumerate(emb):
                acc[idx] += float(x) * weight

    centroids: dict[str, list[float]] = {}
    for sid, vec in sums.items():
        norm = math.sqrt(math.fsum(x * x for x in vec))
        centroids[sid] = [x / norm for x in vec] if norm > 0.0 else vec
    return centroids


def match_speakers(
    raw_segments: list[tuple[float, float, str]],
    sid_to_raw: dict[str, str],
    raw_embeddings_map: dict[str, list[float]],
    voiceprints: dict[str, list[list[float]]],
    *,
    threshold: float = DEFAULT_MATCH_THRESHOLD,
    margin: float = DEFAULT_MATCH_MARGIN,
    split_threshold: float = DEFAULT_SPLIT_CANDIDATE_THRESHOLD,
) -> tuple[dict[str, SpeakerProfile], dict[str, list[float]]]:
    """将 FluidAudio 聚类结果与本地声纹库比对，输出标准化 SpeakerProfile。"""
    talk_time: dict[str, float] = {}
    for start, end, sid in raw_segments:
        talk_time[sid] = talk_time.get(sid, 0.0) + max(0.0, end - start)

    vp_centroids = {
        vp_name: _mean_normalize(vp_vecs)
        for vp_name, vp_vecs in voiceprints.items()
        if vp_vecs
    }

    profiles: dict[str, SpeakerProfile] = {}
    sid_embs: dict[str, list[float]] = {}

    for sid, raw_id in sorted(sid_to_raw.items()):
        vec = raw_embeddings_map.get(sid) or raw_embeddings_map.get(raw_id)
        if isinstance(vec, list) and vec and isinstance(vec[0], (int, float)):
            vec_f = [float(x) for x in vec]
            sid_embs[sid] = vec_f
        else:
            vec_f = None

        top1_name, top1_score = "", 0.0
        top2_name, top2_score = "", 0.0
        confirmed = False
        label = sid

        if vec_f is not None and vp_centroids:
            scored: list[tuple[float, str]] = []
            for vp_name, vp_vec in vp_centroids.items():
                if vp_vec:
                    scored.append((cosine_similarity(vec_f, vp_vec), vp_name))
            scored.sort(reverse=True)
            if scored:
                top1_score, top1_name = scored[0]
            if len(scored) >= 2:
                top2_score, top2_name = scored[1]
            if (
                (top1_score >= threshold and (top1_score - top2_score) >= margin)
                or (
                    top1_score >= max(threshold, DEFAULT_HIGH_SCORE_THRESHOLD)
                    and (top1_score - top2_score) >= min(margin, DEFAULT_HIGH_SCORE_MARGIN)
                )
            ):
                confirmed = True
                label = top1_name
            elif top1_score >= split_threshold and top1_name:
                label = f"{sid}(疑:{top1_name})"

        profiles[sid] = SpeakerProfile(
            sid=sid,
            raw_id=raw_id,
            label=label,
            confirmed=confirmed,
            top1_name=top1_name,
            top1_score=round(top1_score, 4),
            top2_name=top2_name,
            top2_score=round(top2_score, 4),
            talk_sec=round(talk_time.get(sid, 0.0), 2),
        )

    return profiles, sid_embs


def parse_fluidaudio_json(
    diar_data: dict[str, Any],
    voiceprints: dict[str, list[list[float]]],
    *,
    threshold: float = DEFAULT_MATCH_THRESHOLD,
    margin: float = DEFAULT_MATCH_MARGIN,
    diarization_json: Path | None = None,
) -> DiarizationResult:
    """解析 FluidAudio 输出的 diarization.json（支持逐段 embedding 加权质心与顶层 speakerEmbeddings）并执行声纹库匹配。"""
    order: dict[str, str] = {}
    raw_segments: list[tuple[float, float, str]] = []
    segs = diar_data.get("segments") or []
    sorted_segs = sorted(segs, key=lambda s: float(s.get("startTimeSeconds", 0.0)))
    for item in sorted_segs:
        raw_id = str(item.get("speakerId", "0"))
        sid = order.setdefault(raw_id, f"SPEAKER_{len(order):02d}")
        start = float(item.get("startTimeSeconds", 0.0))
        end = float(item.get("endTimeSeconds", start))
        if end > start:
            raw_segments.append((start, end, sid))

    sid_to_raw = {sid: raw_id for raw_id, sid in order.items()}
    seg_centroids = _compute_segment_centroids(sorted_segs, order)
    raw_embs = dict(diar_data.get("speakerEmbeddings") or {})
    raw_embs.update(seg_centroids)
    profiles, sid_embs = match_speakers(
        raw_segments,
        sid_to_raw,
        raw_embs,
        voiceprints,
        threshold=threshold,
        margin=margin,
    )
    return DiarizationResult(
        raw_segments=raw_segments,
        speakers=profiles,
        raw_embeddings=sid_embs,
        diarization_json=diarization_json,
    )


REQUIRED_DIARIZATION_MODEL_SPECS: tuple[tuple[str, int, str], ...] = (
    ("Embedding.mlmodelc/analytics/coremldata.bin", 243, "8d6706436639b53830b4dbe8aaf9c9a843f7f582d63e16f3cb8bb7c6ccd58682"),
    ("Embedding.mlmodelc/coremldata.bin", 704, "4a705bac27d151d9642f37609296042a15602a42253039e0921dc9e75da7e004"),
    ("Embedding.mlmodelc/metadata.json", 2818, "1854371eb6b438fb8aeac96afb45c999af7902581c06afdfcd7ff3cb1ce66be5"),
    ("Embedding.mlmodelc/model.mil", 78432, "22fa958aef72a561c21f874a07cbdcd30fdf40ee961c0bc2fb67c119273b46d3"),
    ("Embedding.mlmodelc/weights/weight.bin", 13412288, "99356b2985b8d43880a657024d941d450b38820451ccff903f76ed4e52d1868b"),
    ("FBank.mlmodelc/analytics/coremldata.bin", 243, "0e8bd3a8b82ac123580989f490e4d9245127c535857630b543311268accc3f0a"),
    ("FBank.mlmodelc/coremldata.bin", 853, "57ac436bb0671cbb5527a339134d695f752eb77f7a18966b93c6835335595759"),
    ("FBank.mlmodelc/metadata.json", 3409, "2623785f5d186893b82d01e84aa33a7704ef763c3309e02055f22dc9d871ce9a"),
    ("FBank.mlmodelc/model.mil", 15667, "27aaeb21569e81bdbe2eef87789f50a37cfea800039bd134448a9417de2f30ed"),
    ("FBank.mlmodelc/weights/weight.bin", 1776896, "9e83fdd3ea78064b078069e4d9141603c61c47a27fd19e7e3142ff7476f8db36"),
    ("PldaRho.mlmodelc/analytics/coremldata.bin", 243, "8940ea6044dbcbefa22da8cc41e0b485e1fb5ed89aecaf37c6e0c483a97ddcd7"),
    ("PldaRho.mlmodelc/coremldata.bin", 763, "4d9741477f721c79b09fcdfe455110c4b7d4272e2de3496bf1729d966d3ee418"),
    ("PldaRho.mlmodelc/metadata.json", 2749, "b314cf25a93e46b4076883a6f5a2f8848b73c3851bd9d36074d067f35a1c7945"),
    ("PldaRho.mlmodelc/model.mil", 7613, "83aee2e5310d19b5f202aea97d07a0e12102556d1b32ef3ed08b36f7f9725041"),
    ("PldaRho.mlmodelc/weights/weight.bin", 200192, "80f7d229202636d372428c90596f11a91545f07da77259f07153aaf225914a36"),
    ("Segmentation.mlmodelc/analytics/coremldata.bin", 243, "64265f8e7ad41a5f68d630c15288c2499cca5892ad49e20096819cdeac004cdb"),
    ("Segmentation.mlmodelc/coremldata.bin", 812, "ea51481b8bd3e496ad3cf16f066ddaa37f20e8772eaac76b3393c28de20e06bc"),
    ("Segmentation.mlmodelc/metadata.json", 3410, "88dbf0b07208fe142e1729c2b4c974ad3599fcb2ae5d5f18fce782b225384124"),
    ("Segmentation.mlmodelc/model.mil", 43063, "d37e4ce30b406a6b34f765f769b9baed3178cc0c2b2e299c641daa43a052dd3f"),
    ("Segmentation.mlmodelc/weights/weight.bin", 5959360, "c3189a64946c75bc24fcb98afe89ad78c52bdbadfdf65e857fb1b81e2cc9fbb2"),
    ("plda-parameters.json", 89416, "38ee28d4269c076cef254ee760bbd811f0738a92e0f01f9699ad372828c5de8f"),
    ("xvector-transform.json", 177499, "f7cd5cc16e63e2d89db052a23018ecfc47a311998ed1e9e39838fbac65048688"),
)


def verify_fluidaudio_models(models_dir: Path | None = None) -> tuple[bool, str]:
    """逐项校验全部 22 个离线 Core ML 说话人分离模型组件与 PLDA 参数的字节大小及 SHA-256 完整性。"""
    import hashlib

    env_override = os.environ.get("VMR_FLUIDAUDIO_MODELS_DIR", "").strip()
    root = (
        Path(models_dir).expanduser()
        if models_dir is not None
        else (Path(env_override).expanduser() if env_override else FLUIDAUDIO_MODELS_DIR.expanduser())
    )
    if not root.is_dir():
        return False, f"离线模型目录不存在：{root}"
    bad: list[str] = []
    for rel, exp_size, exp_sha in REQUIRED_DIARIZATION_MODEL_SPECS:
        fp = root / rel
        try:
            if not fp.is_file() or fp.stat().st_size != exp_size:
                bad.append(rel)
                continue
            h = hashlib.sha256()
            with open(fp, "rb") as fh:
                while True:
                    chunk = fh.read(262144)
                    if not chunk:
                        break
                    h.update(chunk)
            if h.hexdigest() != exp_sha:
                bad.append(rel)
        except OSError:
            bad.append(rel)
    if bad:
        return False, f"离线声纹模型缓存缺失或哈希损坏（异常 {len(bad)} 项，如 {bad[0]}）：{root}"
    return True, str(root)


class FluidAudioDiarizer:
    """调用 macOS Core ML 引擎 fluidaudiocli 完成极速本地声纹分离与声纹注册。"""

    def __init__(
        self,
        *,
        fluidaudio_bin: Path | str | None = None,
        ffmpeg_bin: Path | str = "ffmpeg",
        voiceprints_path: Path | str | None = None,
        match_threshold: float = DEFAULT_MATCH_THRESHOLD,
        match_margin: float = DEFAULT_MATCH_MARGIN,
        offline_mode: bool = True,
        auto_download_if_missing: bool = True,
    ) -> None:
        self.fluidaudio_bin = find_fluidaudio_bin(fluidaudio_bin)
        self.ffmpeg_bin = str(ffmpeg_bin)
        self.voiceprint_store = VoiceprintStore(Path(voiceprints_path)) if voiceprints_path else None
        self.match_threshold = match_threshold
        self.match_margin = match_margin
        self.offline_mode = offline_mode
        self.auto_download_if_missing = auto_download_if_missing

    @staticmethod
    def _models_present() -> bool:
        ok, _ = verify_fluidaudio_models()
        return ok

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        path_parts = env.get("PATH", "").split(":") if env.get("PATH") else []
        for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
            if extra not in path_parts:
                path_parts.insert(0, extra)
        env["PATH"] = ":".join(path_parts)
        enforce_offline = self.offline_mode and (not self.auto_download_if_missing or self._models_present())
        if enforce_offline:
            env.pop("http_proxy", None)
            env.pop("https_proxy", None)
            env.pop("HTTP_PROXY", None)
            env.pop("HTTPS_PROXY", None)
            env["REGISTRY_URL"] = "http://127.0.0.1:9"
        return env

    def _convert_to_wav(self, audio_path: Path, wav_out: Path) -> None:
        try:
            res = subprocess.run(
                [
                    self.ffmpeg_bin,
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(audio_path),
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    str(wav_out),
                ],
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=600,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ffmpeg 转 16k WAV 超时（600s）：{audio_path}") from exc
        if res.returncode != 0 or not wav_out.is_file():
            detail = (res.stderr or res.stdout or "").strip()[-400:]
            raise RuntimeError(f"ffmpeg 转 16k WAV 失败：{detail}")

    def diarize(
        self,
        audio_path: Path,
        *,
        work_dir: Path,
        num_speakers: int | None = None,
        min_speakers: int = 1,
        max_speakers: int = 8,
        reuse_existing: bool = True,
    ) -> tuple[DiarizationResult, Path]:
        """对音频运行 FluidAudio 声纹分离，返回 (DiarizationResult, wav_path)。"""
        if self.fluidaudio_bin is None:
            raise FileNotFoundError(
                "未找到 fluidaudiocli 可执行文件；请安装 FluidAudio 或在 config.toml 中配置 fluidaudio_bin。"
            )
        src = Path(audio_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"音频文件不存在：{src}")

        work_dir = Path(work_dir).expanduser().resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        wav_path = work_dir / "audio_16k.wav"
        diar_json = work_dir / "diarization.json"
        diar_log = work_dir / "diarization.log"

        if not wav_path.is_file():
            self._convert_to_wav(src, wav_path)

        if not (reuse_existing and diar_json.is_file() and diar_json.stat().st_size > 10):
            cmd = [
                str(self.fluidaudio_bin),
                "process",
                str(wav_path),
                "--mode",
                "offline",
                "--output",
                str(diar_json),
            ]
            if num_speakers is not None and num_speakers > 0:
                cmd += ["--num-speakers", str(num_speakers)]
            else:
                cmd += ["--min-speakers", str(min_speakers), "--max-speakers", str(max_speakers)]

            try:
                with open(diar_log, "w", encoding="utf-8") as lf:
                    res = subprocess.run(
                        cmd,
                        stdout=lf,
                        stderr=subprocess.STDOUT,
                        env=self._build_env(),
                        timeout=900,
                        check=False,
                    )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"FluidAudio 声纹分离超时（900s）：{src}") from exc
            if res.returncode != 0 or not diar_json.is_file():
                tail = diar_log.read_text(encoding="utf-8", errors="ignore")[-600:] if diar_log.is_file() else ""
                if "nospeechdetected" in tail.lower() or "no speech detected" in tail.lower():
                    raise NoSpeechDetectedError("录音中未检测到有效人声（纯静音或环境底噪）")
                raise RuntimeError(f"FluidAudio 声纹分离失败（exit={res.returncode}）：{tail}")

        diar_data = json.loads(diar_json.read_text(encoding="utf-8"))
        voiceprints = self.voiceprint_store.load() if self.voiceprint_store else {}
        result = parse_fluidaudio_json(
            diar_data,
            voiceprints,
            threshold=self.match_threshold,
            margin=self.match_margin,
            diarization_json=diar_json,
        )
        if not result.raw_segments:
            raise NoSpeechDetectedError("声纹分离结果为空（未检测到有效人声段）")
        return result, wav_path

    def enroll_from_audio(self, name: str, audio_path: Path) -> tuple[int, float]:
        """从一段清晰单人样音（建议 10~30 秒）中提取主声纹并写入本地声纹库。"""
        if self.voiceprint_store is None:
            raise ValueError("未配置 voiceprints_path，无法注册声纹")
        with tempfile.TemporaryDirectory(prefix="vmr-enroll-") as tmp:
            result, _ = self.diarize(Path(audio_path), work_dir=Path(tmp), num_speakers=1, reuse_existing=False)
            if not result.speakers:
                raise RuntimeError("样音中未检测到清晰人声，请确保音频时长在 10~30 秒且环境安静。")
            # 取发言时长最长的主说话人向量
            main_sp = max(result.speakers.values(), key=lambda sp: sp.talk_sec)
            vec = result.raw_embeddings.get(main_sp.sid)
            if not vec:
                raise RuntimeError("FluidAudio 未输出声纹向量（speakerEmbeddings 为空）。")
            total_samples = self.voiceprint_store.add_embedding(name, vec)
            return total_samples, main_sp.talk_sec
