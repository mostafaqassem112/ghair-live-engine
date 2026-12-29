#!/usr/bin/env bash
# Make build/ ready for the director, cheapest source first:
#   1. the restored actions cache (build/ is already there)
#   2. a prebuilt GitHub Release asset for this exact fingerprint
#   3. building it here from the segments
# Pass "publish" as $1 to upload a fresh build to the release (the dry job
# does this; a streaming job never does, because uploading would add minutes
# to the outage it is trying to shorten).
set -euo pipefail

FP=$(sha256sum manifest.json seg_*.mp4 card_*.mp4 story_*.mp4 clip_*.wav | sha256sum | cut -c1-16)
TAG="build-$FP"
echo "BUILD fingerprint $TAG"

ready() {
  [ -f build/loop.mp4 ] && [ -f build/program.pcm ] && ls build/audio/reply_*.pcm >/dev/null 2>&1
}

if ready; then
  echo "BUILD READY from cache"
  exit 0
fi

if [ -n "${GH_TOKEN:-}" ] && gh release view "$TAG" >/dev/null 2>&1; then
  echo "BUILD downloading release $TAG"
  rm -rf build
  mkdir -p build/audio
  if gh release download "$TAG" --pattern 'loop.mp4' --dir build &&
     gh release download "$TAG" --pattern 'program.pcm' --dir build &&
     gh release download "$TAG" --pattern 'reply_*.pcm' --dir build/audio; then
    if ready; then
      echo "BUILD READY from release"
      exit 0
    fi
  fi
  echo "BUILD release incomplete, building from segments"
fi

python prep.py
ready || { echo "BUILD FAILED"; exit 1; }

if [ "${1:-}" = "publish" ] && [ -n "${GH_TOKEN:-}" ]; then
  echo "BUILD publishing $TAG"
  gh release create "$TAG" --title "prebuilt loop $TAG" \
     --notes "built from manifest.json and the segments; safe to delete, it is rebuilt on demand" \
     build/loop.mp4 build/program.pcm build/audio/*.pcm || echo "publish failed, continuing"
  # drop builds for older fingerprints; an empty match is not an error
  { gh api "repos/$GITHUB_REPOSITORY/releases?per_page=100" -q '.[].tag_name' 2>/dev/null |
    grep '^build-' | grep -v "^$TAG$" |
    while read -r old; do gh release delete "$old" --yes --cleanup-tag || true; done; } || true
fi

echo "BUILD DONE"
