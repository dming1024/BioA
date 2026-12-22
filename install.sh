#!/usr/bin/env bash
# Install/refresh BioA.
#
# Backends:
#   ./install.sh            # default: uv + local .venv (existing behavior)
#   ./install.sh --conda    # Conda/Mamba isolated environment (python + R)
#   ./install.sh --venv     # explicitly use uv + .venv
#
# Environment overrides:
#   BIOA_CONDA_ENV          Conda env name (default: bioa_env)
#   BIOA_CONDA_PREFIX       Explicit Conda env prefix (takes precedence)
#   BIOA_CONDA_MANAGER      Path to mamba/micromamba/conda
#   BIOA_PYTHON             Python version for uv venv (default: 3.13, fallback 3.11)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

BACKEND="${BIOA_INSTALL_BACKEND:-venv}"
for arg in "$@"; do
  case "$arg" in
    --conda) BACKEND="conda" ;;
    --venv|--uv) BACKEND="venv" ;;
    -h|--help)
      grep '^#' "$0" | grep -v '^#!/' | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "未知参数：$arg（可用：--conda / --venv / --help）" >&2
      exit 2
      ;;
  esac
done

find_conda_manager() {
  if [ -n "${BIOA_CONDA_MANAGER:-}" ] && [ -x "${BIOA_CONDA_MANAGER}" ]; then
    echo "$BIOA_CONDA_MANAGER"; return 0
  fi
  for c in mamba micromamba conda; do
    if command -v "$c" >/dev/null 2>&1; then
      command -v "$c"; return 0
    fi
  done
  return 1
}

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
  elif [ -x "$HOME/.local/bin/uv" ]; then
    echo "$HOME/.local/bin/uv"
  elif [ -x "/root/.local/bin/uv" ]; then
    echo "/root/.local/bin/uv"
  fi
}

install_with_venv() {
  local UV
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
}

install_with_conda() {
  local MANAGER
  MANAGER="$(find_conda_manager || true)"
  if [ -z "$MANAGER" ]; then
    echo "❌ 未检测到 Conda / Mamba / Micromamba。" >&2
    echo "   建议安装 Miniforge：https://github.com/conda-forge/miniforge" >&2
    echo "   或使用默认虚拟环境安装：./install.sh --venv" >&2
    exit 1
  fi

  local ENV_NAME="${BIOA_CONDA_ENV:-bioa_env}"
  local ENV_PREFIX="${BIOA_CONDA_PREFIX:-}"
  local TARGET_ARGS=()
  if [ -n "$ENV_PREFIX" ]; then
    TARGET_ARGS=(-p "$ENV_PREFIX")
  else
    TARGET_ARGS=(-n "$ENV_NAME")
  fi

  echo "🚀 使用 Conda 后端初始化 BioA 环境..."
  echo "   管理器：$MANAGER"

  echo "📦 创建/更新环境（python=3.11, r-base>=4.3, pip）..."
  if ! "$MANAGER" create -y "${TARGET_ARGS[@]}" -c conda-forge \
      python=3.11 "r-base>=4.3" pip; then
    "$MANAGER" install -y "${TARGET_ARGS[@]}" -c conda-forge \
      python=3.11 "r-base>=4.3" pip
  fi

  echo "🐍 安装 BioA 及 Python 依赖..."
  "$MANAGER" run "${TARGET_ARGS[@]}" python -m pip install -e . pytest pytest-asyncio

  local PREFIX
  PREFIX="$("$MANAGER" run "${TARGET_ARGS[@]}" python -c 'import sys; print(sys.prefix)')"

  echo "📊 安装技能声明的 R 包（优先 conda-forge/bioconda，失败时回退 CRAN/Bioconductor）..."
  BIOA_PKG_BACKEND=conda \
  BIOA_CONDA_MANAGER="$MANAGER" \
  BIOA_CONDA_ENV="$ENV_NAME" \
  BIOA_CONDA_PREFIX="$PREFIX" \
    "$MANAGER" run "${TARGET_ARGS[@]}" python -m bioa --install-r-packages || true

  BIN_DIR="$HOME/.local/bin"
  mkdir -p "$BIN_DIR"
  if [ -x "$PREFIX/bin/BioA" ]; then
    {
      echo '#!/usr/bin/env bash'
      printf 'exec %q run' "$MANAGER"
      for arg in "${TARGET_ARGS[@]}"; do printf ' %q' "$arg"; done
      printf ' %q "$@"\n' "$PREFIX/bin/BioA"
    } > "$BIN_DIR/BioA"
    chmod +x "$BIN_DIR/BioA"
    ln -sf "$BIN_DIR/BioA" "$BIN_DIR/bioa"
  fi

  if [ ! -f "$ROOT/.env" ] && [ -f "$ROOT/.env.example" ]; then
    cp "$ROOT/.env.example" "$ROOT/.env"
    echo "已从 .env.example 创建 .env（默认规则模式，可编辑配置 LLM）。"
  fi

  echo
  echo "✅ Conda 环境初始化完成：$PREFIX"
  if [ -n "$ENV_PREFIX" ]; then
    echo "   激活：conda activate $ENV_PREFIX  （或使用上面的 BioA 启动包装脚本）"
  else
    echo "   激活：conda activate $ENV_NAME"
  fi
  echo "   检查：BioA --doctor"
}

if [ "$BACKEND" = "conda" ]; then
  install_with_conda
else
  install_with_venv
fi

if ! command -v Rscript >/dev/null 2>&1 && [ "$BACKEND" != "conda" ]; then
  echo
  echo "⚠ 未检测到 R 运行时（Rscript）。BioA 的 Python 部分已安装，但分析技能需要 R。"
  .venv/bin/python -c "from bioa.execution.r_runtime import reason_r_missing_message; print(reason_r_missing_message())" || true
  echo
  echo "可以运行：BioA --install-r    （已安装 mamba/conda 时自动创建隔离 R 环境；否则回退系统包管理器，可能需要 sudo）"
  echo "推荐：安装 micromamba/Miniforge（无需 sudo）后再运行 BioA --install-r"
  echo "或手动安装 R 后运行：BioA --doctor / BioA --install-r-packages"
  echo "如已安装 Conda/Mamba，也可使用：./install.sh --conda 创建带 R 的隔离环境。"
elif command -v Rscript >/dev/null 2>&1; then
  echo "✔ 已检测到 R 运行时：$(command -v Rscript)"
  echo "  建议运行 BioA --doctor 检查 R 包；缺失包可在首次分析时自动安装，或运行 BioA --install-r-packages。"
fi
echo "在任意目录输入 BioA 即可启动。"
