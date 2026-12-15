#!/bin/bash
# Move a kiosk repo's rrkiosk submodule pin to a release tag and commit it.
#
# Run from anywhere inside the kiosk repo:
#   bash rrkiosk/scripts/bump.sh v1.1.0
#   bash rrkiosk/scripts/bump.sh            # lists available tags

set -e

TAG="$1"
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

if [ ! -f rrkiosk/__init__.py ]; then
    echo "ERROR: no rrkiosk submodule in $ROOT"
    exit 1
fi

if [ -n "$(git -C rrkiosk status --porcelain)" ]; then
    echo "ERROR: rrkiosk/ has local changes. Commit them in the shared repo"
    echo "(rrkiosk-client) instead, release a tag, then bump to it."
    exit 1
fi

git -C rrkiosk fetch --tags --force origin

CURRENT="$(git -C rrkiosk describe --tags --exact-match 2>/dev/null || git -C rrkiosk rev-parse --short HEAD)"

if [ -z "$TAG" ]; then
    echo "Current pin: $CURRENT"
    echo "Available releases:"
    git -C rrkiosk tag --list 'v*' --sort=-version:refname | head -15
    echo ""
    echo "Usage: bash rrkiosk/scripts/bump.sh <tag>"
    exit 0
fi

if ! git -C rrkiosk rev-parse -q --verify "refs/tags/$TAG" > /dev/null; then
    echo "ERROR: tag $TAG not found in rrkiosk-client."
    exit 1
fi

git -C rrkiosk -c advice.detachedHead=false checkout "$TAG"

echo ""
echo "rrkiosk-client: $CURRENT -> $TAG"
echo ""
awk -v tag="$TAG" '/^## /{p = ($2 == tag)} p' rrkiosk/CHANGELOG.md || true

git add rrkiosk
if git diff --cached --quiet -- rrkiosk; then
    echo "Already pinned to $TAG; nothing to commit."
    exit 0
fi
git commit -m "rrkiosk-client -> $TAG" -- rrkiosk

echo ""
echo "Committed. Release this kiosk as usual with push_release.sh."
