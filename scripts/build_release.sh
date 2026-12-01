#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY_BIN="/opt/homebrew/bin/python3.13"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="$(command -v python3)"
fi
VERSION="$("$PY_BIN" -c "import sys; sys.path.insert(0, '$REPO_ROOT'); import voice_review; print(voice_review.__version__)")"

DIST_DIR="$REPO_ROOT/dist"
STAGE_NAME="voice-memo-review-v${VERSION}"
STAGE_DIR="$DIST_DIR/$STAGE_NAME"
ARCHIVE_NAME="vmr-macos-arm64-v${VERSION}.tar.gz"
ARCHIVE_PATH="$DIST_DIR/$ARCHIVE_NAME"

FLUIDAUDIO_BIN="${FLUIDAUDIO_BIN:-}"
if [ -z "${FLUIDAUDIO_BIN}" ]; then
  for cand in "$HOME/.local/share/voice-memo-review/bin/fluidaudiocli" "$(command -v fluidaudiocli 2>/dev/null || true)" "$HOME/.local/bin/fluidaudiocli"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then
      FLUIDAUDIO_BIN="$cand"
      break
    fi
  done
fi
FLUIDAUDIO_MODELS_DIR="${FLUIDAUDIO_MODELS_DIR:-$HOME/Library/Application Support/FluidAudio/Models/speaker-diarization}"
STATIC_FFMPEG_BIN="${STATIC_FFMPEG_BIN:-}"
STATIC_FFPROBE_BIN="${STATIC_FFPROBE_BIN:-}"

rm -rf "$STAGE_DIR" "$ARCHIVE_PATH"
mkdir -p "$STAGE_DIR/bin" "$STAGE_DIR/models" "$DIST_DIR"

cp -R "$REPO_ROOT/voice_review" "$REPO_ROOT/templates" "$REPO_ROOT/skills" "$REPO_ROOT/prompts" "$REPO_ROOT/licenses" "$STAGE_DIR/"
cp "$REPO_ROOT/vmr" "$REPO_ROOT/config.example.toml" "$REPO_ROOT/LICENSE" "$REPO_ROOT/THIRD_PARTY_NOTICES.md" "$REPO_ROOT/README.md" "$REPO_ROOT/AI_SETUP.md" "$STAGE_DIR/"
cp "$REPO_ROOT/scripts/install.sh" "$STAGE_DIR/install.sh"
chmod +x "$STAGE_DIR/vmr" "$STAGE_DIR/install.sh"

# 双击图形入口（非技术同事免开终端直接进可视化控制台）
cat > "$STAGE_DIR/启动控制台.command" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ ! -x "$HOME/.local/bin/vmr" ]; then
  VMR_NO_OPEN_UI=1 "$HERE/install.sh"
fi
exec "$HOME/.local/bin/vmr" ui
EOF
chmod +x "$STAGE_DIR/启动控制台.command"

# 打包零本机路径残留的预编译 fluidaudiocli（macOS 14+ arm64）
if [ -n "$FLUIDAUDIO_BIN" ] && [ -x "$FLUIDAUDIO_BIN" ]; then
  cp "$FLUIDAUDIO_BIN" "$STAGE_DIR/bin/fluidaudiocli"
  chmod +x "$STAGE_DIR/bin/fluidaudiocli"
  echo "✅ 已打入预编译 fluidaudiocli（$(du -sh "$STAGE_DIR/bin/fluidaudiocli" | awk '{print $1}')）"
else
  echo "❌ 未找到可用的 fluidaudiocli（${FLUIDAUDIO_BIN}），中止构建。" >&2
  exit 1
fi

# 打包 21MB Core ML 离线声纹模型（保留 provenance.json）
if [ -d "$FLUIDAUDIO_MODELS_DIR" ]; then
  cp -R "$FLUIDAUDIO_MODELS_DIR" "$STAGE_DIR/models/speaker-diarization"
  echo "✅ 已打入离线 Core ML 声纹模型（$(du -sh "$STAGE_DIR/models/speaker-diarization" | awk '{print $1}')）"
else
  echo "❌ 未找到离线声纹模型目录（${FLUIDAUDIO_MODELS_DIR}），中止构建。" >&2
  exit 1
fi

if [ -n "$STATIC_FFMPEG_BIN" ] && [ -x "$STATIC_FFMPEG_BIN" ]; then
  cp "$STATIC_FFMPEG_BIN" "$STAGE_DIR/bin/ffmpeg"
  chmod +x "$STAGE_DIR/bin/ffmpeg"
fi
if [ -n "$STATIC_FFPROBE_BIN" ] && [ -x "$STATIC_FFPROBE_BIN" ]; then
  cp "$STATIC_FFPROBE_BIN" "$STAGE_DIR/bin/ffprobe"
  chmod +x "$STAGE_DIR/bin/ffprobe"
fi

