#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PKG_ROOT="$SCRIPT_DIR"
if [ ! -d "$PKG_ROOT/voice_review" ] && [ -d "$SCRIPT_DIR/../voice_review" ]; then
  PKG_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
fi

MANAGED_DIR="${VMR_MANAGED_DIR:-$HOME/.local/share/voice-memo-review}"
BIN_DIR="${VMR_BIN_DIR:-$HOME/.local/bin}"
VMR_HOME="${VMR_HOME:-$HOME/.config/voice-memo-review}"
MODEL_TARGET="${VMR_FLUIDAUDIO_MODELS_DIR:-$HOME/Library/Application Support/FluidAudio/Models/speaker-diarization}"

echo "=== voice-memo-review 免编译安全安装 ==="

OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"
if [ "$OS_NAME" != "Darwin" ]; then
  echo "❌ 当前安装脚本仅支持 macOS（检测到 $OS_NAME）。" >&2
  exit 1
fi

MACOS_MAJOR="$(sw_vers -productVersion 2>/dev/null | cut -d. -f1 || echo 0)"
DISABLE_FLUIDAUDIO=0
if [ "$ARCH_NAME" != "arm64" ]; then
  echo "ℹ️  检测到 Intel Mac ($ARCH_NAME)：预编译 fluidaudiocli 仅面向 Apple Silicon，将自动设为无声纹均匀切块模式（preprocessor.mode = \"none\"）。"
  DISABLE_FLUIDAUDIO=1
elif [ "${MACOS_MAJOR:-0}" -lt 14 ] 2>/dev/null; then
  echo "ℹ️  检测到 macOS 版本低于 14.0：FluidAudio Core ML 声纹需要 macOS 14+，将自动设为无声纹均匀切块模式（preprocessor.mode = \"none\"）。"
  DISABLE_FLUIDAUDIO=1
fi

# 检查基础运行依赖（Python 3.11+、ffmpeg、ffprobe）
FOUND_PY=""
for cand in /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /usr/local/bin/python3.13 /usr/local/bin/python3.12 /usr/local/bin/python3.11 "$(command -v python3 2>/dev/null || true)"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      FOUND_PY="$cand"
      break
    fi
  fi
done
if [ -z "$FOUND_PY" ]; then
  echo "❌ 未检测到 Python 3.11+。请先执行：brew install python@3.13 ffmpeg" >&2
  exit 1
fi

for media_tool in ffmpeg ffprobe; do
  if ! command -v "$media_tool" >/dev/null 2>&1 && [ ! -x "/opt/homebrew/bin/$media_tool" ] && [ ! -x "/usr/local/bin/$media_tool" ] && [ ! -x "$PKG_ROOT/bin/$media_tool" ]; then
    echo "❌ 未检测到 $media_tool。请先执行：brew install ffmpeg" >&2
    exit 1
  fi
done

# 1. 在独立临时目录完成候选组装与无副作用自检，全部通过后才落盘用户目录与切换旧版本
mkdir -p "$(dirname "$MANAGED_DIR")"
TMP_STAGE="$(mktemp -d "$(dirname "$MANAGED_DIR")/.vmr-staging.XXXXXX")"
TMP_CHECK_HOME="$(mktemp -d "${TMPDIR:-/tmp}/vmr-doctor-check.XXXXXX")"
cleanup_stage() {
  rm -rf "$TMP_STAGE" "$TMP_CHECK_HOME"
}
trap cleanup_stage EXIT

cp -R "$PKG_ROOT/voice_review" "$PKG_ROOT/templates" "$PKG_ROOT/skills" "$PKG_ROOT/prompts" "$PKG_ROOT/vmr" "$TMP_STAGE/"
for doc_item in LICENSE THIRD_PARTY_NOTICES.md config.example.toml README.md AI_SETUP.md; do
  [ -f "$PKG_ROOT/$doc_item" ] && cp "$PKG_ROOT/$doc_item" "$TMP_STAGE/"
