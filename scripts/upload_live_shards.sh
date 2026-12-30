#!/usr/bin/env bash
# Upload flushed ais_*.parquet + status.json to Release $LIVE_RELEASE
# in the private repo named by LIVE_REPO.
# Safe to call more than once (gh --clobber). Does not print secrets.
#
# LIVE_REPO and GH_TOKEN must be set explicitly. This script never falls
# back to GITHUB_REPOSITORY or GITHUB_TOKEN. Every gh release call passes
# -R "$LIVE_REPO". Before any upload, the GitHub API must report that
# LIVE_REPO is private.
#
# Each call copies into its own mktemp directory. Two overlapping uploads
# (the background loop and the always() step) must not cp onto one path in
# the working directory: gh would then publish a truncated parquet, or two
# --clobber uploads would share one half-written file. A copy that is not a
# complete parquet (PAR1 header and footer) is skipped, not uploaded.
#
# Each run's shard is live-<shard-id>-ais_YYYY-MM-DD.parquet. The shard id
# is in the local filename (ais_YYYY-MM-DD_<id>.parquet) so two overlapping
# runs cannot replace each other's release asset. Re-uploading one run
# replaces that run's asset with the rows accumulated so far.
# UPLOAD_DRY_RUN=1 prints the asset names and does not call gh.
# --preflight checks LIVE_REPO, GH_TOKEN, private visibility, then proves
# write access by uploading the fixed probe asset preflight.txt.
set -euo pipefail

LIVE_RELEASE="${LIVE_RELEASE:-aisstream-live}"
SRC_DIR="${1:-data/processed/ais_live}"
STATUS_SRC="${2:-docs/data/aisstream_status.json}"
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
DRY="${UPLOAD_DRY_RUN:-}"
PREFLIGHT=0
if [ "${1:-}" = "--preflight" ]; then
  PREFLIGHT=1
fi
NOTES="Rolling aisstream.io live shards (vessels of interest only: SoCal bbox + MMSI allowlist).
Consumed by private mikelee1991-del/FishScraper ingest.
Do not edit by hand."

refuse() {
  echo "$1" >&2
  exit 1
}

# Name only the missing setting. Check LIVE_REPO before the token so a
# missing repo is not reported as a token problem.
if [ -z "${LIVE_REPO:-}" ]; then
  refuse "LIVE_REPO is empty"
fi

# Dry-run never calls gh, so it does not need a token. Every real upload
# and the preflight require GH_TOKEN and ignore GITHUB_TOKEN.
if [ -z "$DRY" ] || [ "$PREFLIGHT" -eq 1 ]; then
  if [ -z "${GH_TOKEN:-}" ]; then
    refuse "GH_TOKEN is empty"
  fi
fi

if [ -n "${GITHUB_REPOSITORY:-}" ]; then
  live_lc=$(printf '%s' "$LIVE_REPO" | tr '[:upper:]' '[:lower:]')
  this_lc=$(printf '%s' "$GITHUB_REPOSITORY" | tr '[:upper:]' '[:lower:]')
  if [ "$live_lc" = "$this_lc" ]; then
    refuse "LIVE_REPO must not be this repository"
  fi
fi

# gh uses GITHUB_TOKEN when GH_TOKEN is unset. Drop the built-in token so
# a missing upload token cannot silently authenticate as this public repo.
unset GITHUB_TOKEN || true

require_gh() {
  if ! command -v gh >/dev/null 2>&1; then
    refuse "gh CLI is required to upload shards"
  fi
}

