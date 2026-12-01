"""跨 AI 客户端一键安装与卸载器（Antigravity 插件目录 / Claude JSON / Codex TOML / WorkBuddy / Cursor）。"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import tomllib
from typing import Any, Iterator

from voice_review import __version__
from voice_review.config import safe_rmtree

PLUGIN_NAME = "voice-memo-review"
CODEX_BEGIN = "# >>> voice-memo-review managed >>>"
CODEX_END = "# <<< voice-memo-review managed <<<"

_SINGLE_TOML_HEADER_RE = re.compile(r"^\s*\[[^\[\]]+\]\s*(?:#.*)?$")
_ANY_TOML_HEADER_RE = re.compile(
    r"^\s*(?:\[\[[^\[\]]+\]\]|\[[^\[\]]+\])\s*(?:#.*)?$"
)


def _is_vmr_codex_header(line: str) -> bool:
    """使用标准库 tomllib 解析单层表头，精确识别含引号父表名或子表的 voice-memo-review 表头。"""
    if not _SINGLE_TOML_HEADER_RE.match(line):
        return False
    try:
        parsed = tomllib.loads(line + "\n")
    except tomllib.TOMLDecodeError:
        return False
    mcp_tbl = parsed.get("mcp_servers")
    return list(parsed.keys()) == ["mcp_servers"] and isinstance(mcp_tbl, dict) and list(mcp_tbl.keys()) == [PLUGIN_NAME]


def _is_mcp_servers_root_header(line: str) -> bool:
    if not _SINGLE_TOML_HEADER_RE.match(line):
        return False
    try:
        parsed = tomllib.loads(line + "\n")
    except tomllib.TOMLDecodeError:
        return False
    return parsed == {"mcp_servers": {}}


def _is_vmr_only_kv_line(line: str, *, in_mcp_servers_table: bool) -> bool:
    s = line.strip()
    if not s or s.startswith("#") or s.startswith("["):
        return False
    snippet = f"[mcp_servers]\n{line}\n" if in_mcp_servers_table else f"{line}\n"
    try:
        parsed = tomllib.loads(snippet)
    except tomllib.TOMLDecodeError:
        return False
    mcp_tbl = parsed.get("mcp_servers")
    return list(parsed.keys()) == ["mcp_servers"] and isinstance(mcp_tbl, dict) and list(mcp_tbl.keys()) == [PLUGIN_NAME]


@dataclass(frozen=True)
class ClientStatus:
    client: str
    display_name: str
    detected: bool
    installed: bool
    config_path: str

    def to_dict(self) -> dict:
        return {
            "client": self.client,
            "display_name": self.display_name,
            "detected": self.detected,
            "installed": self.installed,
            "config_path": self.config_path,
        }


@dataclass(frozen=True)
class InstallResult:
    client: str
    ok: bool
    message: str
    config_path: str

    def to_dict(self) -> dict:
        return {
            "client": self.client,
            "ok": self.ok,
            "message": self.message,
            "config_path": self.config_path,
        }


@contextmanager
def _config_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = path.parent / f".{path.name}.vmr.lock"
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _backup_if_exists(path: Path) -> None:
    """保留首次原始快照 .orig.bak 永不覆盖，同时刷新最近一次变更前备份 .bak。"""
    if not path.is_file():
        return
    orig_bak = path.with_name(path.name + ".orig.bak")
    if not orig_bak.exists():
        shutil.copy2(path, orig_bak)
    bak = path.with_name(path.name + ".bak")
    shutil.copy2(path, bak)


def _copy_skill(src_dir: Path, dst_dir: Path) -> None:
    if not src_dir.is_dir():
        return
    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    if dst_dir.exists():
        safe_rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)


def _advance_toml_multiline_state(line: str, state: str | None) -> str | None:
    """跟踪 TOML 三引号多行字符串状态（\"\"\" 或 '''），避免把多行字符串内的 [ 误判为表头。"""
    i = 0
    n = len(line)
    cur = state
    while i < n:
        if cur is not None:
            idx = line.find(cur, i)
            if idx == -1:
                return cur
            if cur == '"""' and idx > 0 and line[idx - 1] == "\\":
                i = idx + 1
                continue
            cur = None
            i = idx + 3
            continue
        ch = line[i]
        if ch == "#":
            break
        if line.startswith('"""', i):
            cur = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            cur = "'''"
            i += 3
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            end_q = line.find("'", i + 1)
            i = (end_q + 1) if end_q != -1 else n
            continue
        i += 1
    return cur


