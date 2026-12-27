#!/bin/bash -p
# scripts/ci-push-secrets.sh COMMIT ADDRESS "SYSTEM MACHINE" [LOCAL_SHA:REMOTE_SHA ...]: the secret scan of .githooks/pre-push, on every
# system and before the CI queue is asked. COMMIT is what is checked out, ADDRESS is what git gives the hook as $2 (with the remote's name
# in its place nothing counts as known there, and the whole history is scanned), and each pair is a ref of the push: what it gets and what
# it has there now (zeros for a new one). It scans every file version, commit, tag and file name that the push brings to ADDRESS, also one
# that a later commit removed again, and nothing of the working tree. The rules, .gitleaks.toml and scripts/ci-secrets.sh, are COMMIT's own.
# A finding, or no gitleaks, ends with 1. It keeps no record of a pass: every push is scanned.
# Nothing in it is specific to this repo. It must run with the bash 3.2 and the BSD tools of macOS: no real Mac has run it yet.
set -euo pipefail
export GIT_NO_REPLACE_OBJECTS=1   # what is pushed is scanned, not what `git replace` shows here in its place
export GIT_TERMINAL_PROMPT=0
commit=$1 address=$2 system=$3; shift 3
refuse() { echo "pre-push: refused: $1" >&2; exit 1; }
# Errors of git and curl are not shown: they can hold a URL with a login, of the remote (a partial clone gets from there what it lacks)
# or of a proxy.
real_git="$(type -P git)"   # not `command git`: when that fails in the condition of an if, bash 3.2 ends the script
git() { "$real_git" "$@" 2>/dev/null; }
unread="git could not read all that this push would publish, so no secret scan. To see why: git fsck --connectivity-only"
sha256() { if command -v sha256sum >/dev/null; then sha256sum; else shasum -a 256; fi | cut -d' ' -f1; }

# The version is the one that ci-secrets.sh pins. The checksums are those of the release's own gitleaks_8.30.1_checksums.txt; a new version needs new ones.
version="$(git show "$commit:scripts/ci-secrets.sh" | sed -n "s/^PIN = '\([0-9.]*\)'.*/\1/p")" ||
  refuse "git finds no scripts/ci-secrets.sh in this commit, so no secret scan"
case "$version $system" in
  "8.30.1 Darwin arm64") build=darwin_arm64 sum=b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5 ;;
  "8.30.1 Darwin x86_64") build=darwin_x64 sum=dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709 ;;
  "8.30.1 Linux x86_64") build=linux_x64 sum=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb ;;
  "8.30.1 Linux aarch64") build=linux_arm64 sum=e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080 ;;
  *) refuse "the secret scan needs gitleaks $version, and no build of it is pinned here for $system; push from another machine" ;;
esac
tmp="$(mktemp -d "${TMPDIR:-/tmp}/ci-push.XXXXXX")"
asked=""
stop_asking() { [ -z "$asked" ] || { pkill -P "$asked"; kill "$asked"; } 2>/dev/null || :; }   # git's own child would go on waiting
trap 'stop_asking; rm -rf "$tmp"' EXIT

# Only the other side knows what it has: refs/remotes/ here can be of another address, or old. The answer comes while gitleaks is unpacked.
# git rewrites an address by url.*.insteadOf. When it would do so once more, it would ask another one than the push goes to: then nothing counts
# as known there.
: >"$tmp/answer"
if [ "$(git ls-remote --get-url -- "$address")" = "$address" ]; then
  (trap - INT; exec "$real_git" ls-remote -- "$address" >"$tmp/answer" 2>/dev/null </dev/null) &   # else bash lets it ignore Ctrl-C
  asked=$!
fi

# Only this build is used, never a gitleaks that is installed. The archive is kept in the CI's cache and checked every time.
cache="${CI_CACHE:-$HOME/.cache/repo-ci}"
archive="gitleaks_${version}_$build.tar.gz"
url="https://github.com/gitleaks/gitleaks/releases/download/v$version/$archive"
cp "$cache/$archive" "$tmp/gz" 2>/dev/null || : >"$tmp/gz"
if [ "$(sha256 <"$tmp/gz")" != "$sum" ]; then
  echo "pre-push: getting gitleaks $version for the secret scan" >&2
  curl -fsSL --retry 2 --connect-timeout 20 --max-time 180 "$url" -o "$tmp/gz" 2>/dev/null ||
    { echo "pre-push: curl ended with $?" >&2; : >"$tmp/gz"; }
  [ "$(sha256 <"$tmp/gz")" = "$sum" ] ||
    refuse "no gitleaks $version with the right checksum, so no secret scan. Install it: mkdir -p '$cache' && curl -fL $url -o '$cache/$archive'"
  mkdir -p "$cache" && cp "$tmp/gz" "$cache/$archive.$$" && mv -f "$cache/$archive.$$" "$cache/$archive"
fi
mkdir "$tmp/bin" "$tmp/files"
tar -xzf "$tmp/gz" -C "$tmp/bin"

if [ -n "$asked" ]; then
  limit=30 tenths=0   # seconds
  while kill -0 "$asked" 2>/dev/null && [ "$tenths" -lt $((limit * 10)) ]; do sleep 0.1; tenths=$((tenths + 1)); done
  stop_asking
  wait "$asked" 2>/dev/null || refuse "git could not ask the other side what it has already, so no secret scan. To see why: git ls-remote, with the address that you push to"
  asked=""
