#!/usr/bin/env bash
# Preserve the tested merge tree. Use the PR head itself when its files match exactly.
set -euo pipefail
[[ "$GITHUB_ACTIONS" == true && "$CANDIDATE_SHA" =~ ^[0-9a-f]{40}$ ]]
[[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]]
changes=$(git status --porcelain --untracked-files=all)
if [[ -n "$changes" ]]; then
  echo "dirty=true. Expected a clean CI checkout." >&2
  exit 1
fi
tree=$(git rev-parse 'HEAD^{tree}')
candidate_tree=$(git rev-parse --verify "$CANDIDATE_SHA^{tree}")
if [[ "$tree" == "$candidate_tree" && "$CANDIDATE_SHA" != "$GITHUB_SHA" ]]; then
  git checkout --quiet --detach "$CANDIDATE_SHA"
fi
[[ "$(git rev-parse 'HEAD^{tree}')" == "$tree" ]]
echo "sha=$(git rev-parse HEAD) dirty=false tree=$tree"
echo "event=$GITHUB_SHA candidate=$CANDIDATE_SHA candidate_tree=$candidate_tree"
git version
