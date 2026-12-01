"""API 密钥与敏感凭证本地隔离存储（独立 secrets.json，强制 0600 权限、按目标 Origin 绑定、拦截跨域重定向转发凭证）。"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any, Iterator
import urllib.error
import urllib.parse
import urllib.request

_ORIGINS_META_KEY = "__origins__"

DEFAULT_SECRET_ORIGINS: dict[str, str] = {
    "gemini_api_key": "https://generativelanguage.googleapis.com",
    "gemini_transcriber_api_key": "https://generativelanguage.googleapis.com",
    "gemini_analyzer_api_key": "https://generativelanguage.googleapis.com",
    "openai_asr_api_key": "https://api.openai.com",
    "openai_llm_api_key": "https://api.openai.com",
}


def mask_secret(value: str) -> str:
    """将密钥脱敏为掩码展示，保留末尾最多 4 位以便辨识。"""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "****"
    if len(text) <= 8:
        return "****" + text[-2:]
    prefix = text[:3] if text.startswith(("sk-", "AIz", "gsk")) else ""
    return f"{prefix}****{text[-4:]}"


def normalize_url_origin(raw_url: str) -> str:
    """提取并标准化 URL 的协议、主机与非默认端口（scheme://host[:port]），非法地址抛出 ValueError。"""
    text = (raw_url or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        raise ValueError(f"服务地址无效（仅支持 http/https 完整地址）：{raw_url}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"服务地址端口无效：{raw_url}") from exc
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        return f"{scheme}://{host_fmt}:{port}"
    return f"{scheme}://{host_fmt}"


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """严格阻止携带 API Key 的请求在 HTTP 30x 重定向时跨越不同 Origin 泄露凭证。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        src_origin = normalize_url_origin(req.full_url)
        dst_abs = urllib.parse.urljoin(req.full_url, newurl)
        dst_origin = normalize_url_origin(dst_abs)
        if src_origin != dst_origin:
            raise urllib.error.HTTPError(
                dst_abs,
                403,
                f"安全策略已拦截跨源重定向（{src_origin} -> {dst_origin}），拒绝转发 API 凭证",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, dst_abs)


_SAFE_OPENER = urllib.request.build_opener(_SameOriginRedirectHandler)


def safe_urlopen(req: urllib.request.Request, *, timeout: float = 30.0):
    """执行带同源重定向守卫的 HTTP 请求，防止 API 凭证被重定向转发至第三方域名。"""
    normalize_url_origin(req.full_url)
    return _SAFE_OPENER.open(req, timeout=timeout)


class SecretStore:
    """独立管理本机 secrets.json：原子替换 + 0600 权限 + 跨进程文件锁 + 目标 Origin 绑定 + 损坏保护。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser().resolve()

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.parent / f".{self.path.name}.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _abort_corrupt(self, reason: str, cause: Exception | None = None) -> None:
        bak = self.path.with_name(f"{self.path.name}.corrupt.{int(time.time())}.bak")
        backed_up = False
        bak_err = ""
        if self.path.is_file():
            try:
                shutil.copy2(self.path, bak)
                os.chmod(bak, 0o600)
                backed_up = True
            except OSError as cp_exc:
                bak_err = str(cp_exc)
        if backed_up:
            msg = f"密钥文件 secrets.json 损坏（{reason}），已备份原件至 {bak.name} 并拒绝覆盖"
        else:
            extra = f"，备份副本创建未成功：{bak_err}" if bak_err else ""
            msg = f"密钥文件 secrets.json 损坏（{reason}），已保留原件拒绝覆盖{extra}"
        if cause is not None:
            raise ValueError(f"{msg}：{cause}") from cause
        raise ValueError(msg)

    def _load_bundle(self, *, strict_on_corrupt: bool = False) -> tuple[dict[str, str], dict[str, str]]:
        if not self.path.is_file():
            return {}, {}
        try:
            raw_text = self.path.read_text(encoding="utf-8")
            raw = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            if strict_on_corrupt:
                self._abort_corrupt("JSON 语法或文件读取错误", exc)
            return {}, {}
        if not isinstance(raw, dict):
            if strict_on_corrupt:
                self._abort_corrupt("顶层不是 JSON 对象")
            return {}, {}

        secrets_map: dict[str, str] = {}
        origins_map: dict[str, str] = {}
        if _ORIGINS_META_KEY in raw:
            raw_origins = raw.get(_ORIGINS_META_KEY)
            if not isinstance(raw_origins, dict):
                if strict_on_corrupt:
                    self._abort_corrupt(f"{_ORIGINS_META_KEY} 字段不是对象")
                return {}, {}
            for k, v in raw_origins.items():
                if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
                    if strict_on_corrupt:
                        self._abort_corrupt(f"Origin 项 {k!r} 类型或值无效")
                    continue
                try:
                    origins_map[k.strip()] = normalize_url_origin(v)
                except ValueError as exc:
                    if strict_on_corrupt:
                        self._abort_corrupt(f"Origin 项 {k!r} 地址非法", exc)
                    continue

        for k, v in raw.items():
            if k == _ORIGINS_META_KEY:
                continue
            if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
                if strict_on_corrupt:
                    self._abort_corrupt(f"密钥项 {k!r} 不是非空字符串")
                continue
            secrets_map[k.strip()] = v.strip()
        return secrets_map, origins_map

    def _save_bundle(self, secrets_map: dict[str, str], origins_map: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        clean_origins = {k: v for k, v in origins_map.items() if k in secrets_map and v}
        out_obj: dict[str, Any] = dict(secrets_map)
        if clean_origins:
            out_obj[_ORIGINS_META_KEY] = clean_origins
        payload = json.dumps(out_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".secrets-", suffix=".tmp", dir=str(self.path.parent))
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

    def get_origin(self, key: str) -> str:
        _, origins = self._load_bundle(strict_on_corrupt=False)
        return origins.get(key.strip(), "")

    def get(self, key: str, *, env_var: str = "") -> str:
        secrets_map, _ = self._load_bundle(strict_on_corrupt=False)
        val = secrets_map.get(key, "").strip()
        if val:
            return val
        if env_var:
            return os.environ.get(env_var, "").strip()
        return ""

    def bind_origin_if_unbound(self, key: str, origin_url: str) -> bool:
        """为历史未绑定 Origin 的旧密钥原子写入 Origin 锁；持久化成功才返回 True。"""
        clean_key = (key or "").strip()
        if not clean_key or not (origin_url or "").strip():
            return False
        norm_origin = normalize_url_origin(origin_url)
        with self._file_lock():
            data, origins = self._load_bundle(strict_on_corrupt=True)
            if clean_key not in data:
                return False
            existing = origins.get(clean_key, "")
            if existing:
                return existing == norm_origin
            origins[clean_key] = norm_origin
            self._save_bundle(data, origins)
            return True

    def bind_all_unbound_defaults(self) -> None:
        """将 secrets.json 中尚无 Origin 记录的历史遗留密钥仅锁定至官方默认供应商 Origin，绝不信任启动或外部配置中的自定义新地址。"""
        if not self.path.is_file():
            return
        with self._file_lock():
            try:
                data, origins = self._load_bundle(strict_on_corrupt=True)
            except ValueError:
                return
            changed = False
            for k in list(data.keys()):
                if origins.get(k):
                    continue
                cand = (DEFAULT_SECRET_ORIGINS.get(k) or "").strip()
                if not cand:
                    continue
                try:
                    origins[k] = normalize_url_origin(cand)
                    changed = True
                except ValueError:
                    continue
            if changed:
                self._save_bundle(data, origins)

    def get_for_url(
        self,
        key: str,
        target_url: str,
        *,
        default_url: str = "",
        env_var: str = "",
        fallback_keys: tuple[str, ...] = (),
    ) -> str:
        """按目标服务地址 Origin 严格校验并返回匹配的 API Key；未知来源的历史未绑定密钥仅在官方默认 Origin 下可用。"""
        target_origin = normalize_url_origin(target_url or default_url)
        default_origin = normalize_url_origin(default_url) if default_url else ""
        secrets_map, origins_map = self._load_bundle(strict_on_corrupt=False)
        for cand_key in (key, *fallback_keys):
            clean_k = (cand_key or "").strip()
            if not clean_k:
                continue
            val = secrets_map.get(clean_k, "").strip()
            if not val:
                continue
            bound_origin = origins_map.get(clean_k, "")
            if bound_origin:
                if bound_origin == target_origin:
                    return val
                continue
            official_default = DEFAULT_SECRET_ORIGINS.get(clean_k, "")
            if not official_default or target_origin != official_default:
                continue
            try:
                if self.bind_origin_if_unbound(clean_k, official_default):
                    return val
            except (OSError, ValueError):
                return ""
        if env_var and default_origin and target_origin == default_origin:
            return os.environ.get(env_var, "").strip()
        return ""

    def set(self, key: str, value: str, *, origin: str = "") -> None:
        clean_key = key.strip()
        if not clean_key or clean_key == _ORIGINS_META_KEY:
            raise ValueError("密钥名称无效")
        norm_origin = normalize_url_origin(origin) if origin.strip() else ""
        with self._file_lock():
            data, origins = self._load_bundle(strict_on_corrupt=True)
            clean_val = (value or "").strip()
            if clean_val:
                data[clean_key] = clean_val
                eff_orig = norm_origin or DEFAULT_SECRET_ORIGINS.get(clean_key, "")
                if eff_orig:
                    origins[clean_key] = eff_orig
                else:
                    origins.pop(clean_key, None)
            else:
                data.pop(clean_key, None)
                origins.pop(clean_key, None)
            self._save_bundle(data, origins)

    def update_many(
        self,
        mapping: dict[str, Any],
        *,
        delete_keys: list[str] | None = None,
        origins: dict[str, str] | None = None,
    ) -> None:
        """批量更新密钥与所属 Origin；空字符串与含掩码 '****' 保持原值不覆盖；仅 delete_keys 显式删除。"""
        origin_input = origins or {}
        with self._file_lock():
            data, origins_map = self._load_bundle(strict_on_corrupt=True)
            changed = False
            for k in (delete_keys or []):
                clean_del = str(k).strip()
                if clean_del in data or clean_del in origins_map:
                    data.pop(clean_del, None)
                    origins_map.pop(clean_del, None)
                    changed = True
            for k, v in mapping.items():
                if not isinstance(v, str):
                    continue
                clean_key = str(k).strip()
                clean_val = v.strip()
                if not clean_key or clean_key == _ORIGINS_META_KEY or not clean_val or "****" in clean_val:
                    continue
                raw_orig = str(origin_input.get(clean_key) or "").strip()
                norm_orig = normalize_url_origin(raw_orig) if raw_orig else DEFAULT_SECRET_ORIGINS.get(clean_key, "")
                if data.get(clean_key) != clean_val or origins_map.get(clean_key, "") != norm_orig:
                    data[clean_key] = clean_val
                    if norm_orig:
                        origins_map[clean_key] = norm_orig
                    else:
                        origins_map.pop(clean_key, None)
                    changed = True
            if changed or not self.path.exists():
                self._save_bundle(data, origins_map)

    def delete(self, key: str) -> bool:
        with self._file_lock():
            data, origins = self._load_bundle(strict_on_corrupt=True)
            if key not in data:
                return False
            del data[key]
            origins.pop(key, None)
            self._save_bundle(data, origins)
            return True

    def keys(self) -> list[str]:
        data, _ = self._load_bundle(strict_on_corrupt=False)
        return sorted(data.keys())

    def masked_all(self) -> dict[str, str]:
        data, _ = self._load_bundle(strict_on_corrupt=False)
        return {k: mask_secret(v) for k, v in data.items()}
