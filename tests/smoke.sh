#!/usr/bin/env bash
#
# Smoke test for reposync-snapshot, using mocked dnf / createrepo_c / flock / getent.
#
#   tests/smoke.sh                  # test ../reposync-snapshot
#   SCRIPT=/path/to/it tests/smoke.sh
#   KEEP_LAB=1 tests/smoke.sh       # leave the scratch tree behind for inspection
#
# Needs GNU coreutils (stat -c, du -sb).  Covers everything that does not require a
# real dnf: sequencing, seeding and hardlink dedup, --delete isolation between
# snapshots, idempotency, the failure/retry/interrupted paths, --force, pruning,
# --snapshot-root, per-repo locking, group ownership, repo id uniqueness and argument
# validation.
#
# NOT covered -- needs a real dnf on Linux, see README "Known limitations":
#   * whether reposync rewrites a same-named package through its existing inode
# The mock flock is a no-op, so lock contention here only checks the error path;
# real flock semantics were verified separately with an fcntl-based shim.
# check_hardlinkable's refusal path is likewise unexercised: tripping
# fs.protected_hardlinks needs a seed owned by another user, which an unprivileged
# test cannot stage.  Only its success path runs here.
#
# GROUP is forced to one the test user is actually in, so the ownership checks can run
# unprivileged on any host.  $GROUP2, when the user belongs to a second group, is used
# to stage a mismatched seed.

set -uo pipefail

SCRIPT=${SCRIPT:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)/reposync-snapshot}
[[ -x $SCRIPT ]] || { echo "not executable: $SCRIPT" >&2; exit 1; }
# cd/pwd so $LAB matches the normalised paths the script reports back ($TMPDIR on
# macOS has a trailing slash, which would otherwise show up as '//' in comparisons).
LAB=$(cd -- "$(mktemp -d "${TMPDIR:-/tmp}/rs-lab.XXXXXX")" && pwd)
BIN=$LAB/bin
ROOT=$LAB/root
REPO=sdr-sle-15-sp6-module-basesystem
PASS=0; FAIL=0

# The script's default group almost certainly does not exist here.
export GROUP=${GROUP:-$(id -gn)}
GROUP2=$(for g in $(id -nG); do [[ $g != "$GROUP" ]] && { echo "$g"; break; }; done)

# Match the script's own umask, so snapshot fixtures this file builds by hand (the
# crashed run in section 8) look like ones a real run left behind.  Without this they
# are 0755/0644, and the first sync that tries to seed from one is refused -- which is
# correct behaviour, but it would be testing the fixture rather than the script.
umask 0002

mkdir -p "$BIN" "$ROOT/dnf/repos.d" "$ROOT/dnf/vars"
cat >"$ROOT/dnf/dnf.conf" <<EOF
[main]
cachedir=$ROOT/dnf/cache
reposdir=$ROOT/dnf/repos.d
EOF
cat >"$ROOT/dnf/repos.d/sdr.repo" <<EOF
[$REPO]
name=basesystem
baseurl=https://example.invalid/basesystem

[sdr-sle-15-sp6-module-desktop-applications]
name=desktop
baseurl=https://example.invalid/desktop
EOF

#--- mocks --------------------------------------------------------------------

cat >"$BIN/flock" <<'EOF'
#!/usr/bin/env bash
[[ -n ${MOCK_FLOCK_BUSY:-} ]] && exit 1
exit 0
EOF

cat >"$BIN/dnf" <<'EOF'
#!/usr/bin/env bash
# Mock reposync: materialise $MOCK_PKGS under --download-path, honour --delete,
# and write upstream repodata when --download-metadata is passed.
[[ $1 == --version ]] && { echo "4.14.0 (mock)"; exit 0; }
dl= ; meta=0 ; del=0
for a in "$@"; do
  case $a in
    --download-path=*)  dl=${a#*=} ;;
    --download-metadata) meta=1 ;;
    --delete)           del=1 ;;
  esac
done
[[ -n $dl ]] || { echo "mock dnf: no --download-path" >&2; exit 64; }
rc=${MOCK_DNF_RC:-0}
if (( rc != 0 )); then
  echo "Curl error (28): Timeout was reached for https://example.invalid/repomd.xml" >&2
  exit "$rc"
