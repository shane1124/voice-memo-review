#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

chmod +x "$ROOT/vmr" "$ROOT/scripts/install.sh"

VMR_HOME_DIR="${VMR_HOME:-$HOME/.config/voice-memo-review}"
mkdir -p "$VMR_HOME_DIR"
chmod 700 "$VMR_HOME_DIR" 2>/dev/null || true

if [[ ! -f "$VMR_HOME_DIR/config.toml" ]]; then
  cp "$ROOT/config.example.toml" "$VMR_HOME_DIR/config.toml"
  chmod 600 "$VMR_HOME_DIR/config.toml" 2>/dev/null || true
  echo "✅ 已从模板创建用户配置：$VMR_HOME_DIR/config.toml"
else
  echo "ℹ️  已存在 $VMR_HOME_DIR/config.toml，跳过覆盖"
fi

echo ""
echo "正在执行环境自检..."
"$ROOT/vmr" --vmr-home "$VMR_HOME_DIR" doctor