fi
# Left out is what the other side has, by its answer and by the refs of this push. Of that only what is here too can be named to git.
{ cut -f1 "$tmp/answer"; for pair; do printf '%s\n' "${pair##*:}"; done; } |
  GIT_NO_LAZY_FETCH=1 git cat-file --batch-check='%(objecttype) %(objectname)' |
  sed -nE 's/^(commit|tag) ([0-9a-f]{40,64})$/^\2/p' >"$tmp/known" || refuse "$unread"
{ printf '%s\n' "$commit"; for pair; do printf '%s\n' "${pair%%:*}"; done; cat "$tmp/known"; } >"$tmp/revs"
fetch_first() {   # with nothing of the other side here, all of the history is looked at, also what is public there already
  [ -s "$tmp/known" ] ||
    echo "pre-push: what the other side has already is not known here, so the whole history was scanned. First run: git fetch REMOTE (or the address that you push to), and push again" >&2
}

# rev-list cuts a name at a line break. So a name with a control character is refused where a commit brings new content under it: other
# content than any parent has there. What a merge only takes over, a change of the mode and a deletion go through.
# --raw -z gives two entries for each file, `:MODES IDS STATUS` with a colon, a mode and an id for each parent, and then the name.
git rev-list --stdin <"$tmp/revs" |
  git diff-tree --stdin -r -z --root -c --raw --no-abbrev --no-renames --no-commit-id |
  LC_ALL=C tr '\000\n' '\n\001' >"$tmp/raw" || refuse "$unread"
odd="$(LC_ALL=C awk 'NR % 2 { parents = index($0, " ") - 7; new = $(2 * parents + 2); changed = new !~ /^0+$/
      for (i = parents + 2; i < 2 * parents + 2; i++) if ($i == new) changed = 0 }
    NR % 2 == 0 && changed && /[\001-\037\177]/ { print "odd" }' "$tmp/raw")" || refuse "$unread"
[ -z "$odd" ] || { fetch_first; refuse "a commit of this push has a file whose name holds a line break or another control character; it has to be renamed in that commit"; }
git rev-list --objects --stdin <"$tmp/revs" |
  git cat-file --batch-check='%(objecttype) %(objectname) %(rest)' >"$tmp/objects" || refuse "$unread"
# rev-list names each file version once, but a renamed file counts under each of its names (.env, or a suffix that a rule asks for). So the
# names that the commits gave to these versions are added.
LC_ALL=C awk 'FNR == 1 { file++ }
    file == 1 { if ($1 == "blob") new[$2] = 1; if ($1 != "tree" && !seen[$0]++) print; next }
    FNR % 2 { id = $(2 * (index($0, " ") - 7) + 2); next }
    id in new && !/[\001-\037\177]/ && !seen["blob " id " " $0]++ { print "blob " id " " $0 }' "$tmp/objects" "$tmp/raw" >"$tmp/new" || refuse "$unread"
# Each goes to NUMBER/ID/PATH: a rule that asks for a name gets it, and no two are in each other's way. A commit and a tag go there whole: the
# names in them and the text of a merged tag are published too. Line numbers are those of git cat-file -p. Only the IDs at their top are left
# out, which git itself wrote and checks: with the word sourcegraph near, gitleaks takes any 40 hex digits for a token.
: >"$tmp/list"
number=0
while read -r type id path; do
  number=$((number + 1))
  case "$type" in blob) ;; commit | tag) path="$type ${id:0:12}" ;; *) refuse "$unread" ;; esac
  file="$number/$id/$path"
  mkdir -p "$tmp/files/${file%/*}"
  if [ "$type" = blob ]; then git cat-file blob "$id"
  else git cat-file "$type" "$id" | LC_ALL=C sed -E '1,/^(author|type) /s/^(tree|parent|object) [0-9a-f]+$/\1/'
  fi >"$tmp/files/$file" || refuse "$unread"
  printf '%s\n' "$file" >>"$tmp/list"
done <"$tmp/new"
[ -s "$tmp/list" ] || exit 0   # the other side has all of it already
file="0/$commit/file names of this push"   # not of the files that it only takes away
mkdir -p "$tmp/files/0/$commit"
LC_ALL=C awk 'NR % 2 { gone = $(2 * (index($0, " ") - 7) + 2) ~ /^0+$/; next } !gone && !seen[$0]++' "$tmp/raw" >"$tmp/files/$file" || refuse "$unread"
printf '%s\n' "$file" >>"$tmp/list"

# ci-secrets.sh finds its files and .gitleaks.toml where a repo has them: in the folder above scripts/.
mkdir "$tmp/files/scripts"
git show "$commit:scripts/ci-secrets.sh" >"$tmp/files/scripts/ci-secrets.sh" || refuse "git finds no scripts/ci-secrets.sh in this commit, so no secret scan"
config="$(git ls-tree --full-tree "$commit" .gitleaks.toml)" || refuse "$unread"
case "$config" in
  "") ;;
  100???" blob "*)
    git show "$commit:.gitleaks.toml" >"$tmp/files/.gitleaks.toml" || refuse "$unread"
    echo .gitleaks.toml >>"$tmp/list" ;;
  *) refuse ".gitleaks.toml has to be a plain file in this commit, and no link, so no secret scan" ;;   # git would show a link's target as text
esac
cd "$tmp/files"
PATH="$tmp/bin:$PATH" CI_FILE_LIST="$tmp/list" /bin/bash -p scripts/ci-secrets.sh 2>&1 |
  sed -E -e '/^(Finding|Secret):/d' -e 's#([^ ]*/)?[0-9a-f]{40,64}/##' >&2 ||
  {
    fetch_first
    refuse "the secret scan failed on what this push would publish (file and line above, the value never). A secret that is in a commit has to leave the history of the branch, and has to be replaced if it was real"
  }
