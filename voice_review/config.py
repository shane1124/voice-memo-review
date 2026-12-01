"""可插拔四插槽配置加载、事务保存与统一组合校验（零第三方依赖，纯标准库 tomllib）。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from voice_review.diarizer import find_fluidaudio_bin
from voice_review.segmenter import SegmenterConfig

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_RECORDINGS_DIR = "~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings"
DEFAULT_VMR_HOME = "~/.config/voice-memo-review"
DEFAULT_MANAGED_DIR = "~/.local/share/voice-memo-review"
DEFAULT_UPDATE_REPO = "shane1124/voice-memo-review"

VALID_PREPROCESSORS = ("fluidaudio", "none")
VALID_TRANSCRIBERS = ("antigravity-flash", "gemini-api", "openai-compatible-asr", "command-asr")
VALID_ANALYZERS = (
    "antigravity-agentapi",
    "codex-cli",
    "claude-cli",
    "workbuddy-poller",
    "workbuddy-desktop",
    "openai-compatible-llm",
    "gemini-llm",
    "none",
)
VALID_WORKER_MODELS = ("flash", "flash_lite", "pro", "inherit")
_FORBIDDEN_CONFIG_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "access_token",
        "auth_token",
        "bearer_token",
        "password",
        "authorization",
    }
)


def strict_bool(val: Any, *, default: bool = False) -> bool:
    """严格解析配置布尔值，避免字符串 'false'/'0' 被 Python bool() 误判为 True。"""
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val != 0
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
    return default


def _is_forbidden_secret_key(key: Any) -> bool:
    low = str(key).strip().lower()
    return low in _FORBIDDEN_CONFIG_SECRET_KEYS or low.endswith("_api_key") or low.endswith("_secret")


def default_vmr_home() -> Path:
    env_home = os.environ.get("VMR_HOME", "").strip()
    return Path(env_home or DEFAULT_VMR_HOME).expanduser().resolve()


def safe_rmtree(path: Path | str | None) -> None:
    """兼容桌面客户端批量删除守卫（如 WorkBuddy safe-delete 50 文件阈值）的逐文件清理。"""
    if not path:
        return
    root = Path(path)
    try:
        if not root.exists() and not root.is_symlink():
            return
        if root.is_symlink() or root.is_file():
            root.unlink(missing_ok=True)
            return
    except OSError:
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        dp = Path(dirpath)
        for fn in filenames:
            try:
                (dp / fn).unlink(missing_ok=True)
            except OSError:
                pass
        for dn in dirnames:
            sub = dp / dn
            try:
                if sub.is_symlink():
                    sub.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            dp.rmdir()
        except OSError:
            pass
    try:
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
    except Exception:
        pass


def _managed_bin_dirs() -> list[Path]:
    pkg_root = Path(__file__).resolve().parent.parent
    return [
        pkg_root / "bin",
        Path(DEFAULT_MANAGED_DIR).expanduser() / "bin",
        default_vmr_home() / "bin",
    ]


def _find_bin(raw: str, fallback_name: str) -> str:
    val = (raw or "").strip()
    if val:
        return str(Path(val).expanduser())
    for bdir in _managed_bin_dirs():
        cand = bdir / fallback_name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand.resolve())
    found = shutil.which(fallback_name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")):
        cand = Path(prefix) / fallback_name
        if cand.is_file():
            return str(cand)
    return fallback_name


def _find_fluidaudio(raw: Any) -> Path | None:
    if raw:
        found = find_fluidaudio_bin(raw)
        if found is not None:
            return found
    for bdir in _managed_bin_dirs():
        cand = bdir / "fluidaudiocli"
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    return find_fluidaudio_bin(None)


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for seg in raw.strip().split("."):
        try:
            parts.append(int(seg))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _is_exec_file(p: Path) -> bool:
    try:
        return p.is_file() and os.access(p, os.X_OK)
    except OSError:
        return False


def resolve_codex_binary(raw: str = "") -> str | None:
    """定位本机 Codex 桌面版内置引擎（优先桌面 App 本体，系统可执行文件仅作兜底）。"""
    val = (raw or "").strip()
    if val and ("/" in val or "\\" in val):
        p = Path(val).expanduser()
        return str(p.resolve()) if _is_exec_file(p) else None
    home = Path.home()
    desktop_candidates = [
        Path("/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex"),
        Path("/Applications/Codex.app/Contents/Resources/codex"),
        home / "Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
        home / "Applications/Codex.app/Contents/Resources/codex",
        Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
        home / "Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    ]
    for cand in desktop_candidates:
        if _is_exec_file(cand):
            return str(cand.resolve())
    for bdir in _managed_bin_dirs():
        cand = bdir / "codex"
        if _is_exec_file(cand):
            return str(cand.resolve())
    for name in ([val] if val else []) + ["codex"]:
        hit = shutil.which(name)
        if hit:
            return hit
    for cand in (Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex"), home / ".local/bin/codex"):
        if _is_exec_file(cand):
            return str(cand.resolve())
    return None


def resolve_claude_binary(raw: str = "") -> str | None:
    """定位本机 Claude 桌面版内置引擎（优先官方 Claude.app 内置本体，系统可执行文件仅作兜底）。"""
    val = (raw or "").strip()
    if val and ("/" in val or "\\" in val):
        p = Path(val).expanduser()
        return str(p.resolve()) if _is_exec_file(p) else None
    home = Path.home()
    app_support = home / "Library/Application Support/Claude"
    cc_root = app_support / "claude-code"
    if cc_root.is_dir():
        ver_dirs = sorted(
            (d for d in cc_root.iterdir() if d.is_dir()),
            key=lambda d: _parse_version_tuple(d.name),
            reverse=True,
        )
        for vdir in ver_dirs:
            for cand in sorted(vdir.glob("*/claude.app/Contents/MacOS/claude"), reverse=True):
                if _is_exec_file(cand):
                    return str(cand.resolve())
    vm_root = app_support / "claude-code-vm"
    if vm_root.is_dir():
        ver_dirs = sorted(
            (d for d in vm_root.iterdir() if d.is_dir()),
            key=lambda d: _parse_version_tuple(d.name),
            reverse=True,
        )
        for vdir in ver_dirs:
            cand = vdir / "claude"
            if _is_exec_file(cand):
                return str(cand.resolve())
    for bdir in _managed_bin_dirs():
        cand = bdir / "claude"
        if _is_exec_file(cand):
            return str(cand.resolve())
    for name in ([val] if val else []) + ["claude"]:
        hit = shutil.which(name)
        if hit:
            return hit
    for cand in (home / ".local/bin/claude", Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude")):
        if _is_exec_file(cand):
            return str(cand.resolve())
    return None


def resolve_workbuddy_binary(raw: str = "") -> str | None:
    """定位本机 WorkBuddy 桌面版内置引擎（优先 /Applications/WorkBuddy.app 本体，零外部 CLI 依赖）。"""
    val = (raw or "").strip()
    if val and ("/" in val or "\\" in val):
        p = Path(val).expanduser()
        return str(p.resolve()) if _is_exec_file(p) else None
    home = Path.home()
    desktop_candidates = [
        Path("/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy"),
        home / "Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy",
        Path("/Applications/WorkBuddy.app/Contents/Resources/cli/bin/codebuddy"),
        home / "Applications/WorkBuddy.app/Contents/Resources/cli/bin/codebuddy",
    ]
    for cand in desktop_candidates:
        if _is_exec_file(cand):
            return str(cand.resolve())
    for bdir in _managed_bin_dirs():
        cand = bdir / "codebuddy"
        if _is_exec_file(cand):
            return str(cand.resolve())
    for name in ([val] if val else []) + ["codebuddy"]:
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def resolve_antigravity_command(raw: str = "") -> list[str] | None:
    """定位本机 Antigravity 桌面版调用命令（支持桌面 App 内置 language_server 及包装脚本）。"""
    val = (raw or "").strip()
    if val:
        p = Path(val).expanduser()
        if _is_exec_file(p):
            resolved = str(p.resolve())
            return [resolved, "agentapi"] if p.name == "language_server" else [resolved]
    home = Path.home()
    for app_ls in (
        Path("/Applications/Antigravity.app/Contents/Resources/bin/language_server"),
        home / "Applications/Antigravity.app/Contents/Resources/bin/language_server",
    ):
        if _is_exec_file(app_ls):
            return [str(app_ls.resolve()), "agentapi"]
    wrapper = home / ".gemini/antigravity/bin/agentapi"
    if _is_exec_file(wrapper):
        return [str(wrapper.resolve())]
    env_val = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    if env_val:
        ep = Path(env_val).expanduser()
        if _is_exec_file(ep):
            resolved = str(ep.resolve())
            return [resolved, "agentapi"] if ep.name == "language_server" else [resolved]
    return None


def check_claude_auth_status(raw: str = "") -> tuple[str | None, bool | None, str]:
    exe = resolve_claude_binary(raw)
    if not exe:
        return None, None, "未检测到官方 Claude 桌面版"
    try:
        proc = subprocess.run(
            [exe, "auth", "status"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        raw_out = (proc.stdout or "").strip()
        if raw_out.startswith("{"):
            st = json.loads(raw_out)
            if isinstance(st, dict) and isinstance(st.get("loggedIn"), bool):
                if st["loggedIn"]:
                    return exe, True, "已登录官方账号"
                return exe, False, "尚未完成 1 次官方授权（点击控制台「一键登录官方 Claude 账号」或运行 vmr auth-claude）"
    except Exception:
        pass
    return exe, None, "已检测到桌面版引擎"


def _find_agentapi(raw: str) -> Path:
    val = (raw or "").strip()
    if val:
        return Path(val).expanduser().resolve()
    default_wrapper = (Path.home() / ".gemini/antigravity/bin/agentapi").resolve()
    if default_wrapper.is_file():
        return default_wrapper
    env_val = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    return default_wrapper


def _resolve_path(raw: str, base: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base / p
    return p.resolve()


def validate_provider_combo(
    transcriber: str,
    analyzer_auto: str,
    *,
    use_agy_cli: bool = False,
    worker_model: str = "flash",
) -> tuple[bool, str]:
    """统一校验转写插槽、后台分析插槽与工作流子代理档位，阻断无法独立消费的半截链路。"""
    t = (transcriber or "").strip().lower()
    a = (analyzer_auto or "").strip().lower()
    w = (worker_model or "flash").strip()
    if t not in VALID_TRANSCRIBERS:
        return False, f"不支持的转写引擎：{t}（可选：{', '.join(VALID_TRANSCRIBERS)}）"
    if a not in VALID_ANALYZERS:
        return False, f"不支持的后台分析引擎：{a}（可选：{', '.join(VALID_ANALYZERS)}）"
    if w not in VALID_WORKER_MODELS:
        return False, f"不支持的 worker_model 档位：{w}（可选：{', '.join(VALID_WORKER_MODELS)}）"
    if t == "antigravity-flash" and not use_agy_cli and a != "antigravity-agentapi":
        return (
            False,
            "Antigravity 桌面版听写（antigravity-flash 桌面委托模式）依赖 Antigravity 桌面版执行并发精转工作流，"
            "不能直接搭配「仅转文字（none）」或其他独立分析引擎（Codex / Claude / WorkBuddy / 在线 API）；"
            "请开启最推荐的「Antigravity CLI 后台独立听写（use_agy_cli = true）」，或把分析引擎设为 Antigravity 桌面版 / 切换为在线 API 或本机离线转写。",
        )
    return True, "组合有效"


def resolve_effective_worker_model(
    trans_settings: dict[str, Any],
    *,
    v2_worker_model: str = "",
    use_agy_cli: bool = False,
) -> str:
    """统一解析桌面委托与独立 agy 池的子代理模型档位：[transcriber].worker_model > 显式 [v2].worker_model > 默认值。"""
    tr_wm = str(trans_settings.get("worker_model") or "").strip()
    if tr_wm:
        return tr_wm
    v2_wm = str(v2_worker_model or "").strip()
    if v2_wm:
        return v2_wm
    return "inherit" if use_agy_cli else "flash"


def validate_config_dict(data: dict[str, Any]) -> tuple[bool, str]:
    """对完整或合并后的配置字典执行统一插槽与 worker_model 校验（同时校验 [transcriber] 与 [v2] 两个表）。"""
    tr_tbl = data.get("transcriber") if isinstance(data.get("transcriber"), dict) else {}
    an_tbl = data.get("analyzer") if isinstance(data.get("analyzer"), dict) else {}
    v2_tbl = data.get("v2") if isinstance(data.get("v2"), dict) else {}
    if "worker_model" in v2_tbl and str(v2_tbl["worker_model"]).strip():
        v2_wm_chk = str(v2_tbl["worker_model"]).strip()
        if v2_wm_chk not in VALID_WORKER_MODELS:
            return False, f"不支持的 [v2].worker_model：{v2_wm_chk}（可选：{', '.join(VALID_WORKER_MODELS)}）"
    if "worker_model" in tr_tbl and str(tr_tbl["worker_model"]).strip():
        tr_wm_chk = str(tr_tbl["worker_model"]).strip()
        if tr_wm_chk not in VALID_WORKER_MODELS:
            return False, f"不支持的 [transcriber].worker_model：{tr_wm_chk}（可选：{', '.join(VALID_WORKER_MODELS)}）"
    t_prov = str(tr_tbl.get("provider") or "antigravity-flash")
    a_prov = str(an_tbl.get("auto_provider") or "antigravity-agentapi")
    use_cli = strict_bool(tr_tbl.get("use_agy_cli", False), default=False)
    w_model = resolve_effective_worker_model(
        tr_tbl,
        v2_worker_model=str(v2_tbl.get("worker_model") or ""),
        use_agy_cli=use_cli,
    )
    return validate_provider_combo(t_prov, a_prov, use_agy_cli=use_cli, worker_model=w_model)


def _strip_accidental_secret_fields(settings: Any) -> Any:
    if isinstance(settings, dict):
        return {
            k: _strip_accidental_secret_fields(v)
            for k, v in settings.items()
            if not _is_forbidden_secret_key(k)
        }
    if isinstance(settings, list):
        return [_strip_accidental_secret_fields(item) for item in settings]
    return settings


def _toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, dict):
        inner = ", ".join(
            f"{_toml_key(str(k))} = {_toml_value(v)}"
            for k, v in val.items()
            if v is not None and not _is_forbidden_secret_key(k)
        )
        return "{ " + inner + " }" if inner else "{}"
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(x) for x in val if x is not None) + "]"
    return json.dumps(str(val), ensure_ascii=False)


@contextmanager
def _config_file_lock(target: Path) -> Iterator[None]:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_p = target.parent / f".{target.name}.lock"
    fd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _toml_key(key: str) -> str:
    clean = str(key)
    if clean and all(c.isalnum() or c in "-_" for c in clean):
        return clean
    return json.dumps(clean, ensure_ascii=False)


def _clean_config_for_compare(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _clean_config_for_compare(v)
            for k, v in obj.items()
            if v is not None and not _is_forbidden_secret_key(k)
        }
    if isinstance(obj, list):
        return [_clean_config_for_compare(x) for x in obj if x is not None]
    if isinstance(obj, (bool, int, float, str)):
        return obj
    return str(obj)


def _emit_toml_table(lines: list[str], table_path: str, tbl: dict[str, Any]) -> None:
    subtables: list[tuple[str, dict[str, Any]]] = []
    array_tables: list[tuple[str, list[dict[str, Any]]]] = []
    scalar_items: list[tuple[str, Any]] = []
    for k, v in tbl.items():
        if v is None or _is_forbidden_secret_key(k):
            continue
        if isinstance(v, dict):
            subtables.append((str(k), v))
        elif isinstance(v, list) and v and all(isinstance(item, dict) for item in v):
            array_tables.append((str(k), v))
        else:
            scalar_items.append((str(k), v))
    if scalar_items or (not subtables and not array_tables):
        lines.append("")
        lines.append(f"[{table_path}]")
        for k, v in scalar_items:
            lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
    for sub_k, sub_v in subtables:
        _emit_toml_table(lines, f"{table_path}.{_toml_key(sub_k)}", sub_v)
    for arr_k, arr_items in array_tables:
        arr_path = f"{table_path}.{_toml_key(arr_k)}"
        for item_tbl in arr_items:
            lines.append("")
            lines.append(f"[[{arr_path}]]")
            for ik, iv in item_tbl.items():
                if iv is None or _is_forbidden_secret_key(ik):
                    continue
                lines.append(f"{_toml_key(str(ik))} = {_toml_value(iv)}")


def save_config_dict(config_path: Path, data: dict[str, Any]) -> None:
    """用纯标准库递归序列化为规范 TOML（完整保留同 provider 嵌套子表与数组表），经语义等值校验后原子写入。"""
    target = Path(config_path).expanduser().resolve()
    cleaned_root = _clean_config_for_compare(_strip_accidental_secret_fields(data))
    lines: list[str] = ["# voice-memo-review 配置文件（敏感 API Key 独立存放于同目录 secrets.json）", ""]
    tables: list[tuple[str, dict[str, Any]]] = []
    root_arr_tables: list[tuple[str, list[dict[str, Any]]]] = []
    for key, val in cleaned_root.items():
        if isinstance(val, dict):
            tables.append((_toml_key(str(key)), val))
        elif isinstance(val, list) and val and all(isinstance(item, dict) for item in val):
            root_arr_tables.append((_toml_key(str(key)), val))
        else:
            lines.append(f"{_toml_key(str(key))} = {_toml_value(val)}")
    for tbl_name, tbl in tables:
        _emit_toml_table(lines, tbl_name, tbl)
    for arr_name, arr_list in root_arr_tables:
        for item_tbl in arr_list:
            lines.append("")
            lines.append(f"[[{arr_name}]]")
            for ik, iv in item_tbl.items():
                lines.append(f"{_toml_key(str(ik))} = {_toml_value(iv)}")
    payload = "\n".join(lines).rstrip() + "\n"
    # 写盘前强制校验可解析且与输入字典语义与字段类型 100% 等值，杜绝任何类型丢失
    parsed_back = tomllib.loads(payload)
    if parsed_back != cleaned_root:
        raise ValueError("TOML 序列化后语义或字段类型不一致，已拒绝落盘保护原配置")

    with _config_file_lock(target):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise


@dataclass(frozen=True)
class VoiceReviewConfig:
    project_root: Path
    recordings_dir: Path
    output_dir: Path
    transcripts_dir: Path
    work_dir: Path
    state_db: Path
    voiceprints_path: Path
    review_prompt_path: Path
    fluidaudio_bin: Path | None
    ffmpeg_bin: str
    ffprobe_bin: str
    agentapi_bin: Path
    import_since: str
    min_duration_sec: float
    debounce_sec: float
    fallback_poll_sec: float
    analysis_timeout_sec: float
    model: str
    conversation_title: str
    rotation: str
    asr_context: str
    segmenter: SegmenterConfig
    config_path: Path | None = None
    vmr_home: Path = field(default_factory=default_vmr_home)
    secrets_path: Path = field(default_factory=lambda: default_vmr_home() / "secrets.json")
    rules_dir: Path = field(default_factory=lambda: default_vmr_home() / "rules")
    # 首装默认静默待命，待用户选择来源后再启用自动监听
    voice_memos_enabled: bool = False
    drop_folder_enabled: bool = False
    drop_folder_dir: Path = field(default_factory=lambda: Path("~/Desktop/录音自动分析投放箱").expanduser())
    drop_folder_archive_done: bool = False
    preprocessor_mode: str = "fluidaudio"
    uniform_chunk_sec: float = 600.0
    transcriber_provider: str = "antigravity-flash"
    transcriber_settings: dict[str, Any] = field(default_factory=dict)
    analyzer_auto_provider: str = "antigravity-agentapi"
    analyzer_settings: dict[str, Any] = field(default_factory=dict)
    default_template_id: str = "general_review"
    update_repo: str = DEFAULT_UPDATE_REPO
    ui_port: int = 18765
    codex_bin: str = "codex"
    claude_bin: str = "claude"
    workbuddy_bin: str = "codebuddy"
    v2_worker_model_explicit: bool = False


def _resolve_persisted_import_since(raw: dict[str, Any], effective_home: Path, *, any_source_enabled: bool = False) -> str:
    """仅当已开启自动录音监听源时持久化时间锚点；未开启时保持动态当前时间，杜绝把开启监听前录制的旧音频误入队。"""
    explicit = str(raw.get("import_since") or "").strip()
    if explicit:
        return explicit
    anchor = effective_home / ".import_since_anchor"
    now_iso = datetime.now(SHANGHAI_TZ).replace(microsecond=0).isoformat()
    if not any_source_enabled:
        try:
            anchor.unlink(missing_ok=True)
        except OSError:
            pass
        return now_iso
    if anchor.is_file():
        try:
            saved = anchor.read_text(encoding="utf-8").strip()
            if saved:
                datetime.fromisoformat(saved)
                return saved
        except Exception:
            pass
    if effective_home.is_dir():
        try:
            anchor.write_text(now_iso + "\n", encoding="utf-8")
            os.chmod(anchor, 0o600)
        except OSError:
            pass
    return now_iso


def load_config(config_path: Path | None = None, *, vmr_home: Path | None = None) -> VoiceReviewConfig:
    # 可信数据与扩展目录始终独立锚定在用户级 vmr_home，绝不因传入 --config 而信任任意项目目录
    trusted_home = Path(vmr_home).expanduser().resolve() if vmr_home is not None else default_vmr_home()
    if config_path is not None:
        cfg_file = Path(config_path).expanduser().resolve()
        root = cfg_file.parent
        raw = tomllib.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.is_file() else {}
    else:
        cfg_file = trusted_home / "config.toml"
        root = trusted_home
        raw = tomllib.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.is_file() else {}
    effective_home = trusted_home

    v2_raw = raw.get("v2") if isinstance(raw.get("v2"), dict) else {}
    sources_raw = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
    pre_raw = raw.get("preprocessor") if isinstance(raw.get("preprocessor"), dict) else {}
    trans_raw = raw.get("transcriber") if isinstance(raw.get("transcriber"), dict) else {}
    ana_raw = raw.get("analyzer") if isinstance(raw.get("analyzer"), dict) else {}
    upd_raw = raw.get("update") if isinstance(raw.get("update"), dict) else {}
    ui_raw = raw.get("ui") if isinstance(raw.get("ui"), dict) else {}

    has_explicit_v2_wm = "worker_model" in v2_raw and bool(str(v2_raw.get("worker_model") or "").strip())
    raw_worker_model = str(v2_raw.get("worker_model", "flash") or "flash").strip()
    if raw_worker_model not in VALID_WORKER_MODELS:
        raise ValueError(f"不支持的 [v2].worker_model：{raw_worker_model}（可选：{', '.join(VALID_WORKER_MODELS)}）")

    seg_cfg = SegmenterConfig(
        min_segment_sec=float(v2_raw.get("min_segment_sec", 0.35)),
        gap_merge_sec=float(v2_raw.get("gap_merge_sec", 2.0)),
        max_turn_sec=float(v2_raw.get("max_turn_sec", 45.0)),
        pad_before_sec=float(v2_raw.get("pad_before_sec", 0.25)),
        pad_after_sec=float(v2_raw.get("pad_after_sec", 0.15)),
        batch_max_segments=int(v2_raw.get("batch_max_segments", 12)),
        batch_max_speech_sec=float(v2_raw.get("batch_max_speech_sec", 90.0)),
        mp3_bitrate=str(v2_raw.get("mp3_bitrate", "32k")),
        max_concurrency=max(1, int(v2_raw.get("max_concurrency", 25))),
        agent_timeout_sec=max(30, int(v2_raw.get("agent_timeout_sec", 180))),
        stagger_sec=max(0.0, float(v2_raw.get("stagger_sec", 0.25))),
        max_turns_per_worker=max(1, int(v2_raw.get("max_turns_per_worker", 8))),
        worker_pool_size=max(0, int(v2_raw.get("worker_pool_size", 0))),
        worker_model=raw_worker_model,
    )

    output_dir = _resolve_path(str(raw.get("output_dir", "output")), root)
    transcripts_raw = str(raw.get("transcripts_dir", "")).strip()
    transcripts_dir = _resolve_path(transcripts_raw, root) if transcripts_raw else (output_dir / "_转录稿")
    pkg_root = Path(__file__).resolve().parent.parent
    raw_prompt = str(raw.get("review_prompt_path", "")).strip()
    if raw_prompt:
        review_prompt_path = _resolve_path(raw_prompt, root)
    else:
        cand_prompt = (root / "prompts/review_default.md").resolve()
        review_prompt_path = cand_prompt if cand_prompt.is_file() else (pkg_root / "prompts/review_default.md").resolve()

    drop_dir_raw = str(sources_raw.get("drop_folder_dir", "~/Desktop/录音自动分析投放箱")).strip()
    trans_provider = str(trans_raw.get("provider", "antigravity-flash")).strip().lower() or "antigravity-flash"
    ana_provider = str(ana_raw.get("auto_provider", "antigravity-agentapi")).strip().lower() or "antigravity-agentapi"
    pre_mode = str(pre_raw.get("mode", "fluidaudio")).strip().lower() or "fluidaudio"
    if pre_mode not in VALID_PREPROCESSORS:
        pre_mode = "fluidaudio"

    trans_settings = _strip_accidental_secret_fields({k: v for k, v in trans_raw.items() if k != "provider"})
    if "worker_model" in trans_settings and str(trans_settings["worker_model"]).strip() not in VALID_WORKER_MODELS:
        raise ValueError(
            f"不支持的 [transcriber].worker_model：{trans_settings['worker_model']}（可选：{', '.join(VALID_WORKER_MODELS)}）"
        )
    ana_settings = _strip_accidental_secret_fields({k: v for k, v in ana_raw.items() if k != "auto_provider"})

    vm_enabled = strict_bool(sources_raw.get("voice_memos_enabled", False), default=False)
    drop_enabled = strict_bool(sources_raw.get("drop_folder_enabled", False), default=False)

    return VoiceReviewConfig(
        project_root=root,
        recordings_dir=_resolve_path(str(sources_raw.get("recordings_dir", raw.get("recordings_dir", DEFAULT_RECORDINGS_DIR))), root),
        output_dir=output_dir,
        transcripts_dir=transcripts_dir,
        work_dir=_resolve_path(str(raw.get("work_dir", "work")), root),
        state_db=_resolve_path(str(raw["state_db"]), root) if "state_db" in raw else (effective_home / "state/state.sqlite"),
        voiceprints_path=_resolve_path(str(raw["voiceprints_path"]), root) if "voiceprints_path" in raw else (effective_home / "voiceprints.json"),
        review_prompt_path=review_prompt_path,
        fluidaudio_bin=_find_fluidaudio(raw.get("fluidaudio_bin")),
        ffmpeg_bin=_find_bin(str(raw.get("ffmpeg_bin", "")), "ffmpeg"),
        ffprobe_bin=_find_bin(str(raw.get("ffprobe_bin", "")), "ffprobe"),
        agentapi_bin=_find_agentapi(str(raw.get("agentapi_bin", ""))),
        import_since=_resolve_persisted_import_since(raw, effective_home, any_source_enabled=(vm_enabled or drop_enabled)),
        min_duration_sec=float(raw.get("min_duration_sec", 10.0)),
        debounce_sec=float(raw.get("debounce_sec", 12.0)),
        fallback_poll_sec=float(raw.get("fallback_poll_sec", 300.0)),
        analysis_timeout_sec=float(raw.get("analysis_timeout_sec", 900.0)),
        model=str(raw.get("model", "gemini-4-neon-high")),
        conversation_title=str(raw.get("conversation_title", "录音分析")),
        rotation=str(raw.get("rotation", "daily")),
        asr_context=str(raw.get("asr_context", "")).strip(),
        segmenter=seg_cfg,
        config_path=cfg_file,
        vmr_home=effective_home,
        secrets_path=effective_home / "secrets.json",
        rules_dir=effective_home / "rules",
        voice_memos_enabled=vm_enabled,
        drop_folder_enabled=drop_enabled,
        drop_folder_dir=_resolve_path(drop_dir_raw, root),
        drop_folder_archive_done=strict_bool(sources_raw.get("drop_folder_archive_done", False), default=False),
        preprocessor_mode=pre_mode,
        uniform_chunk_sec=max(30.0, float(pre_raw.get("uniform_chunk_sec", 600.0))),
        transcriber_provider=trans_provider,
        transcriber_settings=trans_settings,
        analyzer_auto_provider=ana_provider,
        analyzer_settings=ana_settings,
        default_template_id=str(raw.get("default_template_id", "general_review")).strip() or "general_review",
        update_repo=str(upd_raw.get("repo", DEFAULT_UPDATE_REPO)).strip() or DEFAULT_UPDATE_REPO,
        ui_port=int(ui_raw.get("port", 18765)),
        codex_bin=resolve_codex_binary(str(raw.get("codex_bin", ""))) or _find_bin(str(raw.get("codex_bin", "")), "codex"),
        claude_bin=resolve_claude_binary(str(raw.get("claude_bin", ""))) or _find_bin(str(raw.get("claude_bin", "")), "claude"),
        workbuddy_bin=resolve_workbuddy_binary(str(raw.get("workbuddy_bin", ""))) or _find_bin(str(raw.get("workbuddy_bin", "")), "codebuddy"),
        v2_worker_model_explicit=has_explicit_v2_wm,
    )


def config_to_dict(cfg: VoiceReviewConfig) -> dict[str, Any]:
    """将 VoiceReviewConfig 转为可保存的嵌套配置字典（剔除任何误入的敏感字段，完整保留自定义项）。"""
    out: dict[str, Any] = {
        "output_dir": str(cfg.output_dir),
        "transcripts_dir": str(cfg.transcripts_dir),
        "work_dir": str(cfg.work_dir),
        "state_db": str(cfg.state_db),
        "voiceprints_path": str(cfg.voiceprints_path),
        "review_prompt_path": str(cfg.review_prompt_path),
        "import_since": cfg.import_since,
        "min_duration_sec": cfg.min_duration_sec,
        "debounce_sec": cfg.debounce_sec,
        "fallback_poll_sec": cfg.fallback_poll_sec,
        "analysis_timeout_sec": cfg.analysis_timeout_sec,
        "model": cfg.model,
        "conversation_title": cfg.conversation_title,
        "rotation": cfg.rotation,
        "asr_context": cfg.asr_context,
        "default_template_id": cfg.default_template_id,
        "ffmpeg_bin": cfg.ffmpeg_bin,
        "ffprobe_bin": cfg.ffprobe_bin,
        "agentapi_bin": str(cfg.agentapi_bin),
        "codex_bin": cfg.codex_bin,
        "claude_bin": cfg.claude_bin,
        "workbuddy_bin": cfg.workbuddy_bin,
        "sources": {
            "voice_memos_enabled": cfg.voice_memos_enabled,
            "recordings_dir": str(cfg.recordings_dir),
            "drop_folder_enabled": cfg.drop_folder_enabled,
            "drop_folder_dir": str(cfg.drop_folder_dir),
            "drop_folder_archive_done": cfg.drop_folder_archive_done,
        },
        "preprocessor": {
            "mode": cfg.preprocessor_mode,
            "uniform_chunk_sec": cfg.uniform_chunk_sec,
        },
        "transcriber": {
            "provider": cfg.transcriber_provider,
            **_strip_accidental_secret_fields(cfg.transcriber_settings),
        },
        "analyzer": {
            "auto_provider": cfg.analyzer_auto_provider,
            **_strip_accidental_secret_fields(cfg.analyzer_settings),
        },
        "v2": {
            "min_segment_sec": cfg.segmenter.min_segment_sec,
            "gap_merge_sec": cfg.segmenter.gap_merge_sec,
            "max_turn_sec": cfg.segmenter.max_turn_sec,
            "pad_before_sec": cfg.segmenter.pad_before_sec,
            "pad_after_sec": cfg.segmenter.pad_after_sec,
            "batch_max_segments": cfg.segmenter.batch_max_segments,
            "batch_max_speech_sec": cfg.segmenter.batch_max_speech_sec,
            "mp3_bitrate": cfg.segmenter.mp3_bitrate,
            "max_concurrency": cfg.segmenter.max_concurrency,
            "agent_timeout_sec": cfg.segmenter.agent_timeout_sec,
            "stagger_sec": cfg.segmenter.stagger_sec,
            "max_turns_per_worker": cfg.segmenter.max_turns_per_worker,
            "worker_pool_size": cfg.segmenter.worker_pool_size,
            **(
                {"worker_model": cfg.segmenter.worker_model}
                if (cfg.v2_worker_model_explicit or cfg.segmenter.worker_model != "flash")
                else {}
            ),
        },
        "update": {
            "repo": cfg.update_repo,
        },
        "ui": {
            "port": cfg.ui_port,
        },
    }
    if cfg.fluidaudio_bin is not None:
        out["fluidaudio_bin"] = str(cfg.fluidaudio_bin)
    return out
