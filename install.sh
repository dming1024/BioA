#!/usr/bin/env bash
# Install/refresh BioA in editable mode and expose the `BioA` command on PATH.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
  elif [ -x "$HOME/.local/bin/uv" ]; then
    echo "$HOME/.local/bin/uv"
  elif [ -x "/root/.local/bin/uv" ]; then
    echo "/root/.local/bin/uv"
  fi
}

UV="$(find_uv || true)"
if [ -z "$UV" ]; then
  echo "未找到 uv。请先安装：curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
  exit 1
fi

if [ ! -x ".venv/bin/python" ] || ! .venv/bin/python -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
  echo "创建虚拟环境 .venv ..."
  "$UV" venv --python "${BIOA_PYTHON:-3.13}" .venv || "$UV" venv --python "${BIOA_PYTHON:-3.11}" .venv
fi

echo "安装依赖与 BioA ..."
"$UV" pip install --python .venv/bin/python -e . pytest pytest-asyncio

BIN_DIR="$HOME/.local/bin"
mkdir -p "$BIN_DIR"
ln -sf "$ROOT/.venv/bin/BioA" "$BIN_DIR/BioA"
ln -sf "$ROOT/.venv/bin/BioA" "$BIN_DIR/bioa"

if [ ! -f "$ROOT/.env" ] && [ -f "$ROOT/.env.example" ]; then
  cp "$ROOT/.env.example" "$ROOT/.env"
  echo "已从 .env.example 创建 .env（默认规则模式，可编辑配置 LLM）。"
fi

echo
echo "安装完成：$BIN_DIR/BioA -> $ROOT/.venv/bin/BioA"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "提示：$BIN_DIR 不在 PATH 中，请加入 shell 配置。" ;;
esac
echo "在任意目录输入 BioA 即可启动。"