# 彻底清理缓存与 macOS AppleDouble 元数据文件
find "$STAGE_DIR" \( -name "__pycache__" -o -name "*.pyc" -o -name ".DS_Store" -o -name "._*" \) -exec rm -rf {} + 2>/dev/null || true

# 使用 Python tarfile 生成属主标准化（root:wheel 0:0）、无本机 UID/用户名/扩展属性的确定性 tar.gz，并执行逐字节安全隐私门禁
"$PY_BIN" - "$STAGE_DIR" "$ARCHIVE_PATH" "$STAGE_NAME" <<'PY'
import getpass
import gzip
import os
from pathlib import Path
import sys
import tarfile

stage_dir = Path(sys.argv[1]).resolve()
archive_path = Path(sys.argv[2]).resolve()
stage_name = sys.argv[3]

def _reset_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "wheel"
    ti.mtime = 1735689600
    ti.pax_headers = {}
    return ti

with open(archive_path, "wb") as raw_fh:
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh:
        with tarfile.open(mode="w", fileobj=gz_fh, format=tarfile.PAX_FORMAT) as tf:
            for item in sorted(stage_dir.rglob("*")):
                rel = item.relative_to(stage_dir.parent)
                tf.add(str(item), arcname=str(rel), recursive=False, filter=_reset_tarinfo)

# === 发布前强门禁：逐条目头 + 全文件原始字节扫描 ===
forbidden_bytes = [
    b"/" + b"Users" + b"/",
    b"/private" + b"/tmp",
    b"/tmp/" + b"fa_clean",
]
required_members = {
    f"{stage_name}/LICENSE",
    f"{stage_name}/THIRD_PARTY_NOTICES.md",
    f"{stage_name}/licenses/FluidAudio-Apache-2.0.txt",
    f"{stage_name}/licenses/fastcluster-LICENSE.md",
    f"{stage_name}/licenses/vbx-LICENSE.md",
    f"{stage_name}/licenses/speaker-diarization-NOTICE.md",
    f"{stage_name}/bin/fluidaudiocli",
    f"{stage_name}/models/speaker-diarization/provenance.json",
}

seen_members = set()
with tarfile.open(archive_path, "r:gz") as tf:
    for m in tf.getmembers():
        seen_members.add(m.name)
        if m.uid != 0 or m.gid != 0 or m.uname not in ("", "root") or m.gname not in ("", "wheel"):
            raise SystemExit(f"[GATE FAIL] tar 条目头暴露非标准属主: {m.name} ({m.uname}:{m.gname} {m.uid}:{m.gid})")
        if Path(m.name).name.startswith("._") or "__pycache__" in m.name or m.name.endswith(".pyc"):
            raise SystemExit(f"[GATE FAIL] 归档混入临时或元数据文件: {m.name}")
        header_probe = f"{m.name}\n{m.linkname}\n{m.pax_headers}".encode("utf-8")
        for pat in forbidden_bytes:
            if pat.lower() in header_probe.lower():
                raise SystemExit(f"[GATE FAIL] 归档路径头命中敏感字节 {pat!r}: {m.name}")
        if m.isfile():
            fobj = tf.extractfile(m)
            data = fobj.read() if fobj is not None else b""
            low = data.lower()
            for pat in forbidden_bytes:
                if pat.lower() in low:
                    idx = low.find(pat.lower())
                    snippet = data[max(0, idx - 16): min(len(data), idx + 48)]
                    raise SystemExit(f"[GATE FAIL] 文件 {m.name} 偏移 0x{idx:x} 命中敏感字节 {pat!r}: {snippet!r}")
            # 允许公开仓库标识 shane1124/voice-memo-review，但严禁任何其他位置出现构建机用户名残留
            scrubbed = low.replace(b"shane1124/voice-memo-review", b"")
            builder_user = getpass.getuser().strip().lower().encode("utf-8")
            if len(builder_user) >= 3 and builder_user not in (b"root", b"runner", b"builder"):
                if builder_user in scrubbed:
                    idx = scrubbed.find(builder_user)
                    raise SystemExit(f"[GATE FAIL] 文件 {m.name} 发现非仓库标识的构建机用户名残留 (offset≈0x{idx:x})")

missing = sorted(required_members - seen_members)
if missing:
    raise SystemExit(f"[GATE FAIL] 归档缺少必需许可证或组件文件: {missing}")

print(f"✅ 发布隐私与许可门禁通过：共核验 {len(seen_members)} 个归档条目，0 本机路径残留，属主全量标准化为 root:wheel(0:0)。")
PY

(cd "$DIST_DIR" && shasum -a 256 "$ARCHIVE_NAME" > SHA256SUMS)
rm -rf "$STAGE_DIR"

echo ""
echo "🎉 离线分发包构建完成："
echo "   - 归档文件：$DIST_DIR/${ARCHIVE_NAME}（$(du -sh "$DIST_DIR/${ARCHIVE_NAME}" | awk '{print $1}')）"
echo "   - 校验清单：$DIST_DIR/SHA256SUMS"
cat "$DIST_DIR/SHA256SUMS"
