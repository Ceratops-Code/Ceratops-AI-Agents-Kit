#!/usr/bin/env bash
set -euo pipefail

package_root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
install_root="${CODEX_HOME:-$HOME/.codex}"
pets_root="$install_root/pets"
backup_root="$install_root/pet-backups"
target="$pets_root/trixie"
stage="$pets_root/.trixie-install"
previous="$backup_root/trixie.previous"
manifest_source="$package_root/pet.json"
spritesheet_source="$package_root/spritesheet.png"

[[ -f "$manifest_source" ]] || { printf 'Missing package file: %s\n' "$manifest_source" >&2; exit 1; }
[[ -f "$spritesheet_source" ]] || { printf 'Missing package file: %s\n' "$spritesheet_source" >&2; exit 1; }
grep -Eq '"id"[[:space:]]*:[[:space:]]*"trixie"' "$manifest_source" \
  || { printf 'pet.json id must be trixie\n' >&2; exit 1; }
grep -Eq '"spriteVersionNumber"[[:space:]]*:[[:space:]]*2[[:space:]]*([,}]|$)' "$manifest_source" \
  || { printf 'pet.json spriteVersionNumber must be 2\n' >&2; exit 1; }
grep -Eq '"spritesheetPath"[[:space:]]*:[[:space:]]*"spritesheet\.png"' "$manifest_source" \
  || { printf 'pet.json spritesheetPath must be spritesheet.png\n' >&2; exit 1; }

mkdir -p "$pets_root"
mkdir -p "$backup_root"

if [[ ! -e "$target" && -d "$previous" ]]; then
  mv "$previous" "$target"
fi
rm -rf -- "$stage"

# Only rotate the recovery copy when the installed artwork or definition changes.
if [[ -f "$target/pet.json" && -f "$target/spritesheet.png" ]] &&
   cmp -s "$manifest_source" "$target/pet.json" &&
   cmp -s "$spritesheet_source" "$target/spritesheet.png"; then
  printf 'Trixie v2 is already installed at %s\n' "$target"
  exit 0
fi

installed=0
trap 'rm -rf -- "$stage"; if [[ "$installed" -eq 0 && ! -e "$target" && -d "$previous" ]]; then mv "$previous" "$target"; fi' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir "$stage"
cp "$manifest_source" "$stage/pet.json"
cp "$spritesheet_source" "$stage/spritesheet.png"

rm -rf -- "$previous"
if [[ -e "$target" ]]; then
  mv "$target" "$previous"
fi
mv "$stage" "$target"
installed=1
trap - EXIT INT TERM

printf 'Installed Trixie v2 at %s\n' "$target"
