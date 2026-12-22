#!/usr/bin/env bash
# Build-only overrides. Never change the resolved firmware profile.
set -euo pipefail
cpu=$(nproc)
mem=$(awk '/^MemAvailable:/ {print int($2/1048576)}' /proc/meminfo)
jobs=$((mem / 2))
if (( jobs > cpu )); then jobs=$cpu; fi
if (( jobs < 1 )); then jobs=1; fi
export CCACHE_MAXSIZE=2G CCACHE_DIR="$PWD/.ccache"
phase=$1
log="ax3000t-$phase.log"
start=$SECONDS

report() {
  status=$?
  echo "- $phase $((SECONDS-start))s, $jobs jobs, $cpu CPUs, $mem GiB available" >> "$GITHUB_STEP_SUMMARY"
  if (( status != 0 )); then
    tail -n 80 "$log"
    {
      echo '~~~'
      grep -iE 'error:|failed to build|make.*\*\*\*' "$log" | head -n 10 | cut -c1-300 || true
      echo '~~~'
    } >> "$GITHUB_STEP_SUMMARY"
    gzip -1 "$log"
  fi
}
trap report EXIT

case "$phase" in
  download)
    jobs=$((cpu * 2))
    if (( jobs > 8 )); then jobs=8; fi
    if ! make CONFIG_CCACHE=y download -j"$jobs" > "$log" 2>&1; then
      sleep 15
      make CONFIG_CCACHE=y download -j2 V=s >> "$log" 2>&1
    fi
    ;;
  compile)
    cache=staging_dir/host/bin/ccache
    if [[ -x "$cache" ]]; then "$cache" -z; fi
    if ! make CONFIG_CCACHE=y -j"$jobs" V=s > "$log" 2>&1; then
      echo "::warning::Parallel build failed, retrying serially"
      make CONFIG_CCACHE=y -j1 V=s >> "$log" 2>&1
    fi
    if [[ -x "$cache" ]]; then
      echo '~~~' >> "$GITHUB_STEP_SUMMARY"
      "$cache" -s | tee -a "$GITHUB_STEP_SUMMARY"
      echo '~~~' >> "$GITHUB_STEP_SUMMARY"
    fi
    ;;
  *) exit 2 ;;
esac
