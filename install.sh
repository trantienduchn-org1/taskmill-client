#!/usr/bin/env bash
set -euo pipefail

command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="${HOME}/.local/bin:${PATH}"

uv tool install "git+https://github.com/trantienduchn-org1/taskmill-client@${TASKMILL_CLIENT_VERSION:-v0.8.0}"