done
[ -d "$PKG_ROOT/licenses" ] && cp -R "$PKG_ROOT/licenses" "$TMP_STAGE/"
if [ -d "$PKG_ROOT/bin" ]; then
  mkdir -p "$TMP_STAGE/bin"
  for bin_item in "$PKG_ROOT/bin"/*; do
    [ -e "$bin_item" ] || continue
    if [ "$(basename "$bin_item")" = "fluidaudiocli" ] && [ "$DISABLE_FLUIDAUDIO" = "1" ]; then
      continue
    fi
    cp "$bin_item" "$TMP_STAGE/bin/"
  done
  chmod +x "$TMP_STAGE/bin"/* 2>/dev/null || true
fi
chmod +x "$TMP_STAGE/vmr"

# 生成隔离自检配置并核验模型目录（剥离指向真实用户文件的绝对路径，确保候选自检零副作用）
if [ -f "$VMR_HOME/config.toml" ]; then
  PYTHONPATH="$TMP_STAGE" "$FOUND_PY" -P -c '
import pathlib, sys, tomllib
from voice_review.config import save_config_dict
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
raw = tomllib.loads(src.read_text(encoding="utf-8"))
for k in ("voiceprints_path", "state_db", "output_dir", "work_dir"):
    raw.pop(k, None)
save_config_dict(dst, raw)
' "$VMR_HOME/config.toml" "$TMP_CHECK_HOME/config.toml"
elif [ -f "$TMP_STAGE/config.example.toml" ]; then
  cp "$TMP_STAGE/config.example.toml" "$TMP_CHECK_HOME/config.toml"
  if [ "$DISABLE_FLUIDAUDIO" = "1" ]; then
    "$FOUND_PY" -c '
import pathlib, sys
p = pathlib.Path(sys.argv[1])
p.write_text(p.read_text(encoding="utf-8").replace("mode = \"fluidaudio\"", "mode = \"none\""), encoding="utf-8")
' "$TMP_CHECK_HOME/config.toml"
  fi
fi

CHECK_MODELS_DIR="$MODEL_TARGET"
NEED_INSTALL_MODELS=0
if [ "$DISABLE_FLUIDAUDIO" = "0" ]; then
  if ! PYTHONPATH="$TMP_STAGE" "$FOUND_PY" -c 'import sys; from pathlib import Path; from voice_review.diarizer import verify_fluidaudio_models; ok, _ = verify_fluidaudio_models(Path(sys.argv[1])); raise SystemExit(0 if ok else 1)' "$MODEL_TARGET" 2>/dev/null; then
    if [ -d "$PKG_ROOT/models/speaker-diarization" ]; then
      CHECK_MODELS_DIR="$PKG_ROOT/models/speaker-diarization"
      NEED_INSTALL_MODELS=1
    fi
  fi
fi

if ! VMR_FLUIDAUDIO_MODELS_DIR="$CHECK_MODELS_DIR" "$TMP_STAGE/vmr" --vmr-home "$TMP_CHECK_HOME" doctor; then
  echo "❌ 新版本候选目录环境或离线模型完整性自检未通过，未修改任何现有安装与用户配置。" >&2
  exit 1
fi

# 2. 自检通过：原子补齐或修复本机离线 Core ML 声纹模型缓存
if [ "$NEED_INSTALL_MODELS" = "1" ] && [ -d "$PKG_ROOT/models/speaker-diarization" ]; then
  mkdir -p "$(dirname "$MODEL_TARGET")"
  TMP_MODEL_STAGE="$(mktemp -d "$(dirname "$MODEL_TARGET")/.sd-model.XXXXXX")"
  cp -R "$PKG_ROOT/models/speaker-diarization/." "$TMP_MODEL_STAGE/"
  OLD_MODEL_BAK="${MODEL_TARGET}.bak.$$"
  rm -rf "$OLD_MODEL_BAK"
  if [ -d "$MODEL_TARGET" ]; then
    mv "$MODEL_TARGET" "$OLD_MODEL_BAK"
  fi
  if mv "$TMP_MODEL_STAGE" "$MODEL_TARGET"; then
    rm -rf "$OLD_MODEL_BAK"
    echo "✅ 已离线预置并校验完整的 21MB Core ML 声纹模型：$MODEL_TARGET"
  else
    rm -rf "$TMP_MODEL_STAGE"
    [ -d "$OLD_MODEL_BAK" ] && mv "$OLD_MODEL_BAK" "$MODEL_TARGET"
    echo "❌ 写入离线声纹模型失败，已回滚原有模型目录。" >&2
    exit 1
  fi
elif [ "$DISABLE_FLUIDAUDIO" = "0" ]; then
  echo "ℹ️  本机已存在完整 FluidAudio 声纹模型缓存，保留未覆盖。"
fi

# 3. 首次初始化用户配置（自动录音监听默认全关）
mkdir -p "$BIN_DIR" "$VMR_HOME"
chmod 700 "$VMR_HOME" 2>/dev/null || true
if [ ! -f "$VMR_HOME/config.toml" ] && [ -f "$TMP_CHECK_HOME/config.toml" ]; then
  cp "$TMP_CHECK_HOME/config.toml" "$VMR_HOME/config.toml"
  chmod 600 "$VMR_HOME/config.toml" 2>/dev/null || true
  echo "✅ 已初始化用户配置（自动监听默认关闭，待选择来源后启用）：$VMR_HOME/config.toml"
fi

# 4. 原子切换受管程序目录
BACKUP_OLD="${MANAGED_DIR}.old.$$"
rm -rf "$BACKUP_OLD"
if [ -d "$MANAGED_DIR" ]; then
  mv "$MANAGED_DIR" "$BACKUP_OLD"
fi
if mv "$TMP_STAGE" "$MANAGED_DIR"; then
  rm -rf "$BACKUP_OLD"
else
  [ -d "$BACKUP_OLD" ] && mv "$BACKUP_OLD" "$MANAGED_DIR"
  echo "❌ 切换受管目录失败，已回滚原版本。" >&2
  exit 1
fi

ln -sf "$MANAGED_DIR/vmr" "$BIN_DIR/vmr"
echo "✅ 程序本体已安全部署至：$MANAGED_DIR"
echo "✅ 命令入口已链接至：$BIN_DIR/vmr"

if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  echo ""
  echo "💡 提示：建议把 $BIN_DIR 加入 ~/.zshrc PATH："
  echo "   echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.zshrc && source ~/.zshrc"
fi

echo ""
echo "🎉 安装完成！"
echo "   - 打开可视化控制台： $BIN_DIR/vmr ui"
echo "   - 一键接入本机 AI：  $BIN_DIR/vmr install"
echo "   - 后台自动监听：     $BIN_DIR/vmr watch"

if [ "${VMR_NO_OPEN_UI:-0}" != "1" ] && [ -t 1 ]; then
  echo "正在为你打开本地可视化控制台…"
  "$BIN_DIR/vmr" ui &
fi