# Confirm through the API that LIVE_REPO is private. Require private=true
# AND visibility exactly "private". Public, contradictory, missing, or
# unreadable visibility all refuse. Do not print the API body.
require_private_target() {
  require_gh
  local repo_json visibility
  if ! repo_json=$(gh api "repos/${LIVE_REPO}" 2>/dev/null); then
    refuse "cannot read visibility of LIVE_REPO"
  fi
  if ! visibility=$(printf '%s' "$repo_json" | python3 -c '
import sys
import traceback
from pathlib import Path

def _fail(exc):
    extracted = traceback.extract_tb(exc.__traceback__)
    loc = "unknown:0"
    if extracted:
        frame = extracted[-1]
        loc = f"{Path(frame.filename).name}:{frame.lineno}"
    print(f"uncaught {type(exc).__name__} at {loc}", file=sys.stderr)
    raise SystemExit(1)

try:
    import json
    try:
        data = json.load(sys.stdin)
    except Exception:
        raise SystemExit(2)
    private = data.get("private")
    vis = data.get("visibility")
    if private is True and vis == "private":
        print("private")
    elif private is False or vis == "public":
        print("public")
    else:
        print("unknown")
except SystemExit:
    raise
except Exception as exc:
    _fail(exc)
'); then
    refuse "cannot read visibility of LIVE_REPO"
  fi
  if [ "$visibility" = "public" ]; then
    refuse "LIVE_REPO is public"
  fi
  if [ "$visibility" != "private" ]; then
    refuse "LIVE_REPO is not private"
  fi
}

ensure_live_release() {
  if ! gh_release release view "$LIVE_RELEASE" >/dev/null 2>&1; then
    gh_release release create "$LIVE_RELEASE" \
      --title "aisstream live shards" \
      --notes "$NOTES"
  fi
}

# Harmless write probe. Fixed name so overlapping runs clobber one asset
# instead of filling the 1,000-asset release cap. Never matches
# live-*.parquet or status.json. Does not delete any other asset.
prove_release_write() {
  local probe_dir probe attempt
  probe_dir=$(mktemp -d)
  probe="$probe_dir/preflight.txt"
  printf 'aisstream-live upload preflight\n' > "$probe"
  attempt=1
  while [ "$attempt" -le 4 ]; do
    if gh_release release upload "$LIVE_RELEASE" "$probe" --clobber >/dev/null 2>&1; then
      rm -rf "$probe_dir"
      return 0
    fi
    # Overlapping preflights can race on the same --clobber name.
    sleep 0.3
    attempt=$((attempt + 1))
  done
  rm -rf "$probe_dir"
  refuse "preflight write probe failed"
}

gh_release() {
  gh -R "$LIVE_REPO" "$@"
}

if [ "$PREFLIGHT" -eq 1 ]; then
  require_private_target
  ensure_live_release
  prove_release_write
  echo "preflight ok"
  exit 0
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

safe_python() {
  local code="$1"
  shift
  PYTHONPATH="$SCRIPT_DIR" python3 -c '
import sys
import traceback
from pathlib import Path

def _fail(exc):
    extracted = traceback.extract_tb(exc.__traceback__)
    loc = "unknown:0"
    if extracted:
        frame = extracted[-1]
        loc = f"{Path(frame.filename).name}:{frame.lineno}"
    print(f"uncaught {type(exc).__name__} at {loc}", file=sys.stderr)
    raise SystemExit(1)

code = sys.argv[1]
sys.argv = [sys.argv[0]] + sys.argv[2:]
try:
    exec(code, {"__name__": "__main__"})
except SystemExit:
    raise
except Exception as exc:
    _fail(exc)
' "$code" "$@"
}

asset_name() {
  safe_python '
import os, sys
import collect_aisstream as c
print(c.release_asset_name(sys.argv[1], os.environ.get("GITHUB_RUN_ID")))
' "$1"
}

complete_parquet() {
  safe_python '
import sys
import collect_aisstream as c
sys.exit(0 if c.file_is_complete_parquet(sys.argv[1]) else 1)
' "$1"
}

if [ -z "$DRY" ]; then
  require_private_target
  ensure_live_release
fi

shopt -s nullglob
uploaded=0
complete_shards=0
for f in "$SRC_DIR"/ais_*.parquet; do
  base=$(basename "$f")
  case "$base" in
    .*) continue ;;
  esac
  dest=$(asset_name "$base")
  copy="$WORK/$dest"
  cp "$f" "$copy"
  if ! complete_parquet "$copy"; then
    echo "skip partial $base" >&2
    rm -f "$copy"
    continue
  fi
  complete_shards=$((complete_shards + 1))
  if [ -n "$DRY" ]; then
    echo "dry-run $dest"
    uploaded=$((uploaded + 1))
    continue
  fi
  gh_release release upload "$LIVE_RELEASE" "$copy" --clobber
  echo "uploaded $dest"
  uploaded=$((uploaded + 1))
done

if [ -f "$STATUS_SRC" ]; then
  status_copy="$WORK/status.json"
  cp "$STATUS_SRC" "$status_copy"
  if ! safe_python 'import json,sys; json.load(open(sys.argv[1]))' "$status_copy"; then
    echo "skip partial status.json" >&2
  elif [ -n "$DRY" ]; then
    echo "dry-run status.json"
  else
    gh_release release upload "$LIVE_RELEASE" "$status_copy" --clobber
    echo "uploaded status.json"
  fi
fi

echo "upload_live_shards done files=${uploaded}"

# Complete shards that never reached the private release must fail the
# caller. Background attempts may retry; the final workflow step must not
# treat a missed upload as success.
if [ -z "$DRY" ] && [ "$complete_shards" -gt 0 ] && [ "$uploaded" -lt "$complete_shards" ]; then
  refuse "complete shards did not reach the private release"
fi