def _without_vmr_from_toml_dict(parsed: dict[str, Any]) -> dict[str, Any]:
    copied = deepcopy(parsed)
    mcp_tbl = copied.get("mcp_servers")
    if isinstance(mcp_tbl, dict):
        mcp_tbl.pop(PLUGIN_NAME, None)
        if not mcp_tbl:
            copied.pop("mcp_servers", None)
    return copied


def _strip_codex_section(text: str) -> str:
    """仅剥离顶层（非多行字符串内）明确归属 voice-memo-review 的受管块或表，完整保留 [[array_tables]]、行尾注释与多行字符串。"""
    if not text:
        return ""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    ml_state: str | None = None
    in_top_level = True
    in_mcp_root_table = False
    changed = False

    while i < len(lines):
        line = lines[i]
        # 仅在顶层（不在多行字符串字面量内部）识别 VMR 受管标记块
        if ml_state is None and line.strip() == CODEX_BEGIN:
            end_idx = -1
            inner_ml: str | None = None
            j = i + 1
            while j < len(lines):
                if inner_ml is None and lines[j].strip() == CODEX_END:
                    end_idx = j
                    break
                inner_ml = _advance_toml_multiline_state(lines[j], inner_ml)
                j += 1
            if end_idx != -1:
                changed = True
                i = end_idx + 1
                continue

        if ml_state is None and _is_vmr_codex_header(line):
            changed = True
            in_top_level = False
            in_mcp_root_table = False
            ml_state = _advance_toml_multiline_state(line, ml_state)
            i += 1
            pending_comments: list[str] = []
            while i < len(lines):
                cur_line = lines[i]
                if ml_state is None and _ANY_TOML_HEADER_RE.match(cur_line):
                    if _is_vmr_codex_header(cur_line):
                        pending_comments.clear()
                        ml_state = _advance_toml_multiline_state(cur_line, ml_state)
                        i += 1
                        continue
                    break
                if ml_state is None:
                    stripped = cur_line.strip()
                    if stripped == "" or stripped.startswith("#"):
                        pending_comments.append(cur_line)
                    else:
                        pending_comments.clear()
                else:
                    pending_comments.clear()
                ml_state = _advance_toml_multiline_state(cur_line, ml_state)
                i += 1
            if i < len(lines) and pending_comments:
                out.extend(pending_comments)
            continue

        if ml_state is None and _ANY_TOML_HEADER_RE.match(line):
            in_top_level = False
            in_mcp_root_table = _is_mcp_servers_root_header(line)
            out.append(line)
            ml_state = _advance_toml_multiline_state(line, ml_state)
            i += 1
            continue

        if ml_state is None and (in_top_level or in_mcp_root_table):
            next_ml = _advance_toml_multiline_state(line, ml_state)
            if next_ml is None and _is_vmr_only_kv_line(line, in_mcp_servers_table=in_mcp_root_table):
                changed = True
                i += 1
                continue

        out.append(line)
        ml_state = _advance_toml_multiline_state(line, ml_state)
        i += 1

    if not changed:
        return text
    # 若剥离后留下了完全空置的 [mcp_servers] 空表且原文件并无其他 mcp_servers 项，保持语义干净移除该空表头
    result_raw = "".join(out)
    try:
        before_parsed = tomllib.loads(text) if text.strip() else {}
        after_parsed = tomllib.loads(result_raw) if result_raw.strip() else {}
        if (
            after_parsed.get("mcp_servers") == {}
            and list((before_parsed.get("mcp_servers") or {}).keys()) == [PLUGIN_NAME]
        ):
            pruned_lines: list[str] = []
            ml2: str | None = None
            k = 0
            raw_lines = result_raw.splitlines(keepends=True)
            while k < len(raw_lines):
                ln = raw_lines[k]
                if ml2 is None and _is_mcp_servers_root_header(ln):
                    k += 1
                    while k < len(raw_lines):
                        if _ANY_TOML_HEADER_RE.match(raw_lines[k]):
                            break
                        if raw_lines[k].strip() and not raw_lines[k].strip().startswith("#"):
                            break
                        k += 1
                    continue
                pruned_lines.append(ln)
                ml2 = _advance_toml_multiline_state(ln, ml2)
                k += 1
            result_raw = "".join(pruned_lines)
    except tomllib.TOMLDecodeError:
        pass
    return (result_raw.rstrip() + "\n") if result_raw.strip() else ""


