#!/usr/bin/env bash
# Ubuntu 24.04 / CI 用的前端可见改动对照入口。
# 用法与 visual_case.py 相同，例如：
#   bash tools/frontend-visual/run_case_linux.sh \
#     --before /data/frontend-bundles/homepage/old \
#     --after /data/frontend-bundles/homepage/new \
#     --case homepage-title --title "首页主标题"
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

export PYTHONIOENCODING="${PYTHONIOENCODING:-utf-8}"
export LANG="${LANG:-C.UTF-8}"
export LC_ALL="${LC_ALL:-C.UTF-8}"

if [[ -z "${PLAYWRIGHT_MODULE:-}" ]]; then
  local_module="$ROOT/tools/frontend-visual/.playwright/node_modules/playwright"
  if [[ -d "$local_module" ]]; then
    export PLAYWRIGHT_MODULE="$local_module"
  fi
fi

if [[ -z "${PLAYWRIGHT_BROWSERS_PATH:-}" ]]; then
  local_browsers="$ROOT/tools/frontend-visual/.playwright-browsers"
  if [[ -d "$local_browsers" ]]; then
    export PLAYWRIGHT_BROWSERS_PATH="$local_browsers"
  fi
fi

if [[ -z "${BROWSER_PATH:-}" ]]; then
  for candidate in /usr/bin/chromium /usr/bin/chromium-browser /usr/bin/google-chrome /usr/bin/google-chrome-stable /snap/bin/chromium; do
    if [[ -x "$candidate" ]]; then
      export BROWSER_PATH="$candidate"
      break
    fi
  done
fi

exec python3 tools/frontend-visual/visual_case.py "$@"