fi
mkdir -p "$dl/Packages"
want=${MOCK_PKGS:-foo-1.0-1.x86_64.rpm bar-2.0-1.noarch.rpm}
for p in $want; do
  [[ -f $dl/Packages/$p ]] || { echo "[MOCK] downloading $p"; echo "rpmdata:$p" >"$dl/Packages/$p"; }
done
if (( del )); then
  for f in "$dl"/Packages/*.rpm; do
    b=${f##*/}
    case " $want " in *" $b "*) ;; *) echo "[MOCK] deleting $b"; rm -f -- "$f" ;; esac
  done
fi
if (( meta )); then
  mkdir -p "$dl/repodata"
  printf '<repomd><revision>%s</revision></repomd>\n' "${MOCK_REV:-1700000000}" \
    >"$dl/repodata/repomd.xml"
  : >"$dl/repodata/primary.xml.gz"
fi
exit 0
EOF

cat >"$BIN/getent" <<'EOF'
#!/usr/bin/env bash
# Only 'group NAME' is ever asked for.  Answering from id -nG keeps this mock from
# disagreeing with the membership check the script makes right after it, and means
# it needs no knowledge of the host's group database (macOS has no getent at all).
[[ $1 == group ]] || exit 2
for g in $(id -nG); do [[ $g == "$2" ]] && { printf '%s:x:0:\n' "$2"; exit 0; }; done
exit 2
EOF

cat >"$BIN/createrepo_c" <<'EOF'
#!/usr/bin/env bash
[[ $1 == --version ]] && { echo "createrepo_c 0.20.1 (mock)"; exit 0; }
rc=${MOCK_CREATEREPO_RC:-0}
dir=${*: -1}
(( rc != 0 )) && { echo "mock createrepo_c: boom" >&2; exit "$rc"; }
mkdir -p "$dir/repodata"
n=$(find "$dir" -path "$dir/.meta" -prune -o -type f -name '*.rpm' -print | wc -l | tr -d ' ')
printf '<repomd><data>%s packages</data></repomd>\n' "$n" >"$dir/repodata/repomd.xml"
echo "Directory walk started / $n packages / Workers Finished"
exit 0
EOF

