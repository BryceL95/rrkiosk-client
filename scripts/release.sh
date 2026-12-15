#!/bin/bash
# Release rrkiosk-client: run the tests, set __version__, add a CHANGELOG
# entry, commit, tag vX.Y.Z and push.
#
#   bash scripts/release.sh
#
# Versions: MAJOR = breaks kiosk code (renamed function, changed configure()
# signature); MINOR = new feature; PATCH = fix.

set -e

cd "$(dirname "$0")/.."

if [ "$(git rev-parse --abbrev-ref HEAD)" != "main" ]; then
    echo "ERROR: release from the main branch."
    exit 1
fi

if [ -n "$(git status --porcelain)" ]; then
    echo "ERROR: commit or stash your changes first."
    git status --short
    exit 1
fi

git pull --ff-only origin main

PYTHON="${PYTHON:-python3}"
command -v "$PYTHON" > /dev/null || PYTHON=python

echo "Running tests..."
"$PYTHON" tests/test_rrkiosk.py

CURRENT="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' __init__.py)"
echo ""
echo "Current version: $CURRENT"
echo "Changes since v$CURRENT:"
git log --oneline "v$CURRENT..HEAD" 2>/dev/null || git log --oneline -10
echo ""

read -rp "New version (e.g. 1.1.0): " VERSION
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "ERROR: version must look like 1.2.3"
    exit 1
fi
if git rev-parse -q --verify "refs/tags/v$VERSION" > /dev/null; then
    echo "ERROR: tag v$VERSION already exists."
    exit 1
fi

echo "Changelog notes, one per line. Empty line to finish:"
NOTES=""
while IFS= read -r NOTE && [ -n "$NOTE" ]; do
    NOTES="$NOTES- $NOTE"$'\n'
done
if [ -z "$NOTES" ]; then
    echo "ERROR: add at least one changelog note."
    exit 1
fi

sed -i "s/^__version__ = \".*\"/__version__ = \"$VERSION\"/" __init__.py

{
    head -n 2 CHANGELOG.md
    echo "## v$VERSION ($(date +%Y-%m-%d))"
    printf "%s" "$NOTES"
    echo ""
    tail -n +3 CHANGELOG.md
} > CHANGELOG.md.tmp
mv CHANGELOG.md.tmp CHANGELOG.md

git add __init__.py CHANGELOG.md
git commit -m "Release v$VERSION"
git tag -a "v$VERSION" -m "rrkiosk-client v$VERSION"
git push origin main
git push origin "v$VERSION"

echo ""
echo "Released v$VERSION. In each kiosk repo that should use it:"
echo "  bash rrkiosk/scripts/bump.sh v$VERSION"
