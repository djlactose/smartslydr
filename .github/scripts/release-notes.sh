#!/usr/bin/env bash
# Write the text for a release page from the notes in this repository.
#
#   release-notes.sh beta|stable OUTPUT_FILE
#
# Reads release-notes/beta.md or release-notes/stable.md and copies it to
# OUTPUT_FILE. Exits 1, before anything is published, when the file is
# missing, holds no text, or still holds what an earlier release of the
# same kind went out with. Beta numbers are only known while the release
# runs, so the file is compared with earlier tags instead of naming a
# version.
set -euo pipefail

channel=${1:-}
output=${2:-}
case "$channel" in
  beta | stable) ;;
  *) echo "usage: $0 beta|stable OUTPUT_FILE" >&2; exit 2 ;;
esac
[ -n "$output" ] || { echo "usage: $0 beta|stable OUTPUT_FILE" >&2; exit 2; }

file="release-notes/${channel}.md"

fail() {
  echo "::error file=${file}::$1 Nothing was published. Write what changed in ${file} and push again."
  exit 1
}

# Only the words count: a new blank line, extra spaces or a hidden comment
# must not make old notes look new.
words() {
  perl -0777 -pe 's/<!--.*?-->//gs; s/\s+/ /g; s/^ | $//g'
}

[ -f "$file" ] || fail "There are no release notes for this ${channel} release."
new=$(words < "$file")
[ -n "$new" ] || fail "The release notes for this ${channel} release are empty."

while read -r tag; do
  case "$tag" in
    *-beta.*) [ "$channel" = beta ] || continue ;;
    *) [ "$channel" = stable ] || continue ;;
  esac
  git cat-file -e "${tag}:${file}" 2>/dev/null || continue
  if [ "$(git show "${tag}:${file}" | words)" = "$new" ]; then
    fail "These release notes were already used for ${tag}."
  fi
done < <(git tag -l 'v*')

cp "$file" "$output"
echo "Release notes for this ${channel} release:"
cat "$output"
