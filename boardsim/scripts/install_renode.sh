#!/usr/bin/env bash
# Install the Renode portable (dotnet) release into /opt/renode (idempotent).
#
# Usage: scripts/install_renode.sh [TARBALL_PATH_OR_URL] [PREFIX]
#   default source: GitHub release renode-1.15.3.linux-portable-dotnet.tar.gz
#   default prefix: /opt/renode  (a symlink /usr/local/bin/renode is created if writable)
set -euo pipefail

VERSION="1.15.3"
SRC="${1:-https://github.com/renode/renode/releases/download/v${VERSION}/renode-${VERSION}.linux-portable-dotnet.tar.gz}"
PREFIX="${2:-/opt/renode}"

if [ -x "$PREFIX/renode" ] && "$PREFIX/renode" --version 2>/dev/null | grep -q "$VERSION"; then
    echo "Renode $VERSION already installed in $PREFIX"
    exit 0
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

if [ -f "$SRC" ]; then
    TARBALL="$SRC"
else
    echo "Downloading $SRC"
    curl -fL --retry 3 -o "$WORK/renode.tar.gz" "$SRC"
    TARBALL="$WORK/renode.tar.gz"
fi

mkdir -p "$WORK/x"
tar -xzf "$TARBALL" -C "$WORK/x"
TOP="$(find "$WORK/x" -mindepth 1 -maxdepth 1 -type d | head -n1)"
rm -rf "$PREFIX"
mkdir -p "$(dirname "$PREFIX")"
mv "$TOP" "$PREFIX"

# Python deps for renode-test (Robot Framework); best effort.
if [ -f "$PREFIX/tests/requirements.txt" ] && command -v pip >/dev/null 2>&1; then
    pip install -q -r "$PREFIX/tests/requirements.txt" || echo "warning: could not install renode-test requirements"
fi

if [ -w /usr/local/bin ]; then
    ln -sf "$PREFIX/renode" /usr/local/bin/renode
    [ -x "$PREFIX/renode-test" ] && ln -sf "$PREFIX/renode-test" /usr/local/bin/renode-test
fi
"$PREFIX/renode" --version || true
echo "Renode installed in $PREFIX"