def _verify_codex_toml_semantics(before_text: str, after_text: str) -> tuple[bool, str]:
    """写盘前使用标准库 tomllib 严格验证除 mcp_servers.voice-memo-review 外的全部键值语义 100% 一致。"""
    try:
        before_obj = tomllib.loads(before_text) if before_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        return False, f"已有 Codex config.toml 存在语法错误，已拒绝修改以保护原文件：{exc}"
    try:
        after_obj = tomllib.loads(after_text) if after_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        return False, f"生成的 Codex config.toml 未通过语法校验，已中止写入：{exc}"
    if _without_vmr_from_toml_dict(before_obj) != _without_vmr_from_toml_dict(after_obj):
        return False, "安全校验拦截：检测到非 voice-memo-review 配置表发生意外变动，已中止写入以保护原配置"
    return True, ""


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o644
    if path.is_file():
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            mode = 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


class ClientInstaller:
    """无损、幂等管理主流 AI 客户端的 MCP 与 Skill 接入。"""

    def __init__(
        self,
        *,
        vmr_bin: Path,
        skill_source_dir: Path,
        home_dir: Path | None = None,
    ) -> None:
        self.vmr_bin = Path(vmr_bin).expanduser()
        self.skill_source_dir = Path(skill_source_dir).expanduser().resolve()
        self.home = Path(home_dir).expanduser().resolve() if home_dir else Path.home().resolve()

    @classmethod
    def default(cls) -> "ClientInstaller":
        pkg_root = Path(__file__).resolve().parent.parent
        local_bin = Path.home() / ".local" / "bin" / "vmr"
        vmr_bin = local_bin if local_bin.is_file() else (pkg_root / "vmr").resolve()
        return cls(vmr_bin=vmr_bin, skill_source_dir=pkg_root / "skills" / PLUGIN_NAME)

    def _paths(self) -> dict[str, dict[str, Path]]:
        return {
            "antigravity": {
                "root": self.home / ".gemini" / "config",
                "plugin_dir": self.home / ".gemini" / "config" / "plugins" / PLUGIN_NAME,
            },
            "claude": {
                "root": self.home / ".claude",
                "config": self.home / ".claude.json",
                "skill": self.home / ".claude" / "skills" / PLUGIN_NAME,
            },
            "claude_desktop": {
                "root": self.home / "Library" / "Application Support" / "Claude",
                "config": self.home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
            },
            "codex": {
                "root": self.home / ".codex",
                "config": self.home / ".codex" / "config.toml",
                "skill": self.home / ".codex" / "skills" / PLUGIN_NAME,
            },
            "workbuddy": {
                "root": self.home / ".workbuddy",
                "config": self.home / ".workbuddy" / ".mcp.json",
                "skill": self.home / ".workbuddy" / "skills" / PLUGIN_NAME,
            },
            "cursor": {
                "root": self.home / ".cursor",
                "config": self.home / ".cursor" / "mcp.json",
            },
        }

    def detect_clients(self) -> dict[str, ClientStatus]:
        p = self._paths()
        out: dict[str, ClientStatus] = {}

        agy_plug = p["antigravity"]["plugin_dir"]
        out["antigravity"] = ClientStatus(
            client="antigravity",
            display_name="Antigravity（反重力）",
            detected=p["antigravity"]["root"].is_dir(),
            installed=(agy_plug / "plugin.json").is_file() and (agy_plug / "mcp_config.json").is_file(),
            config_path=str(agy_plug),
        )

        claude_cfg = p["claude"]["config"]
        claude_inst = False
        if claude_cfg.is_file():
            try:
                claude_inst = PLUGIN_NAME in (json.loads(claude_cfg.read_text(encoding="utf-8")).get("mcpServers") or {})
            except Exception:
                claude_inst = False
        out["claude"] = ClientStatus(
            client="claude",
            display_name="Claude Code",
            detected=claude_cfg.is_file() or p["claude"]["root"].is_dir(),
            installed=claude_inst,
            config_path=str(claude_cfg),
        )

        cd_cfg = p["claude_desktop"]["config"]
        cd_inst = False
        if cd_cfg.is_file():
            try:
                cd_inst = PLUGIN_NAME in (json.loads(cd_cfg.read_text(encoding="utf-8")).get("mcpServers") or {})
            except Exception:
                cd_inst = False
        out["claude_desktop"] = ClientStatus(
            client="claude_desktop",
            display_name="Claude 桌面版",
            detected=p["claude_desktop"]["root"].is_dir() or cd_cfg.is_file(),
            installed=cd_inst,
            config_path=str(cd_cfg),
        )

        codex_cfg = p["codex"]["config"]
        codex_inst = False
        if codex_cfg.is_file():
            try:
                parsed_cx = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
                codex_inst = PLUGIN_NAME in (parsed_cx.get("mcp_servers") or {})
            except Exception:
                codex_inst = "[mcp_servers.voice-memo-review]" in codex_cfg.read_text(encoding="utf-8", errors="ignore")
        out["codex"] = ClientStatus(
            client="codex",
            display_name="Codex 桌面版",
            detected=p["codex"]["root"].is_dir() or codex_cfg.is_file(),
            installed=codex_inst,
            config_path=str(codex_cfg),
        )

        wb_cfg = p["workbuddy"]["config"]
        wb_inst = False
        if wb_cfg.is_file():
            try:
                wb_inst = PLUGIN_NAME in (json.loads(wb_cfg.read_text(encoding="utf-8")).get("mcpServers") or {})
            except Exception:
                wb_inst = False
        wb_detected = p["workbuddy"]["root"].is_dir() or wb_cfg.is_file()
        if not wb_detected and self.home == Path.home().resolve():
            wb_detected = Path("/Applications/WorkBuddy.app").is_dir()
        out["workbuddy"] = ClientStatus(
            client="workbuddy",
            display_name="WorkBuddy 桌面版",
            detected=wb_detected,
            installed=wb_inst,
            config_path=str(wb_cfg),
        )

        cursor_cfg = p["cursor"]["config"]
        cursor_inst = False
        if cursor_cfg.is_file():
            try:
                cursor_inst = PLUGIN_NAME in (json.loads(cursor_cfg.read_text(encoding="utf-8")).get("mcpServers") or {})
            except Exception:
                cursor_inst = False
        out["cursor"] = ClientStatus(
            client="cursor",
            display_name="Cursor",
            detected=p["cursor"]["root"].is_dir() or cursor_cfg.is_file(),
            installed=cursor_inst,
            config_path=str(cursor_cfg),
        )
        return out

    def install(self, targets: list[str] | None = None) -> dict[str, InstallResult]:
        detected = self.detect_clients()
        if not targets:
            selected = [k for k, st in detected.items() if st.detected]
        else:
            selected = [t.strip().lower() for t in targets if t.strip().lower() in detected]

        results: dict[str, InstallResult] = {}
        for client in selected:
            if client == "antigravity":
                results[client] = self._install_antigravity()
            elif client == "claude":
                results[client] = self._install_json_mcp("claude", self._paths()["claude"]["config"], self._paths()["claude"]["skill"])
            elif client == "claude_desktop":
                results[client] = self._install_json_mcp("claude_desktop", self._paths()["claude_desktop"]["config"], None)
            elif client == "workbuddy":
                results[client] = self._install_json_mcp("workbuddy", self._paths()["workbuddy"]["config"], self._paths()["workbuddy"]["skill"])
            elif client == "cursor":
                results[client] = self._install_json_mcp("cursor", self._paths()["cursor"]["config"], None)
            elif client == "codex":
                results[client] = self._install_codex()
        return results

    def uninstall(self, targets: list[str] | None = None) -> dict[str, InstallResult]:
        all_clients = ("antigravity", "claude", "claude_desktop", "codex", "workbuddy", "cursor")
        selected = [t.strip().lower() for t in targets if t.strip().lower() in all_clients] if targets else list(all_clients)
        results: dict[str, InstallResult] = {}
        for client in selected:
            if client == "antigravity":
                results[client] = self._uninstall_antigravity()
            elif client == "claude":
                results[client] = self._uninstall_json_mcp("claude", self._paths()["claude"]["config"], self._paths()["claude"]["skill"])
            elif client == "claude_desktop":
                results[client] = self._uninstall_json_mcp("claude_desktop", self._paths()["claude_desktop"]["config"], None)
            elif client == "workbuddy":
                results[client] = self._uninstall_json_mcp("workbuddy", self._paths()["workbuddy"]["config"], self._paths()["workbuddy"]["skill"])
            elif client == "cursor":
                results[client] = self._uninstall_json_mcp("cursor", self._paths()["cursor"]["config"], None)
            elif client == "codex":
                results[client] = self._uninstall_codex()
        return results

    def _install_antigravity(self) -> InstallResult:
        plug_dir = self._paths()["antigravity"]["plugin_dir"]
        plug_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            plug_dir / "plugin.json",
            json.dumps(
                {
                    "name": PLUGIN_NAME,
                    "displayName": "录音自动分析助手",
                    "version": __version__,
                    "description": "可插拔本地声纹切段、多引擎转写与显化规则录音自动分析插件。",
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
        )
        _atomic_write_text(
            plug_dir / "mcp_config.json",
            json.dumps(
                {
                    "mcpServers": {
                        PLUGIN_NAME: {
                            "command": str(self.vmr_bin),
                            "args": ["mcp"],
                        }
                    }
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
        )
        _copy_skill(self.skill_source_dir, plug_dir / "skills" / PLUGIN_NAME)
        return InstallResult("antigravity", True, "已生成独立 Antigravity 插件（自动加载，未修改全局 config.json）", str(plug_dir))

    def _uninstall_antigravity(self) -> InstallResult:
        plug_dir = self._paths()["antigravity"]["plugin_dir"]
        if plug_dir.exists():
            safe_rmtree(plug_dir)
        return InstallResult("antigravity", True, "已移除 Antigravity 插件目录", str(plug_dir))

    def _install_json_mcp(self, client: str, cfg_path: Path, skill_dst: Path | None) -> InstallResult:
        with _config_lock(cfg_path):
            data: dict = {}
            if cfg_path.is_file():
                try:
                    loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    return InstallResult(client, False, f"已有 JSON 配置解析失败，已中止写入：{exc}", str(cfg_path))
                if not isinstance(loaded, dict):
                    return InstallResult(client, False, "已有 JSON 顶层不是对象，已中止写入防止破坏原配置", str(cfg_path))
                data = loaded
            servers = data.setdefault("mcpServers", {})
            if not isinstance(servers, dict):
                return InstallResult(client, False, "已有配置 mcpServers 字段不是对象，已中止写入", str(cfg_path))
            _backup_if_exists(cfg_path)
            entry: dict = {"command": str(self.vmr_bin), "args": ["mcp"]}
            if client == "claude":
                entry["type"] = "stdio"
            servers[PLUGIN_NAME] = entry
            _atomic_write_text(cfg_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        if skill_dst is not None:
            _copy_skill(self.skill_source_dir, skill_dst)
        return InstallResult(
            client,
            True,
            f"已写入 MCP 配置与 Skill（已保留备份 {cfg_path.name}.orig.bak / .bak）；首次接入请新开对话或重启客户端生效",
            str(cfg_path),
        )

    def _uninstall_json_mcp(self, client: str, cfg_path: Path, skill_dst: Path | None) -> InstallResult:
        if cfg_path.is_file():
            with _config_lock(cfg_path):
                try:
                    data = json.loads(cfg_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    return InstallResult(client, False, f"已有 JSON 配置解析失败，未修改文件：{exc}", str(cfg_path))
                if not isinstance(data, dict):
                    return InstallResult(client, False, "已有 JSON 顶层不是对象，未修改文件", str(cfg_path))
                if "mcpServers" in data and not isinstance(data["mcpServers"], dict):
                    return InstallResult(client, False, "已有 JSON 配置 mcpServers 字段不是对象，未修改文件", str(cfg_path))
                if isinstance(data.get("mcpServers"), dict) and PLUGIN_NAME in data["mcpServers"]:
                    _backup_if_exists(cfg_path)
                    data["mcpServers"].pop(PLUGIN_NAME, None)
                    _atomic_write_text(cfg_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        if skill_dst is not None and skill_dst.exists():
            safe_rmtree(skill_dst)
        return InstallResult(client, True, "已从配置中移除 voice-memo-review", str(cfg_path))

    def _install_codex(self) -> InstallResult:
        cfg_path = self._paths()["codex"]["config"]
        skill_dst = self._paths()["codex"]["skill"]
        with _config_lock(cfg_path):
            existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
            if existing.strip():
                try:
                    tomllib.loads(existing)
                except tomllib.TOMLDecodeError as exc:
                    return InstallResult("codex", False, f"已有 Codex TOML 解析失败，已中止写入：{exc}", str(cfg_path))
            cleaned = _strip_codex_section(existing)
            if cleaned.strip():
                cleaned_obj = tomllib.loads(cleaned)
                if PLUGIN_NAME in ((cleaned_obj.get("mcp_servers")) or {}):
                    return InstallResult(
                        "codex",
                        False,
                        "检测到与其他服务共享内联表的 voice-memo-review 配置，为保护同行其他配置未自动改写，请手动拆分后再安装",
                        str(cfg_path),
                    )
            cmd_lit = json.dumps(str(self.vmr_bin), ensure_ascii=False)
            block = (
                f"{CODEX_BEGIN}\n"
                "[mcp_servers.voice-memo-review]\n"
                f"command = {cmd_lit}\n"
                'args = ["mcp"]\n'
                f"{CODEX_END}\n"
            )
            final_text = (cleaned.rstrip("\r\n") + "\n\n" + block) if cleaned.strip() else block
            ok_sem, err_sem = _verify_codex_toml_semantics(existing, final_text)
            if not ok_sem:
                return InstallResult("codex", False, err_sem, str(cfg_path))
            if final_text != existing:
                _backup_if_exists(cfg_path)
                _atomic_write_text(cfg_path, final_text)
        _copy_skill(self.skill_source_dir, skill_dst)
        return InstallResult(
            "codex",
            True,
            f"已写入 Codex TOML 受管区块与 Skill（已保留备份 {cfg_path.name}.orig.bak / .bak）；请新开 Codex 对话或重启客户端使 MCP 工具生效",
            str(cfg_path),
        )

    def _uninstall_codex(self) -> InstallResult:
        cfg_path = self._paths()["codex"]["config"]
        skill_dst = self._paths()["codex"]["skill"]
        if cfg_path.is_file():
            with _config_lock(cfg_path):
                existing = cfg_path.read_text(encoding="utf-8")
                if existing.strip():
                    try:
                        tomllib.loads(existing)
                    except tomllib.TOMLDecodeError as exc:
                        return InstallResult("codex", False, f"已有 Codex TOML 解析失败，未修改文件：{exc}", str(cfg_path))
                cleaned = _strip_codex_section(existing)
                ok_sem, err_sem = _verify_codex_toml_semantics(existing, cleaned)
                if not ok_sem:
                    return InstallResult("codex", False, err_sem, str(cfg_path))
                after_obj = tomllib.loads(cleaned) if cleaned.strip() else {}
                if PLUGIN_NAME in ((after_obj.get("mcp_servers")) or {}):
                    return InstallResult(
                        "codex",
                        False,
                        "检测到与其他服务共享内联表的 voice-memo-review 配置，为保护同行其他配置未自动移除，请手动删除该键",
                        str(cfg_path),
                    )
                if cleaned != existing:
                    _backup_if_exists(cfg_path)
                    _atomic_write_text(cfg_path, cleaned)
        if skill_dst.exists():
            safe_rmtree(skill_dst)
        return InstallResult("codex", True, "已从 Codex 配置中移除 voice-memo-review", str(cfg_path))