chmod +x "$BIN"/*
export PATH=$BIN:$PATH

#--- helpers ------------------------------------------------------------------

run() { "$SCRIPT" --root "$ROOT" "$@" 2>&1; }

check() { # check DESC EXPECTED ACTUAL
  if [[ $2 == "$3" ]]; then printf '  ok    %s\n' "$1"; (( PASS++ ))
  else printf '  FAIL  %s\n        expected: %s\n        actual:   %s\n' "$1" "$2" "$3"; (( FAIL++ )); fi
}
checkf() { # checkf DESC PATH  (exists)
  if [[ -e $2 ]]; then printf '  ok    %s\n' "$1"; (( PASS++ ))
  else printf '  FAIL  %s (missing %s)\n' "$1" "$2"; (( FAIL++ )); fi
}
checkno() {
  if [[ ! -e $2 ]]; then printf '  ok    %s\n' "$1"; (( PASS++ ))
  else printf '  FAIL  %s (unexpectedly present: %s)\n' "$1" "$2"; (( FAIL++ )); fi
}
grepped() { # grepped DESC PATTERN TEXT
  if grep -qE "$2" <<<"$3"; then printf '  ok    %s\n' "$1"; (( PASS++ ))
  else printf '  FAIL  %s (no /%s/ in output)\n--- output ---\n%s\n---\n' "$1" "$2" "$3"; (( FAIL++ )); fi
}
S=$ROOT/snapshots/$REPO
st() { cat "$S/$1/.meta/status" 2>/dev/null || echo absent; }
ev() { sed -n "s/^$2=//p" "$S/$1/.meta/run.env" 2>/dev/null | tail -1; }

echo "lab: $LAB"

#--- 1. dry run ---------------------------------------------------------------
echo; echo "1. dry run on an empty tree"
out=$(run --dry-run "$REPO"); rc=$?
check "exit 0" 0 "$rc"
grepped "picks .0" 'snapshot: .*2[0-9-]*\.0' "$out"
grepped "no seed" 'seed: *none' "$out"
grepped "passes --norepopath" '\-\-norepopath' "$out"
grepped "passes both arches" 'arch=x86_64.*arch=noarch' "$out"
checkno "created nothing" "$S"
checkno "dry run leaves no lock" "$S/.lock"

#--- 2. first real sync -------------------------------------------------------
echo; echo "2. first sync"
out=$(run "$REPO"); rc=$?
TODAY=$(date +%F)
check "exit 0" 0 "$rc"
check "status complete" complete "$(st "$TODAY.0")"
checkf "repodata regenerated" "$S/$TODAY.0/repodata/repomd.xml"
checkf "upstream archived"    "$S/$TODAY.0/.meta/upstream-repodata/repomd.xml"
checkf "reposync log"         "$S/$TODAY.0/.meta/reposync.log"
checkf "createrepo log"       "$S/$TODAY.0/.meta/createrepo.log"
checkno "no nested repoid"    "$S/$TODAY.0/$REPO"
check "rpm count recorded" 2 "$(ev "$TODAY.0" rpms)"
checkf "rpm list written"     "$S/$TODAY.0/.meta/rpms.list"
check "rpm list is sorted and snapshot-relative" \
  "Packages/bar-2.0-1.noarch.rpm
Packages/foo-1.0-1.x86_64.rpm" "$(cat "$S/$TODAY.0/.meta/rpms.list")"
check "latest -> .0" "$TODAY.0" "$(readlink "$S/latest")"
check "upstream revision captured" 1700000000 "$(ev "$TODAY.0" upstream_revision)"
check "group recorded" "$GROUP" "$(ev "$TODAY.0" group)"
echo "  (ownership: setgid dirs, group-writable files)"
check "snapshot dir is setgid in GROUP" "$GROUP 2775" \
  "$(stat -c '%G %a' "$S/$TODAY.0")"
check "repo dir is setgid in GROUP" "$GROUP 2775" "$(stat -c '%G %a' "$S")"
check ".meta is setgid in GROUP" "$GROUP 2775" "$(stat -c '%G %a' "$S/$TODAY.0/.meta")"
check "downloaded rpm is group-writable" "$GROUP 664" \
  "$(stat -c '%G %a' "$S/$TODAY.0/Packages/foo-1.0-1.x86_64.rpm")"
check "run.env is group-writable" "$GROUP 664" \
  "$(stat -c '%G %a' "$S/$TODAY.0/.meta/run.env")"
check "lock file is group-writable" "$GROUP 664" "$(stat -c '%G %a' "$S/.lock")"

#--- 3. idempotency -----------------------------------------------------------
echo; echo "3. re-running a complete snapshot"
before=$(stat -c %Y "$S/$TODAY.0/.meta/status")
out=$(run -s "$TODAY.0" "$REPO"); rc=$?
check "exit 0" 0 "$rc"
grepped "says already complete" 'already complete' "$out"
check "status untouched" "$before" "$(stat -c %Y "$S/$TODAY.0/.meta/status")"

#--- 4. second sync seeds by hardlink -----------------------------------------
echo; echo "4. second sync, no upstream change"
out=$(run "$REPO"); rc=$?
check "exit 0" 0 "$rc"
check "status complete" complete "$(st "$TODAY.1")"
check "seeded from .0" "$TODAY.0" "$(ev "$TODAY.1" seed)"
dl=$(grep -c 'downloading' "$S/$TODAY.1/.meta/reposync.log" || true)
check "zero packages downloaded" 0 "$dl"
links=$(stat -c %h "$S/$TODAY.1/Packages/foo-1.0-1.x86_64.rpm")
check "rpm is hardlinked" 2 "$links"
checkno "seed did not copy .meta" "$S/$TODAY.1/.meta/upstream-repodata/stale"

#--- 5. upstream drops a package ----------------------------------------------
echo; echo "5. upstream drops bar, adds baz"
export MOCK_PKGS="foo-1.0-1.x86_64.rpm baz-3.0-1.x86_64.rpm"
out=$(run "$REPO"); rc=$?
check "exit 0" 0 "$rc"
checkf "new pkg present in .2"    "$S/$TODAY.2/Packages/baz-3.0-1.x86_64.rpm"
checkno "dropped pkg gone from .2" "$S/$TODAY.2/Packages/bar-2.0-1.noarch.rpm"
checkf "dropped pkg kept in .1"   "$S/$TODAY.1/Packages/bar-2.0-1.noarch.rpm"
check "isolation: .1 content intact" "rpmdata:bar-2.0-1.noarch.rpm" \
  "$(cat "$S/$TODAY.1/Packages/bar-2.0-1.noarch.rpm")"
unset MOCK_PKGS

#--- 6. failure path ----------------------------------------------------------
echo; echo "6. reposync fails"
export MOCK_DNF_RC=1
out=$(run "$REPO"); rc=$?
unset MOCK_DNF_RC
check "exit 2" 2 "$rc"
check "status failed" failed "$(st "$TODAY.3")"
check "failed stage recorded" reposync "$(ev "$TODAY.3" failed_stage)"
check "real dnf exit recorded" 1 "$(ev "$TODAY.3" reposync_exit)"
grepped "report names the repo" "$REPO/$TODAY.3 FAILED" "$out"
grepped "report shows the tail" 'Curl error' "$out"
grepped "report advises --retry" '\-\-retry -s '"$TODAY.3" "$out"
check "latest still .2" "$TODAY.2" "$(readlink "$S/latest")"

echo; echo "6b. re-running a failed id without --retry"
out=$(run -s "$TODAY.3" "$REPO"); rc=$?
check "exit 5" 5 "$rc"
grepped "explains how to proceed" 'How to proceed' "$out"

echo; echo "6c. a failed snapshot is never used as a seed"
out=$(run --dry-run "$REPO"); rc=$?
grepped "seeds from .2, not .3" "seed: *$TODAY.2" "$out"
grepped "next id is .4" "snapshot:.*$TODAY\.4" "$out"

#--- 7. retry -----------------------------------------------------------------
echo; echo "7. retry the failed snapshot"
out=$(run --retry -s "$TODAY.3" "$REPO"); rc=$?
check "exit 0" 0 "$rc"
check "status complete" complete "$(st "$TODAY.3")"
grepped "says resuming" 'resuming failed snapshot' "$out"
check "latest advanced to .3" "$TODAY.3" "$(readlink "$S/latest")"

#--- 8. interrupted run -------------------------------------------------------
echo; echo "8. crashed run (status left in_progress)"
mkdir -p "$S/$TODAY.9/.meta"
echo in_progress >"$S/$TODAY.9/.meta/status"
printf 'started=2026-11-20T01:02:03-08:00\nstage=reposync\nseed=%s\n' "$TODAY.2" \
  >"$S/$TODAY.9/.meta/run.env"
out=$(run -s "$TODAY.9" "$REPO"); rc=$?
check "exit 5" 5 "$rc"
grepped "reports interruption" 'INTERRUPTED' "$out"
grepped "shows last stage" 'stage: reposync' "$out"
out=$(run --retry -s "$TODAY.9" "$REPO"); rc=$?
check "retry recovers it" 0 "$rc"

#--- 9. force -----------------------------------------------------------------
echo; echo "9. --force rebuilds a complete snapshot"
out=$(run --force -s "$TODAY.0" "$REPO"); rc=$?
check "exit 0" 0 "$rc"
grepped "says discarding" 'discarding complete snapshot' "$out"
check "still complete" complete "$(st "$TODAY.0")"

#--- 10. pruning --------------------------------------------------------------
echo; echo "10. --keep 2"
before=$(ls -d "$S"/*.* 2>/dev/null | wc -l | tr -d ' ')
out=$(run --keep 2 "$REPO"); rc=$?
check "exit 0" 0 "$rc"
after=$(ls -d "$S"/*.* 2>/dev/null | wc -l | tr -d ' ')
check "two complete snapshots remain" 2 "$after"
checkf "latest resolves" "$S/latest/repodata/repomd.xml"

#--- 11. misuse ---------------------------------------------------------------
echo; echo "11. argument validation"
out=$(run 2>&1); check "no repoid -> 1" 1 "$?"
out=$(run a b 2>&1); grepped "two repoids rejected" 'exactly one REPOID' "$out"
out=$(run -s nope "$REPO" 2>&1); grepped "bad id rejected" 'YYYY-MM-DD.N' "$out"
out=$(run --retry --force "$REPO" 2>&1); grepped "retry+force rejected" 'mutually exclusive' "$out"
out=$(run --conf /nonexistent "$REPO" 2>&1); grepped "missing conf rejected" 'dnf config not found' "$out"

#--- 12. concurrency ----------------------------------------------------------
echo; echo "12. lock contention"
out=$(MOCK_FLOCK_BUSY=1 run "$REPO" 2>&1); rc=$?
check "exit 4" 4 "$rc"
grepped "names the busy repo" "already syncing $REPO" "$out"
checkf "lock is per repo" "$S/.lock"
checkno "not per snapshot tree" "$ROOT/snapshots/.lock"

REPO2=sdr-sle-15-sp6-module-desktop-applications
out=$(run -q "$REPO2" 2>&1); rc=$?
check "a second repo syncs fine" 0 "$rc"
checkf "and gets its own lock" "$ROOT/snapshots/$REPO2/.lock"
check "locks are distinct files" 2 \
  "$(ls "$S/.lock" "$ROOT/snapshots/$REPO2/.lock" | wc -l | tr -d ' ')"
checkno "lock is not mistaken for a snapshot" "$ROOT/snapshots/$REPO2/.lock/.meta"
out=$(run --dry-run "$REPO2"); grepped "sequence unaffected by the lock file" \
  "snapshot:.*$REPO2/$TODAY\.1" "$out"

#--- 13. configurable snapshot root -------------------------------------------
echo; echo "13. --snapshot-root on a separate tree"
ALT=$LAB/elsewhere/snaps
out=$("$SCRIPT" --root "$ROOT" --snapshot-root "$ALT" -q "$REPO" 2>&1); rc=$?
check "exit 0" 0 "$rc"
checkf "snapshot created under alt root" "$ALT/$REPO/$TODAY.0/repodata/repomd.xml"
check "status complete" complete "$(cat "$ALT/$REPO/$TODAY.0/.meta/status" 2>/dev/null)"
checkf "latest under alt root" "$ALT/$REPO/latest"
checkf "lock lives with the repo" "$ALT/$REPO/.lock"
checkno "no tree-level lock" "$ALT/.lock"
checkno "nothing new under default root" "$S/$TODAY.11"
echo "  (second run seeds within the alt root)"
out=$("$SCRIPT" --root "$ROOT" --snapshot-root "$ALT" -q "$REPO" 2>&1); rc=$?
check "exit 0" 0 "$rc"
check "seeded from alt .0" "$TODAY.0" \
  "$(sed -n 's/^seed=//p' "$ALT/$REPO/$TODAY.1/.meta/run.env" | tail -1)"
check "hardlinked within alt root" 2 \
  "$(stat -c %h "$ALT/$REPO/$TODAY.1/Packages/foo-1.0-1.x86_64.rpm")"
out=$("$SCRIPT" --root "$ROOT" --snapshot-root "$ALT" --dry-run "$REPO" 2>&1)
grepped "dry run reports snaproot" "snaproot: $ALT" "$out"
echo "  (relative path is resolved against cwd)"
mkdir -p "$LAB/rel"
out=$(cd "$LAB/rel" && "$SCRIPT" --root "$ROOT" --snapshot-root ./here --dry-run "$REPO" 2>&1)
grepped "relative snaproot made absolute" "snaproot: $LAB/rel/here" "$out"

#--- 14. repo id uniqueness ---------------------------------------------------
echo; echo "14. duplicate repo ids in repos.d"
out=$(run --dry-run "$REPO"); rc=$?
check "clean repos.d passes" 0 "$rc"

cat >"$ROOT/dnf/repos.d/mirror.repo" <<EOF
# a commented-out header must not count
#[$REPO]
[main]
[$REPO]
baseurl=https://mirror.invalid/basesystem
EOF
out=$(run --dry-run "$REPO" 2>&1); rc=$?
check "duplicate -> exit 1" 1 "$rc"
grepped "names the duplicated id" "^  $REPO\$" "$out"
grepped "cites the first file:line" 'dnf/repos\.d/sdr\.repo:1' "$out"
grepped "cites the second file:line" 'dnf/repos\.d/mirror\.repo:4$' "$out"
grepped "explains the refusal" 'refusing to sync an ambiguous repo id' "$out"
dupcount=$(grep -c "^  $REPO\$" <<<"$out")
check "reported exactly once" 1 "$dupcount"

echo "  (a duplicate of an unrelated id also blocks)"
rm -f "$ROOT/dnf/repos.d/mirror.repo"
cat >"$ROOT/dnf/repos.d/other.repo" <<EOF
[sdr-sle-15-sp6-module-desktop-applications]
baseurl=https://mirror.invalid/desktop
EOF
out=$(run --dry-run "$REPO" 2>&1); rc=$?
check "unrelated duplicate -> exit 1" 1 "$rc"
grepped "names the other id" 'desktop-applications' "$out"
rm -f "$ROOT/dnf/repos.d/other.repo"

echo "  (a real sync still works once resolved)"
out=$(run -q "$REPO" 2>&1); rc=$?
check "exit 0" 0 "$rc"
check "no spurious warning" "" "$out"

echo "  (empty repos.d warns but proceeds)"
mv "$ROOT/dnf/repos.d/sdr.repo" "$LAB/sdr.repo.bak"
out=$(run --dry-run "$REPO" 2>&1); rc=$?
check "exit 0" 0 "$rc"
grepped "warns about empty repos.d" 'no \*\.repo files' "$out"
mv "$LAB/sdr.repo.bak" "$ROOT/dnf/repos.d/sdr.repo"

#--- 15. ownership refusals ---------------------------------------------------
echo; echo "15. ownership"
out=$(run --dry-run "$REPO"); grepped "dry run reports group" "group: *$GROUP" "$out"
grepped "dry run reports umask" 'umask: *0002' "$out"

echo "  (a group that does not exist is refused up front)"
out=$(GROUP=definitely-no-such-group run "$REPO" 2>&1); rc=$?
check "exit 1" 1 "$rc"
grepped "names the missing group" 'group does not exist here' "$out"

echo "  (a seed in the wrong group stops the run and changes nothing)"
if [[ -z $GROUP2 ]]; then
  echo "  SKIP  no second group for $(id -un); mismatch path not exercised"
else
  seed=$(readlink "$S/latest")
  before_inode=$(stat -c %i "$S/$seed/Packages/foo-1.0-1.x86_64.rpm")
  before_dirs=$(ls -d "$S"/*.* | wc -l | tr -d ' ')
  chgrp -R "$GROUP2" "$S/$seed"
  out=$(run "$REPO" 2>&1); rc=$?
  check "exit 4" 4 "$rc"
  grepped "names the offending seed" "seed snapshot $seed is not in group" "$out"
  grepped "prints the chgrp remediation" "find $S.* -xdev -exec chgrp $GROUP" "$out"
  grepped "explains why it will not do it itself" 'share inodes between snapshots' "$out"
  check "no snapshot was created" "$before_dirs" "$(ls -d "$S"/*.* | wc -l | tr -d ' ')"
  check "seed group left as we set it" "$GROUP2" \
    "$(stat -c %G "$S/$seed/Packages/foo-1.0-1.x86_64.rpm")"
  check "seed inode untouched" "$before_inode" \
    "$(stat -c %i "$S/$seed/Packages/foo-1.0-1.x86_64.rpm")"

  echo "  (--no-seed sidesteps it; the bad snapshot is never read)"
  out=$(run --no-seed -q "$REPO" 2>&1); rc=$?
  check "exit 0" 0 "$rc"
  check "new snapshot is in GROUP" "$GROUP" "$(stat -c %G "$S/latest/")"
  check "and did not adopt the bad seed" "" "$(ev "$(readlink "$S/latest")" seed)"

  chgrp -R "$GROUP" "$S/$seed"
fi

echo
printf '%s\n' "----------------------------------------"
printf 'passed %d, failed %d\n' "$PASS" "$FAIL"
printf 'tree:\n'; find "$S" -maxdepth 1 -mindepth 1 | sort | sed 's|^|  |'

# Keep the scratch tree when something failed -- it is the evidence.
if (( FAIL == 0 )) && [[ -z ${KEEP_LAB:-} ]]; then
    rm -rf -- "$LAB"
else
    printf 'lab kept at %s\n' "$LAB"
fi
(( FAIL == 0 ))
