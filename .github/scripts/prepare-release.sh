#!/usr/bin/env bash
set -euo pipefail

source_dir=${1:?artifact directory required}
dest=${2:?empty destination required}
[[ ! -e "$dest" ]] || { echo 'Destination must not exist' >&2; exit 1; }
zips=()
while IFS= read -r -d '' zip; do zips+=("$zip"); done < <(find "$source_dir" -type f -name '*.zip' -print0)
[[ ${#zips[@]} == 4 ]] || { echo "Expected four ZIPs, found ${#zips[@]}" >&2; exit 1; }
platforms=' '
version=''
for zip in "${zips[@]}"; do
  name=$(basename "$zip")
  [[ "$name" =~ ^CarrierSelector-v([0-9]+\.[0-9]+\.[0-9]+)-(Linux-x64|Windows-x64|macOS-Apple-Silicon|macOS-Intel)\.zip$ ]] || {
    echo "Unexpected ZIP name: $name" >&2; exit 1;
  }
  current=${BASH_REMATCH[1]}
  platform=${BASH_REMATCH[2]}
  [[ -z "$version" || "$version" == "$current" ]] || { echo 'Mixed versions' >&2; exit 1; }
  [[ "$platforms" != *" $platform "* ]] || { echo "Duplicate platform: $platform" >&2; exit 1; }
  version=$current
  platforms+="$platform "
done
[[ -z ${RELEASE_TAG:-} || "$RELEASE_TAG" == "v$version" ]] || { echo 'Tag/asset version mismatch' >&2; exit 1; }
mkdir -p "$dest"
for zip in "${zips[@]}"; do cp -- "$zip" "$dest/$(basename "$zip")"; done
(
  cd "$dest"
  LC_ALL=C sha256sum -- *.zip > SHA256SUMS.txt
  [[ $(wc -l < SHA256SUMS.txt) == 4 ]]
  if grep -vE '^[0-9a-f]{64}  CarrierSelector-v[0-9]+\.[0-9]+\.[0-9]+-[A-Za-z0-9-]+\.zip$' SHA256SUMS.txt; then
    echo 'Invalid manifest entry' >&2; exit 1
  fi
  sha256sum -c SHA256SUMS.txt
)
if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
  {
    echo '## Verified user archives'
    echo "Commit: $GITHUB_SHA; run: $GITHUB_RUN_ID; attempt: $GITHUB_RUN_ATTEMPT"
    echo '```text'
    wc -c "$dest"/*.zip
    cat "$dest/SHA256SUMS.txt"
    echo '```'
  } >> "$GITHUB_STEP_SUMMARY"
fi
