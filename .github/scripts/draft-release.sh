#!/usr/bin/env bash
set -euo pipefail

dist=$(cd "${1:?dist required}" && pwd -P)
verify=${2:?new verification directory required}
tag=${RELEASE_TAG:?tag required}
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo 'Expected vMAJOR.MINOR.PATCH tag' >&2; exit 1; }
[[ $(git rev-parse HEAD) == "$RELEASE_SHA" ]]
# The API resolves lightweight and annotated tags to the actual commit.
[[ $(gh api "repos/$GH_REPO/commits/$tag" --jq .sha) == "$RELEASE_SHA" ]] || {
  echo 'Remote tag no longer points at the tested commit' >&2; exit 1;
}
notes="release-notes/$tag.md"
[[ -f "$notes" ]]
[[ ! -e "$verify" ]]
(cd "$dist" && sha256sum -c SHA256SUMS.txt)

# Listing errors abort; an authentication/network failure is never a missing release.
existing=$(gh api --paginate "repos/$GH_REPO/releases" --jq ".[] | select(.tag_name == \"$tag\") | .draft")
if [[ -n "$existing" ]]; then
  [[ "$existing" == true ]] || { echo 'Refusing to change a published release' >&2; exit 1; }
else
  gh release create "$tag" --verify-tag --draft --title "CarrierSelector ${tag#v}" --notes-file "$notes"
fi
gh release upload "$tag" "$dist"/*.zip "$dist/SHA256SUMS.txt" --clobber
mkdir "$verify"
gh release download "$tag" --dir "$verify"
expected=()
actual=()
while IFS= read -r name; do expected+=("$name"); done < <(find "$dist" -maxdepth 1 -type f -exec basename {} \; | LC_ALL=C sort)
while IFS= read -r name; do actual+=("$name"); done < <(find "$verify" -maxdepth 1 -type f -exec basename {} \; | LC_ALL=C sort)
[[ ${#expected[@]} == 5 && "${expected[*]}" == "${actual[*]}" ]] || {
  echo 'Draft has unexpected or missing assets' >&2; exit 1;
}
for name in "${expected[@]}"; do cmp -- "$dist/$name" "$verify/$name"; done
(cd "$verify" && sha256sum -c SHA256SUMS.txt)
[[ $(gh release view "$tag" --json isDraft --jq .isDraft) == true ]]
echo 'Draft assets downloaded and verified; publication remains manual.' >> "$GITHUB_STEP_SUMMARY"
