#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RUNTIME="$ROOT/benchmark_dev/runtime"
BIN="$RUNTIME/bin"
PYENV="$RUNTIME/sglang-venv"
mkdir -p "$RUNTIME" "$BIN" "$RUNTIME/uv-cache" "$RUNTIME/python" "$RUNTIME/playwright-browsers" "$RUNTIME/nltk_data"

# Keep every downloaded tool, cache, and environment under this repository.
export UV_CACHE_DIR="$RUNTIME/uv-cache"
export UV_PYTHON_INSTALL_DIR="$RUNTIME/python"
export UV_INSTALL_DIR="$BIN"
export UV_NO_MODIFY_PATH=1
export UV_CONCURRENT_DOWNLOADS=8
export UV_HTTP_RETRIES=10
export UV_HTTP_TIMEOUT=60

if [[ ! -x "$BIN/uv" ]]; then
  curl -fsSL https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$BIN" UV_NO_MODIFY_PATH=1 sh
fi

# SGLang 1.0 needs CUDA 13 headers/compiler. Put only the toolkit in this repo.
if [[ ! -x "$RUNTIME/cuda-13.0/bin/nvcc" ]]; then
  installer="$RUNTIME/cuda_13.0.0_580.65.06_linux.run"
  if [[ ! -s "$installer" ]]; then
    curl -fL --retry 4 --retry-delay 2 -o "$installer" \
      https://developer.download.nvidia.com/compute/cuda/13.0.0/local_installers/cuda_13.0.0_580.65.06_linux.run
  fi
  mkdir -p "$RUNTIME/cuda-tmp"
  TMPDIR="$RUNTIME/cuda-tmp" sh "$installer" --silent --toolkit \
    --toolkitpath="$RUNTIME/cuda-13.0" \
    --no-man-page --tmpdir="$RUNTIME/cuda-tmp"
  # CUDA's runfile installer creates /usr/local/cuda even with a custom path.
  # Restore its original link; this runtime always uses the project-local CUDA_HOME.
  if [[ -L /usr/local/cuda && "$(readlink /usr/local/cuda)" == "$RUNTIME/cuda-13.0/" ]]; then
    ln -sfnT /etc/alternatives/cuda /usr/local/cuda
  fi
  rm -f "$installer"
fi
rm -rf "$RUNTIME/cuda-tmp"

export CUDA_HOME="$RUNTIME/cuda-13.0"
export PATH="$CUDA_HOME/bin:$BIN:$PATH"
"$BIN/uv" python install 3.12
if [[ ! -x "$PYENV/bin/python" ]]; then
  "$BIN/uv" venv --python 3.12 --managed-python "$PYENV"
fi

"$BIN/uv" pip install --no-progress --python "$PYENV/bin/python" --prerelease=allow \
  --index-url https://mirrors.aliyun.com/pypi/simple/ 'sglang==1.0.0'
"$BIN/uv" pip install --no-progress --python "$PYENV/bin/python" \
  --index-url https://mirrors.aliyun.com/pypi/simple/ -e "$ROOT" 'openai>=1.60,<3'

export PLAYWRIGHT_BROWSERS_PATH="$RUNTIME/playwright-browsers"
export NLTK_DATA="$RUNTIME/nltk_data"
"$PYENV/bin/python" -m playwright install chromium

# Chromium needs native Ubuntu libraries. Keep the .deb downloads and extracted
# libraries inside this project; --download-only never installs system packages.
BROWSER_LIBS="$RUNTIME/browser-libs"
if [[ ! -f "$BROWSER_LIBS/usr/lib/x86_64-linux-gnu/libatk-1.0.so.0" ]]; then
  DEB_DIR="$RUNTIME/browser-debs"
  APT_STATE="$RUNTIME/browser-apt-state"
  mkdir -p "$DEB_DIR" "$APT_STATE/lists/partial"
  "$PYENV/bin/python" -m playwright install-deps --dry-run chromium \
    > "$RUNTIME/playwright-deps-dryrun.txt" 2>&1 || true
  awk '/^Missing system dependencies/{inside=1; next} inside && /^  /{sub(/^  /, ""); print; next} inside {exit}' \
    "$RUNTIME/playwright-deps-dryrun.txt" > "$RUNTIME/playwright-deps-packages.txt"
  if [[ ! -s "$RUNTIME/playwright-deps-packages.txt" ]]; then
    echo "Could not determine Chromium's native package dependencies" >&2
    exit 1
  fi
  APT_OPTIONS=(
    -o "Dir::State::lists=$APT_STATE/lists"
    -o "Dir::Cache::archives=$DEB_DIR/"
    -o "Dir::Cache::pkgcache=$APT_STATE/pkgcache.bin"
    -o "Dir::Cache::srcpkgcache=$APT_STATE/srcpkgcache.bin"
    -o "Dir::State::extended_states=$APT_STATE/extended_states"
    -o "Dir::Log::History=$APT_STATE/history.log"
    -o "Dir::Log::Terminal=$APT_STATE/terminal.log"
  )
  apt-get update "${APT_OPTIONS[@]}"
  mapfile -t BROWSER_PACKAGES < "$RUNTIME/playwright-deps-packages.txt"
  DEBIAN_FRONTEND=noninteractive apt-get --yes --download-only --no-install-recommends \
    "${APT_OPTIONS[@]}" install "${BROWSER_PACKAGES[@]}"
  mkdir -p "$BROWSER_LIBS"
  while IFS= read -r -d '' deb; do
    dpkg-deb -x "$deb" "$BROWSER_LIBS"
  done < <(find "$DEB_DIR" -name '*.deb' -type f -print0)
fi

CHROMIUM="$RUNTIME/playwright-browsers/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell"
if [[ -x "$CHROMIUM" ]] && LD_LIBRARY_PATH="$BROWSER_LIBS/usr/lib/x86_64-linux-gnu:$BROWSER_LIBS/lib/x86_64-linux-gnu:$BROWSER_LIBS/usr/lib:$BROWSER_LIBS/lib" \
    ldd "$CHROMIUM" | rg -q 'not found'; then
  echo "Chromium still has unresolved native libraries; inspect ldd output" >&2
  exit 1
fi

if [[ ! -d "$NLTK_DATA/tokenizers/punkt_tab" ]]; then
  "$PYENV/bin/python" - <<'PY'
import nltk, os
if not nltk.download("punkt_tab", download_dir=os.environ["NLTK_DATA"], quiet=True):
    raise SystemExit("could not download NLTK punkt_tab")
PY
fi

"$PYENV/bin/python" - <<'PY'
import os, subprocess, sys, sysconfig
from pathlib import Path
import torch, sglang, playwright, openai, stablewebarena
header = Path(sysconfig.get_path("include")) / "Python.h"
assert header.is_file(), f"missing Python headers: {header}"
assert torch.cuda.is_available(), "PyTorch cannot see a CUDA GPU"
nvcc = subprocess.check_output([str(Path(os.environ["CUDA_HOME"])/"bin/nvcc"), "--version"], text=True)
print("Python:", sys.version.split()[0])
print("SGLang:", getattr(sglang, "__version__", "installed"))
print("PyTorch CUDA:", torch.version.cuda)
print("GPU:", torch.cuda.get_device_name(0))
print("CUDA toolkit:", nvcc.split("release ")[-1].split(",")[0])
print("Runtime imports and headers: OK")
PY
