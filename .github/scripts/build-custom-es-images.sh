#!/usr/bin/env bash
# Build on-demand test images through the same configured registry mirrors as other CI images.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export MIGRATIONS_REPO_ROOT_DIR="${MIGRATIONS_REPO_ROOT_DIR:-$(cd "$script_dir/../.." && pwd)}"
cd "$MIGRATIONS_REPO_ROOT_DIR"
export KUBE_CONTEXT="${KUBE_CONTEXT:-custom-es-tests}"
source buildImages/backends/dockerHostedBuildkit.sh
setup_build_backend
exec ./gradlew "-Pbuilder=builder-${KUBE_CONTEXT//[^a-zA-Z0-9_-]/-}" "$@"
