#!/usr/bin/env bash
set -euo pipefail

npm install --prefix "$RUNNER_TEMP/browser" playwright
export NODE_PATH="$RUNNER_TEMP/browser/node_modules"
echo "NODE_PATH=$NODE_PATH" >> "$GITHUB_ENV"

# All three suites launch Chromium headless.
options=(--only-shell)
if [[ "$RUNNER_OS" == Linux ]]; then
  options+=(--with-deps)
fi
"$NODE_PATH/.bin/playwright" install "${options[@]}" chromium
