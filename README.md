# reposync-snapshot

Dated, immutable snapshots of an RPM repository, mirrored with `dnf reposync`.

A plain `reposync --delete --newest-only` keeps exactly one mutable copy of upstream —
yesterday's package set is gone the moment you resync. This wrapper keeps every sync as
a separate directory:

```
snapshots/sdr-sle-15-sp6-module-basesystem/
  2026-11-19.0/
  2026-11-20.0/
  2026-11-20.1/
  latest -> 2026-11-20.1
```

Each snapshot is a complete, standalone repository you can point dnf at. Unchanged
packages are hardlinked from the previous snapshot, so a snapshot costs only its delta
on disk and is not re-downloaded.

Two commands:

| | |
|---|---|
| `reposync-snapshot` | take a snapshot of a repository |
| `reposync-publish` | push a selected snapshot to a Nexus appliance |
| `reposync-lint` | report problems in a snapshot tree |

## Requirements

RHEL/SLE-family Linux with GNU coreutils, plus:

- `python3.12` — stdlib only, nothing to install. The shebangs name it exactly, so
  a host without it fails at once with `env: python3.12: No such file or directory`
  rather than puzzlingly later. 3.11 is the real floor (`tomllib`); 3.12 is pinned
  because that is what the end-to-end suite runs the scripts under.
- `dnf` with the reposync and config-manager plugins (`dnf-plugins-core`)
- `createrepo_c`

Only four external commands are run: `dnf`, `createrepo_c`, `cp -al` and `du -sb`.
Locking is `fcntl` and the group database is read through `grp`, so `flock` and
`getent` are no longer needed.

The snapshot tree must sit on a single filesystem — hardlinks cannot cross devices. It
does **not** need to share a filesystem with the project root, since snapshots only
hardlink to each other, never back to the config. The script fails with a clear message
rather than silently making full copies.

## Setup

A deployment lives in its own directory — ROOT — holding a dnf configuration and,
optionally, a `reposync.conf` naming this site's values. `-c` points at it; with no
`-c`, ROOT is the directory the script is in.

```
<root>/
  reposync.conf       # optional — this site's values
  dnf/
    dnf.conf            # required
    repos.d/            # required — repo definitions
    vars/
    cache/
    createrepo-cache/   # created automatically
  snapshots/            # created automatically; relocate with snapshot-root
    .lock               # created automatically
```

ROOT normally lives in **its own git repository**, separate from this one — see
[Two repositories](#two-repositories). The tool is site-agnostic; everything specific
to a deployment sits over there.

```sh
reposync-snapshot -c ~/src/reposync-sdr sdr-sle-15-sp6-module-basesystem
```

`-c` takes either the directory or the file inside it; the two carry the same
information, so `-c ~/src/reposync-sdr` and `-c ~/src/reposync-sdr/reposync.conf`
are the same thing. Naming a file directly makes its parent ROOT, which is what
`-c /etc/reposync/sdr.conf` is for.

Snapshots are bulk data, so they frequently belong on a different volume from the
config. `--snapshot-root` moves the whole tree:

```sh
reposync-snapshot --snapshot-root /srv/mirror/snapshots sdr-sle-15-sp6-module-basesystem
# -> /srv/mirror/snapshots/sdr-sle-15-sp6-module-basesystem/2026-11-20.0/
```

Relative paths are resolved against the current directory, and the directory is created
if missing.

A minimal `dnf/dnf.conf`, with absolute paths (dnf does not resolve these relative to
the config file):

```ini
[main]
cachedir=/home/hamr/src/reposync-sdr/dnf/cache
keepcache=1
max_parallel_downloads=10
reposdir=/home/hamr/src/reposync-sdr/dnf/repos.d
varsdir=/home/hamr/src/reposync-sdr/dnf/vars
```

`reposdir` and `cachedir` are read back from dnf itself — one
`dnf -c … config-manager --dump` during preflight — rather than assumed from the
layout. The tool therefore scans the same directory dnf will read, even if the two
ever disagree. If dnf cannot be asked, the file is parsed, and failing that
`ROOT/dnf/repos.d` is assumed with a warning.

### Two repositories

The expected arrangement is two checkouts: this repository, which is the tool and
knows nothing about any particular site, and a deployment repository holding
`reposync.conf` and the `dnf/` tree. `-c` is what joins them.

```
~/src/reposync-snapshots/     # this repository -- the tool
    reposync-snapshot
    reposync-publish
    reposync-lint
    reposync_snapshot/

~/src/reposync-sdr/           # the deployment -- ROOT
    reposync.conf             # group, umask, snapshot-root, blob store
    dnf/
        dnf.conf
        repos.d/              # which repositories exist, and their URLs
        vars/                 # $releasever and friends
```

```sh
reposync-snapshot -c ~/src/reposync-sdr <repoid>
```

They are separated because they change for unrelated reasons and belong to
different people. Adding a repository to mirror, or rotating a URL, is a commit
to the deployment; it should not require a commit here, and a second site should
not require a fork. The split is also what makes the deployment reviewable on its
own terms: a diff showing one `.repo` file changing is legible in a way the same
change buried in a tool repository is not.

Three things about the deployment repository are worth getting right.

**Do not commit the generated directories.** `dnf/cache/`,
`dnf/createrepo-cache/` and `snapshots/` all appear inside ROOT and are all
derived data, the last of them enormous:

```gitignore
dnf/cache/
dnf/createrepo-cache/
snapshots/
```

**Do not commit credentials.** `NEXUS_TOKEN` has no home in `reposync.conf` or
anywhere else under ROOT — see [Credentials](#credentials) for why the
group-writable tree makes that worse than it sounds. A committed one is worse
still.

**`dnf.conf` needs absolute paths**, because dnf does not resolve them relative to
the config file. The deployment repository is therefore tied to the path it is
checked out at, and cloning it elsewhere means editing `dnf.conf`. `reposync.conf`
does not have this problem — its relative paths resolve against ROOT — so prefer
putting a path there where you have the choice.

The two repositories version independently, which is the point, but it means a
`reposync.conf` written for a newer tool can be read by an older one. Unknown keys
are ignored rather than rejected so that this degrades to a missing setting rather
than a refusal to run; `--dry-run` prints the values actually in effect.

### The config file

`reposync.conf` is **optional**: absent, every value falls back to a built-in
default and a bare checkout still runs.

```toml
[site]
group = "csgdev"
umask = "0002"
snapshot-root = "/srv/mirror/snapshots"
arches = ["x86_64", "noarch"]

# dnf-conf = "/elsewhere/dnf.conf"   # default: ROOT/dnf/dnf.conf

[nexus]
blob-store = "nersc-sdr"
user = "admin"
```

A commented copy showing every key against its built-in default is in
[`examples/reposync.conf`](examples/reposync.conf) — copy it into ROOT and delete
the lines you do not want to override. The test suite parses it and asserts that
the defaults it claims are the ones the code actually has, so it cannot quietly
drift out of date.

Precedence is **command-line flag, then environment, then this file, then the
built-in default**. An unknown key is ignored rather than rejected, so a file
written for a later version does not stop an earlier one running.

A relative `snapshot-root` *in the file* resolves against ROOT — the file has no
working directory, and a path written beside it should mean the directory beside
it. A relative `--snapshot-root` *on the command line* resolves against the current
directory instead, which is what a path typed at a shell means.

**No credential belongs in this file.** ROOT is group-writable by design, and the
[ownership remediation](#why-it-reports-instead-of-fixing) would widen anything
left in it. See [Credentials](#credentials).

### Repo ids must be unique

Before syncing anything, the script scans every `[section]` header in
`dnf/repos.d/*.repo` and refuses to run if any repo id is defined more than once:

```
$ reposync-snapshot sdr-sle-15-sp6-module-basesystem
reposync-snapshot: repo id defined more than once:
  sdr-sle-15-sp6-module-basesystem
    dnf/repos.d/sdr-mirror.repo:2
    dnf/repos.d/sdr.repo:1
reposync-snapshot: refusing to sync an ambiguous repo id
```

dnf resolves such a conflict silently, so which `baseurl` you actually mirrored would
be a guess — and a snapshot whose origin is a guess is worthless for pinning a build.
The check is global: a duplicate among repos you are *not* syncing still blocks the
run, because the same ambiguity will bite the next person. Commented-out headers and
`[main]` are ignored. There is no override — fix `repos.d`.

If `repos.d` holds no `.repo` files at all, the script warns and continues, on the
assumption the repo is defined in `dnf.conf` itself.

### And must exist

A repo id that dnf does not define is refused in preflight, before anything is
created:

```
$ reposync-snapshot sdr-typo
reposync-snapshot: no such repo id in the dnf configuration: sdr-typo
  known: sdr-sle-15-sp6-module-basesystem, sdr-sle-15-sp6-module-desktop-applications
```

Without that a typo earns a repository directory, a lock and a `failed` snapshot
before dnf is even asked — and the wreckage then shows up in `reposync-lint` as a
phantom repository that never existed.

Both `repos.d` and `dnf.conf` are consulted, since a repository may legitimately be
defined in the main config. The check steps aside in two cases where membership
would prove nothing: when nothing is defined anywhere, and when any section name
contains a `$variable`, which dnf expands from `varsdir` and this does not. A false
refusal would be worse than a late failure.

## Usage

```
reposync-snapshot [options] REPOID
```

One repository per invocation. Snapshot into today's next sequence number:

```
$ reposync-snapshot sdr-sle-15-sp6-module-basesystem
reposync-snapshot: seeding 2026-11-20.0 from 2026-11-19.0
reposync-snapshot: syncing sdr-sle-15-sp6-module-basesystem into …/2026-11-20.0
reposync-snapshot: regenerating metadata
reposync-snapshot: sdr-sle-15-sp6-module-basesystem/2026-11-20.0 complete (4213 rpms)
```

See exactly what would happen, without touching anything:

```
$ reposync-snapshot -c ~/src/reposync-sdr --dry-run sdr-sle-15-sp6-module-basesystem
root:     /home/hamr/src/reposync-sdr
config:   /home/hamr/src/reposync-sdr/reposync.conf
snaproot: /home/hamr/src/reposync-sdr/snapshots
conf:     /home/hamr/src/reposync-sdr/dnf/dnf.conf
repo:     sdr-sle-15-sp6-module-basesystem
snapshot: …/snapshots/sdr-sle-15-sp6-module-basesystem/2026-11-20.1  (currently: absent)
seed:     2026-11-20.0
verify:   compare 2026-11-20.0 metadata against upstream
group:    csgdev
umask:    0002
keep:     all
reposync:    dnf -c …/dnf.conf reposync --repoid=… --delete --newest-only --remote-time …
createrepo:  createrepo_c --cachedir … -x .meta/\* …
latest:      …/snapshots/sdr-sle-15-sp6-module-basesystem/latest -> 2026-11-20.1
```

### Options

| Option | Effect |
|---|---|
| `-s, --snapshot ID` | Create or resume this ID (`YYYY-MM-DD.N`). Default: today, next free N. |
| `--retry` | Resume an ID left `failed` or `in_progress`; does not re-seed. |
| `--force` | Discard an existing ID, complete or not, and rebuild it. |
| `-c, --config PATH` | This deployment's `reposync.conf`, or the directory holding it. Default: beside the script. |
| `--snapshot-root DIR` | Where snapshot trees live, overriding the config. Default: `ROOT/snapshots`. May be a separate filesystem. |
| `-a, --arch ARCH` | Architecture to sync, repeatable. Overrides `arches`. Default: `x86_64` and `noarch`. |
| `--seed ID` | Seed from this snapshot instead of the newest complete one. |
| `--no-seed` | Start from an empty directory and download everything. |
| `--no-seed-verify` | Skip the check for packages republished upstream under a name the seed already has. See [Why seeded packages are verified](#why-seeded-packages-are-verified). |
| `-k, --keep N` | Keep the newest N complete snapshots; prune older. Default: keep all. |
| `-n, --dry-run` | Report the plan and exit. |
| `--no-createrepo` | Skip metadata regeneration. |
| `--no-latest` | Leave the `latest` symlink alone. |
| `-q, --quiet` | Only report problems. |

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success, including "already complete, nothing to do" |
| 1 | Usage or preflight error |
| 2 | `reposync` failed |
| 3 | `createrepo_c` failed |
| 4 | Filesystem error, including lock contention |
| 5 | Snapshot exists in `failed`/`in_progress` state; needs `--retry` or `--force` |
| 6 | `reposync-publish` only: Nexus refused, or could not be reached |
| 7 | `reposync-lint` only: problems found |

## Snapshot states

Every snapshot carries `.meta/status`, and the script dispatches on it before doing any
work. This is what makes the command safe to re-run from cron, a retry loop, or by hand.

| `.meta/status` | Re-running that ID does |
|---|---|
| *(absent)* | Normal run: create, seed, sync. |
| `complete` | Prints when it was built and its package count, exits **0**. Nothing is touched. |
| `failed` | Prints the failure report below, exits **5**. `--retry` resumes; `--force` rebuilds. |
| `in_progress` | A previous run was killed (the lock is taken before this check, so nothing live owns it). Same report, flagged as interrupted. |

A failed run reports enough to act on without opening anything:

```
Snapshot sdr-sle-15-sp6-module-basesystem/2026-11-20.1 FAILED.
  when:  2026-11-20T16:57:37-08:00
  stage: reposync    exit: 1
  seed:  2026-11-20.0
  log:   …/2026-11-20.1/.meta/reposync.log
  tail:
           Curl error (28): Timeout was reached for https://…/repodata/repomd.xml

How to proceed:
  fix the error above, then resume:  reposync-snapshot --retry -s 2026-11-20.1 <repoid>
                                     (packages already downloaded here are kept)
  discard and rebuild this ID:       reposync-snapshot --force -s 2026-11-20.1 <repoid>
  abandon it and take a new ID:      reposync-snapshot <repoid>
```

`latest` only ever moves on success, so a failed run never affects consumers.

## Consuming a snapshot

Point a `.repo` file at the snapshot directory. `latest` is a stable path that never
needs editing:

```ini
[sdr-basesystem]
name=SDR SLE 15 SP6 basesystem (snapshot)
baseurl=file:///home/hamr/src/reposync-sdr/snapshots/sdr-sle-15-sp6-module-basesystem/latest
gpgcheck=1
enabled=1
```

To pin a build, swap `latest` for a specific ID. Nothing ever rewrites a completed
snapshot, so a pin stays reproducible.

## What's inside a snapshot

```
2026-11-20.0/
  …/*.rpm                    # upstream's own layout; downloaded or hardlinked
  repodata/                  # generated by createrepo_c — this is what dnf reads
  .meta/
    status                   # complete | failed | in_progress
    run.env                  # argv, seed, timings, exit codes, package count,
                             #   versions, group, umask, seed verification
    rpms.list                # every .rpm, snapshot-relative, one per line, sorted
    reposync.log
    createrepo.log
    seed-mutated.list        # only if the seed was written through; see below
    upstream-repodata/       # upstream's repomd.xml, primary.xml and signatures
```

### Why metadata is regenerated

`--newest-only` downloads only current package versions, which makes upstream's
`repodata/` inconsistent with what is actually on disk — it references NEVRAs that were
never fetched. So the script archives upstream's metadata to `.meta/upstream-repodata/`
for provenance, then runs `createrepo_c` to build a `repodata/` that matches the package
set exactly.

The tradeoff: **regenerated metadata is unsigned.** Upstream's signed `repomd.xml` and
`.asc` are preserved in `.meta/` for auditing, but they are not what dnf validates
against at install time. Package-level `gpgcheck` is unaffected — the RPMs themselves
carry their original signatures.

`run.env` is an append-only journal, so keys like `stage=` appear more than once and the
last value wins. That is deliberate: it is what lets a `kill -9`'d run still report the
stage it died in.

`rpms.list` is written at finalize, so it exists only on `complete` snapshots and always
matches the package set the run actually produced. Sorting is `LC_ALL=C`, which makes the
ordering byte-based rather than locale-dependent, so two snapshots can be compared
directly without normalising anything first:

```sh
diff snapshots/$repo/2026-11-20.0/.meta/rpms.list \
     snapshots/$repo/2026-11-21.0/.meta/rpms.list
```

## Publishing to Nexus

Some snapshots — not all — need to reach a Sonatype Nexus appliance. That is
`reposync-publish`, a **separate command**, because it acts on a snapshot that
already exists, possibly days later and after testing:

```sh
reposync-publish sdr-sle-15-sp6-module-basesystem -s 2026-11-20.1
```

One Nexus repository per snapshot, named `REPOID-SNAPSHOT` by default — above, that
is `sdr-sle-15-sp6-module-basesystem-2026-11-20.1`. `-s` is required; there is no
default, because only selected snapshots are published and an accidental publish is
the failure worth preventing.

### Credentials

From the environment, never from a file:

```sh
export NEXUS_TOKEN=...
export NEXUS_URL=https://nexus.example/   # or pass --nexus-url
export NEXUS_USER=admin                   # optional; admin is the default
```

The URL may also come from `--nexus-url`, which wins over the environment:

```sh
reposync-publish --nexus-url https://nexus.example/ <repoid> -s 2026-11-20.1
```

The **token has no command-line equivalent on purpose** — arguments are visible to
anyone who can run `ps`, and a secret does not belong there.

A URL and a token are both required, and both are checked before anything else
happens, so a missing token fails at once rather than after the snapshot has been
walked twice to verify it and build the manifest.

A secrets file under `ROOT` was rejected deliberately: that tree is group-writable by
design, and the [ownership remediation](#why-it-reports-instead-of-fixing) —
`find … -xdev -exec chmod g+w {} +` — would widen anything sitting in it. Put the
variables in a systemd `EnvironmentFile` or a cron wrapper outside the tree.

Publishing is done as `admin`, which is why `NEXUS_USER` has that default and
covers every privilege. Worth recording what the tool actually needs, should a narrower account ever be wanted: **write**
on the repository contents to upload (`nx-repository-view-…`), and **create** on raw
hosted repositories (`nx-repository-admin-…`), because repo-per-snapshot means every
publish makes one. It never deletes a *repository*; it deletes an *asset* only
under `--replace`, which therefore also wants **delete** on the repository
contents. Without that privilege everything works except `--replace`.

### Why raw and not yum

A **raw** repository serves back exactly the bytes we PUT, so the Nexus copy is
byte-identical to the local snapshot — our generated `repodata/` included. A **yum
hosted** repository regenerates its own metadata from whatever you upload, which adds
a third generation to the chain (upstream → our `createrepo_c` → Nexus) and makes
*"is Nexus the same as snapshot 2026-11-20.1?"* unanswerable by comparison.

The condition that would flip this is **filtering**. Publishing a subset with raw
means regenerating `repodata/` for that subset, losing the byte-identity that was the
reason to pick raw; yum rebuilds metadata to match whatever was uploaded, so filtering
comes free. If filtering is ever needed, yum becomes the better choice.

Worth knowing before much accumulates: **a Nexus group cannot mix recipes.** A raw
group takes raw members only, so switching later means republishing anything already
there.

### What it does

| | |
|---|---|
| Checks the `nersc-sdr` blob store exists | one `GET`, so a missing one is named up front rather than surfacing as a 400 after the snapshot has been walked |
| Creates the repository in that blob store | `blob-store` in [`reposync.conf`](#the-config-file); only applies at creation, since an existing repository keeps the store it was made with |
| Refuses anything not `complete` | a failed or interrupted snapshot is not publishable |
| Checks the tree against `.meta/rpms.list` | catches a snapshot that changed after it completed, before that gets copied into Nexus — costs a walk, no hashing |
| Takes `snapshots/<repoid>/.publish.lock` | its own lock, so two publishes cannot collide and publishing never blocks a sync |
| Asks Nexus what it already holds | no local record to drift; an interrupted upload resumes and a finished one is a no-op |
| `--replace` re-uploads everything | for a repository left doubtful, since an ordinary re-run trusts what is already there |
| Creates the repository if absent | then uploads only what is missing |

The whole snapshot is published, `.meta/` included, so the Nexus copy is
byte-identical to the local one. That carries `upstream-repodata/` across — upstream's
*signed* `repomd.xml` — so provenance travels with the snapshot. It costs almost
nothing beside the packages, and dnf never looks at it.

An asset in Nexus that is not in the snapshot is left alone. The repository is ours
by name, but deleting from it is not this tool's job.

### Options

| Option | Effect |
|---|---|
| `-s, --snapshot ID` | Snapshot to publish. **Required.** |
| `--repo-name NAME` | Use this Nexus repository instead of the derived name. |
| `--nexus-url URL` | Base URL of the appliance; overrides `NEXUS_URL`. |
| `--replace` | Re-upload every file, deleting any already present. See below. |
| `--promote` | Point the group at this snapshot once it is published. See below. |
| `-c, --config PATH`, `--snapshot-root DIR` | As `reposync-snapshot`. |
| `-n, --dry-run` | Report what would be created and uploaded; change nothing. |
| `-q, --quiet` | Only report problems. |

Exit codes extend the sync tool's rather than reinterpreting them: `1` usage or
preflight, `4` filesystem including a snapshot that no longer matches its
`rpms.list`, `5` snapshot not `complete`, and `6` for Nexus or transport errors.

### Making a snapshot current

Publishing puts a snapshot in Nexus. It does **not** make it current — `--promote`
does. Keeping those apart means a snapshot can be staged and tested where clients
cannot see it yet.

Each series gets one **group repository**, named after the repo without the
appended snapshot id. So snapshots live in dated repositories and clients point at
the plain name forever:

```
myrepo-2026-11-19.0   ─┐
myrepo-2026-11-20.1    ├─ group 'myrepo' serves exactly one of these
myrepo-2026-11-24.0   ─┘
```

```sh
reposync-publish myrepo -s 2026-11-20.1              # uploaded, not current
reposync-publish myrepo -s 2026-11-20.1 --promote    # now current
reposync-publish myrepo -s 2026-11-19.0 --promote    # rolled back
```

That last line is the whole rollback story: the older snapshot is already in Nexus,
so nothing is uploaded and only the group moves. The group is created on first
promotion if it does not exist.

**Promotion does not depend on the local snapshot.** The local checks exist to
protect the *upload*; promotion is a Nexus operation and the tree on disk is beside
the point. So `--promote` works when the snapshot has been pruned by `--keep`, and
equally when the copy on disk is incomplete or no longer matches its own
`rpms.list`. Without that, deleting a damaged snapshot would make promotion start
working, which is a perverse thing to reward.

Either way it says what it found before going on:

```
$ reposync-publish myrepo -s 2026-11-19.0 --promote
reposync-publish: no local copy of 2026-11-19.0; promoting myrepo-2026-11-19.0 as it stands in Nexus
reposync-publish: group myrepo now serves myrepo-2026-11-19.0
```

What is given up is the intactness check — the local copy is gone or untrustworthy,
so this takes Nexus's word that the repository is complete. It was checked when it
was published.

Without `--promote` an unusable snapshot is still an error, with the exit code the
specific problem deserves: `5` for missing or incomplete, `4` for a tree that no
longer matches its `rpms.list`. If the repository is in neither place the run
refuses rather than creating a group pointing at nothing.

Promotion takes the same `.publish.lock` as an upload, so promotions serialise
against each other and against a publish of the same series.

**Exactly one member, always.** A Nexus group resolves a path against its members
in order and serves the first hit, so several members would merge into a view that
is no snapshot in particular. One member is what makes it a pointer rather than a
blend.

The group is moved **last**, only after the upload has succeeded, so it never comes
to point at a repository that is not fully there. If the name is already taken by a
hosted repository rather than a group, the run refuses and says so rather than
trying to convert it.

### When a re-run is not enough

An ordinary re-run uploads what is missing and trusts what is already there. That
is right almost always, and it is what makes an interrupted publish resume for
free. It is wrong when the thing already there is not what the snapshot says —
then the path is present, so every future run skips it, and the wrong bytes stay
forever.

`--replace` is the way out: every file in the manifest is uploaded, and any that
already exists is **deleted first**. The delete is not optional. Repositories are
created with `writePolicy: ALLOW_ONCE`, which permits creating an asset but not
updating one, so a plain re-upload is refused by Nexus. That write policy is
deliberate — a published snapshot should not quietly change — and `--replace` is
the explicit, named exception to it.

Assets in the repository that are *not* in the snapshot are left alone either way.
The repository is ours by name, but deciding what else may live in it is not this
tool's job.

### The blob store must exist first

`nersc-sdr` is not created by this tool, deliberately. A blob store allocates
storage and picks a type and a path — appliance administration, where getting it
wrong is worse than not doing it. Same posture as the
[ownership checks](#why-it-reports-instead-of-fixing): detect, explain, refuse, and
leave the acting to someone who meant it.

If it is absent the run stops at exit 6, having changed nothing, and prints both
routes to fixing it:

```
reposync-publish: blob store 'nersc-sdr' does not exist on this appliance (found: default)

Create it once, as an administrator.  In the Nexus UI:

    Administration -> Repository -> Blob Stores -> Create Blob Store
    type: File     name: nersc-sdr

Or over the API, choosing a path that suits the appliance:

    curl -u "$NEXUS_USER:$NEXUS_TOKEN" -X POST \
        -H 'Content-Type: application/json' \
        'https://nexus.example/service/rest/v1/blobstores/file' \
        -d '{"name":"nersc-sdr","path":"/nexus-data/blobs/nersc-sdr"}'

Then re-run this command.  Nothing has been changed.
```

## Checking a tree

```sh
reposync-lint -c ~/src/reposync-sdr        # every repository under the snapshot root
reposync-lint -c ~/src/reposync-sdr sdr-sle-15-sp6-module-basesystem
```

Exit `0` when clean, `7` when it finds something, `1` for a usage error — distinct
so a cron wrapper can tell a dirty tree from a broken invocation. It needs no dnf
configuration and no credentials, deliberately: any of those can be the thing that
is wrong, and requiring them would silence the lint exactly when it is wanted. It
reads `reposync.conf` only to find the snapshot root, and `--snapshot-root` skips
even that — `reposync-lint --snapshot-root /mnt/restored-backup` needs no deployment
at all.

```
sdr-sle-15-sp6-module-basesystem
  2026-11-18.0     failed, holding 1.2G
  2026-11-19.0     has a leftover .meta/.seedstate; a run died between recording and checking
  2026-11-20.1     no longer matches its own rpms.list: 1 missing (e.g. Packages/foo.rpm)
  2026-11-20.3     in_progress, holding 340M
  .linkprobe.4821  left by an interrupted run
  latest           dangles: 2026-11-19.0 does not exist

1 repository checked.  1.5G held by incomplete snapshots.
```

**Why incomplete snapshots matter, and why they are not dangerous.** They are never
used as a seed — `newest_complete` only returns complete ones and `--seed` refuses
anything else — so nothing they contain can leak into a later snapshot. What they do
is hold disk. A killed run's snapshot hardlinks its seed's packages, so when `--keep`
later prunes that seed the space is not freed:

```
A (complete) + B (in_progress, hardlinked): 2.4M
after pruning A, B still holds the inodes:  2.4M
```

Retention appears to work and silently does not. That is what the disk column is
for.

The lint **fixes nothing**. Every finding is either something kept on purpose — a
failed snapshot is evidence — or wants a decision, so it reports, suggests, and
stops. Same posture as the [ownership](#why-it-reports-instead-of-fixing) and blob
store checks.

### The sync says when to run it

Every `reposync-snapshot` run does the checks that cost nothing — a status read per
snapshot and one directory scan — and points here if anything turns up:

```
reposync-snapshot: 1 incomplete snapshot and 1 other problem in this repo;
  run 'reposync-lint sdr-sle-15-sp6-module-basesystem' for detail
```

It never blocks the sync: a messy tree is a reason to tell someone, not a reason to
stop mirroring. The snapshot the run is building is excluded, so `--retry` is not
warned about the thing it is fixing. The expensive checks — intactness and recursive
ownership, both whole-tree walks — stay out of the sync entirely.

## Ownership

Snapshots are managed by a team, not one account, so everything the script creates is
group-owned and group-writable. Without that, only whoever ran the first sync could
take the next snapshot, prune, or move `latest`. Two values govern it, in
[`reposync.conf`](#the-config-file):

```toml
[site]
group = "csgdev"
umask = "0002"
```

`0002` gives directories `0775` and files `0664` — writable by the group, still
readable by everyone, so a webserver can serve the mirror. Both are overridable from
the environment as `GROUP` and `UMASK`, which is how the test suite runs as whatever
group the host provides.

Directories are created **setgid**, which is what makes this cheap: `dnf`'s downloads
and `createrepo_c`'s `repodata/` inherit the group from their parent, so nothing has to
chase them afterwards. The lock files and everything in `.meta/` pick up the mode from
the umask, which **both** entry points set before they create anything —
`reposync-publish` as much as `reposync-snapshot`. The sync runs from cron with a
known umask; publishing runs from whatever shell someone happens to be sitting in,
and the lock it creates is one the whole group has to open afterwards.

### Modes are inherited, so a run fixes its own

`umask` can only clear bits, never set them: a directory created `0755` stays
`0755` however permissive the umask, and setgid propagates the *group* but not the
write bit. So the scheme above cannot rely on what dnf chooses.

It mostly does not have to, because `cp -al` is `--archive --link` and preserves
the seed's modes exactly:

```
seed dir 0755  ->  cp -al  ->  0755
seed dir 2775  ->  cp -al  ->  2775
```

Each snapshot is a mode-for-mode copy of its seed, so a chain is exactly as correct
as its head — and repairing the head repairs everything after it. The head, though,
is made by dnf, in the one case where there is no seed to copy from: a brand-new
repository, `--no-seed`, or a sync after everything was pruned.

So at finalize, before the status says `complete`, the run normalises what it
built: `g+ws` on every directory, `g+w` on every file with `nlink == 1`. It reports
when it had to:

```
reposync-snapshot: normalised modes on 3 entries
```

Directories are never shared between snapshots — `cp -al` makes real ones — so
changing them cannot reach the seed. The `nlink == 1` test confines the file half
to what this run downloaded, leaving seeded inodes untouched, which is the rule
everything else here respects. The effect is that a chain head behaves like a chain
middle, and the mode is ours rather than inherited from whatever created the first
snapshot.

### Why it reports instead of fixing

**The script never modifies a file that already exists.** Seeded packages are hardlinks
sharing an inode with the previous snapshot, so `chgrp` on one rewrites an older
snapshot that is supposed to be immutable — silently, and for every snapshot that links
to it.

So when the tree is in the wrong group, the run stops before creating anything and
prints what to run:

```
$ reposync-snapshot sdr-sle-15-sp6-module-basesystem
reposync-snapshot: seed snapshot 2026-11-20.1 is not in group 'csgdev': …/Packages/foo.rpm

To bring the tree into group 'csgdev' (as root, or as its current owner):

    find …/2026-11-20.1 -xdev -exec chgrp csgdev {} +
    find …/2026-11-20.1 -xdev -exec chmod g+w {} +
    find …/2026-11-20.1 -xdev -type d -exec chmod g+s {} +

Hardlinked packages share inodes between snapshots, so one recursive pass updates
every snapshot at once.  That is why this is left for you to run deliberately,
rather than done piecemeal during a sync.

-xdev matches what this script checks: anything mounted inside the tree is not
part of the snapshot and is left alone.
```

That recursive pass is the *right* fix precisely because of the shared inodes — it
brings every snapshot into line at once. It is an administrative decision, so it is
yours to make, not something a sync does on the way past. `--no-seed` is the other way
out: it ignores the offending snapshot entirely and re-downloads the repo in full.

Three checks, all exiting `4` and changing nothing:

| Check | When |
|---|---|
| group exists, and you are in it | preflight, before any work |
| `snapshots/<repoid>/` is group-owned and writable | if it already exists |
| the seed is uniformly group-owned and writable | before the snapshot is created |

Every one of those walks is `-xdev`. A snapshot is a plain tree of hardlinks and
downloads on a single filesystem, so anything mounted inside it is not part of the
snapshot — not to walk, not to inspect, and not to refuse a sync over. The same goes
for `count_rpms` and `.meta/rpms.list`.

The seed also gets a **hardlink probe**: most distributions set
`fs.protected_hardlinks=1`, which forbids linking to a file you neither own nor hold
read+write on. Rather than reimplement that rule, the script links one real file and
sees what happens — otherwise seeding from another operator's snapshot would die
partway through `cp -al`, leaving a half-built tree behind. `--retry` skips the seed
checks, since it re-enters a snapshot that was already seeded.

`--dry-run` runs every check, so it tells you whether a real run would be refused.

## Why seeded packages are verified

Seeding is only safe if nothing ever writes through a seeded file's inode. Tracing the
download path settles what actually happens:

| Layer | Behaviour |
|---|---|
| `reposync.py` | No existence or checksum check. Builds payloads for every package and hands them to dnf core. |
| `dnf/base.py` | No check either; `_select_remote_pkgs` splits by repo type, not by what is on disk. |
| `librepo` `lr_download_packages()` | **The check.** Opens the local file, compares checksums, and on a match logs *"already downloaded (checksum matches)"* and `continue`s — no download target is created, the file is never opened for writing. |
| `librepo` `open_target_file()` | On a **mismatch**, the file is *not* unlinked. It is opened `O_CREAT\|O_TRUNC\|O_RDWR` at its final path — truncated and rewritten in place. |

So a seeded package is safe exactly while its checksum matches current upstream
metadata, which is the overwhelming majority of the time and is why seeding saves
bandwidth at all. Only two things cause a mismatch:

**Upstream republished the package** under the same NEVRA. This is *prevented*. Before
`reposync` runs, the script compares the seed's archived `primary.xml` against current
upstream metadata and unlinks our link to every package whose checksum changed.
Unlinking touches only the new snapshot — the seed keeps its inode — so `reposync`
finds the path absent and downloads into a fresh one. Everything unchanged stays
hardlinked, so dedup is unaffected.

Neither side of that comparison requires hashing a package: both checksums come from
metadata. The seed archived its own at `.meta/upstream-repodata/`, and `dnf makecache`
supplies the current one. And when `repomd.xml`'s `<revision>` is unchanged since the
seed, the metadata is byte-identical and the comparison is skipped entirely — the
common case costs nothing.

**The seed's own copy is corrupt.** Metadata cannot reveal this: both sides agree on
the checksum while the bytes on disk do not match either. This is *detected* rather
than prevented. The script records `inode:size:mtime:ctime` for every hardlinked file
before the sync and re-stats afterwards; an unchanged inode with a changed size or
timestamp proves a write landed on shared storage. The affected paths go to
`.meta/seed-mutated.list`, `seed_mutated=N` lands in `run.env`, and the run warns
loudly naming the damaged snapshot. The run still completes, because the *new* snapshot
is correct — it is the older one that needs attention.

That detection is a net, not a guarantee: timestamps are second-granular, so a rewrite
that preserves file size within the same second would slip through. Prevention is the
guarantee; this catches the case prevention structurally cannot see.

If the comparison cannot be made at all — no `python3`, no archived metadata, a failed
`makecache` — the run says so explicitly and continues rather than implying the seed
was checked. `--no-seed-verify` opts out; `run.env` records `seed_verified` as
`yes`, `no`, or `skipped` either way.

## How the deduplication works

A run hardlink-seeds the new snapshot from the most recent **complete** one, then points
`reposync` straight at it:

```sh
# every top-level entry of the seed except repodata/, which gets regenerated;
# the glob skips .meta/ for free, so logs are never shared between snapshots
for entry in 2026-11-19.0/*; do
    [[ ${entry##*/} == repodata ]] && continue
    cp -al "$entry" 2026-11-20.0/
done

dnf … reposync --delete --newest-only --download-metadata --norepopath \
    --remote-time --download-path=snapshots/<repoid>/2026-11-20.0
```

Between those two steps the seed is verified and any republished package is unlinked,
so `reposync` never rewrites a shared inode — see
[Why seeded packages are verified](#why-seeded-packages-are-verified).

Whatever directory structure upstream uses is preserved as-is.

`--delete` removes the seeded packages upstream no longer offers; the older snapshot
keeps its own link to them, so pruning or deleting any snapshot is always safe.
`--norepopath` is required — without it `reposync` would nest the tree one level deeper
under a second `<repoid>/`.

`--remote-time` gives each downloaded file upstream's modification time rather than
the moment it landed. The snapshot is dated by its directory name already, so the
file timestamps are better spent carrying when a package was *published*; it also
makes two snapshots of an unchanged repository compare equal under `rsync -t` and
similar. It applies only to files actually transferred — a package skipped because
its checksum already matches keeps the timestamp it had, which is what stops
[mutation detection](#why-seeded-packages-are-verified) reporting every seeded
package on every run.

Pruning (`--keep N`) only counts and removes **complete** snapshots. Failed ones are
reported but never deleted automatically; they are evidence. Note that pruning to zero
complete snapshots means the next run has nothing to seed from and re-downloads the repo
in full, so keep at least one.

## Cron

```cron
17 3 * * * /home/hamr/src/reposync-sdr/reposync-snapshot --quiet --keep 14 \
             sdr-sle-15-sp6-module-basesystem
```

`--quiet` prints only problems, so cron mails you only when something needs attention.

## Locking

Each repo has its own lock at `snapshots/<repoid>/.lock`, so **different repos can sync
concurrently** from separate invocations — their snapshot trees, sequence numbers and
`latest` symlinks are all disjoint. A second run of the *same* repo exits immediately
with code 4 rather than interleaving:

```
reposync-snapshot: another reposync-snapshot is already syncing sdr-… (lock: …/.lock)
```

The lock is `flock(2)` on a held file descriptor, so the kernel releases it when the
last holder exits — there is no stale lock to clean up, and the `.lock` file itself is
empty and permanent. Two consequences worth knowing:

- The lock is acquired *before* the status check. That is what lets the script tell
  "a run is happening right now" (lock held → exit 4) from "a run died here"
  (lock free, `status=in_progress` → interrupted report). Reversing the order would
  make those indistinguishable.
- `dnf` and `createrepo_c` inherit the descriptor, so if you `kill -9` the script, the
  lock stays held until the orphaned child also exits. This is deliberate: that orphan
  is still writing into the snapshot directory. Wait for it, or kill it too.

### The publish lock, and why it is not removed on the way out

`reposync-publish` takes its own lock at `snapshots/<repoid>/.publish.lock`, so two
publishes cannot collide and publishing never blocks a sync. Unlike the sync lock it
is *released* when the operation finishes — publishing is self-contained and may run
more than once in a process, and `flock` is per open file description, so without the
release a second publish would block on the first.

The **file** still stays. Deleting it on completion looks tidier and quietly breaks
the lock, because `flock` is held on the inode and not on the name:

- A holds the lock, finishes, unlinks `.publish.lock`.
- B had already opened that inode by path and is waiting on it. B now holds a lock on
  a file with no name.
- C runs `O_CREAT`, gets a brand-new inode, flocks it, and succeeds immediately.

B and C are now publishing into the same repository. Cleanup would not be reliable
anyway — a `kill -9`, a dropped connection or a reboot leaves the file behind — so it
would buy nothing and cost mutual exclusion.

That makes the lock's *mode* load-bearing: it is created once, by whichever member of
the group publishes first, and opened for writing by everyone after them. At `0644` it
locks the rest of the group out. Hence the umask above. A lock left `0644` by an
earlier version cannot be repaired by the umask — `umask` only clears bits, and
`O_CREAT` leaves an existing file's mode alone — so fix those once with
`chmod g+w snapshots/*/.publish.lock`, or let the recursive
[ownership remediation](#ownership) do it, which already covers dotfiles.

Parallel runs still share `$ROOT/dnf/createrepo-cache` and dnf's `cachedir`. dnf does
its own cache locking, and `createrepo_c` cache entries are keyed per package, so
conflicts are unlikely — but this has not been verified under real load. If you sync
many repos in parallel and see cache errors, give each repo its own ROOT.

## Known limitations

- **One repository per invocation.** Multi-repo support is planned; the layout is
  designed so it is a loop rather than a migration. `--norepopath` forbids multiple
  `--repoid` flags in one `dnf` call anyway.
- **Same-day numbering can restart at 0** if every snapshot for that date has been
  pruned. Sequence numbers are `max+1` over what exists on disk.
- **`reposync` rewrites mismatched packages in place** — confirmed in the librepo
  source, not merely suspected. This is handled; see
  [Why seeded packages are verified](#why-seeded-packages-are-verified) for the
  mechanism and the one case that is only detected rather than prevented.

Three behaviours that were previously listed here have since been confirmed:
`--norepopath` does suppress the nested `<repoid>/` level, `reposync --delete` removes
only packages so `.meta/` survives inside the download path, and the in-place rewrite
above.

## Development

There are two suites, and they do different jobs. Run both.

```sh
pytest                      # unit: 329 cases, the logic in isolation
tests/smoke.sh              # end-to-end: 200 assertions against the real CLI
```

### Unit tests

```sh
pytest                                        # wherever pytest is installed
uv run --with pytest --no-project pytest      # no venv, nothing installed globally
pytest tests/test_verify.py -k inode -v       # one file, matching names, verbose
```

The second form is what to use on a machine whose Python is externally managed —
Homebrew's and most distributions' are — since it needs neither a virtualenv in the
tree nor a global install. A root `conftest.py` puts the repository on `sys.path`, so
there is no install step and no `PYTHONPATH` to set.

These cover what the end-to-end suite can only reach through a whole sync: snapshot
ID ordering across the sequence field, `run.env`'s last-wins rule, `abspath` on paths
that do not exist yet, `primary_diff`'s treatment of a changed checksum *type*, the
mutation detector, the `repos.d` parser, argument parsing, and the configuration
precedence chain. Being able to test these directly is most of the reason the Python
port happened.

They also cover **all** of `reposync-publish`, against a fake appliance rather than a
mocked HTTP library. `tests/fake_nexus.py` runs an `http.server` on loopback
implementing the four endpoints the client uses, so auth headers, status codes,
`continuationToken` pagination and streamed `Content-Length` bodies all have to be
right for the tests to pass. Mocking `urllib` instead would have tested the mock. It
can also be told to fail the Nth upload, which is how the resume path is exercised.

They run unprivileged anywhere: `GROUP` is pointed at the invoking user's own group
for the duration, and the one test needing a second group skips itself when the user
has only one.

### End-to-end tests

```sh
tests/smoke.sh                                 # mocked dnf and createrepo_c
KEEP_LAB=1 tests/smoke.sh                      # leave the scratch tree behind to poke at
SCRIPT=/path/to/implementation tests/smoke.sh  # test something other than ../reposync-snapshot
```

The mocks mean this runs anywhere with GNU coreutils, including macOS, in a second or
so. It covers sequencing, seeding and hardlink dedup, `--delete` isolation between
snapshots, idempotency, the failure/retry/interrupted paths, `--force`, pruning,
`--snapshot-root`, per-repo locking, group ownership, seed verification, repo id
uniqueness, argument validation, the configuration file and where `repos.d` is
discovered from. It forces `GROUP` to one the invoking user is
actually in, so the ownership checks run unprivileged anywhere.

Every section but the last deliberately writes no `reposync.conf`, so the bulk of
its assertions double as a check that the tool still works with no configuration
file at all; the last section is the one that writes one. It is
likewise the only suite that *executes* the scripts, so it is what catches a broken
shebang — the unit tests import the package and would not notice.

`SCRIPT=` matters more than it looks: the suite is a black-box harness that only
knows the CLI, the exit codes, the on-disk layout and the message text. That is what
makes it usable as an acceptance test for a reimplementation rather than only for the
code it grew up with.

The mock `dnf` answers `config-manager --dump`, because that is how the tool
discovers `reposdir` and `cachedir`. `MOCK_REPOSDIR` makes its answer differ from
what `dnf.conf` says — the divergence the discovery exists to handle — and
`MOCK_NO_CONFIG_MANAGER` makes it fail like a host without `dnf-plugins-core`, so
both fallbacks are covered rather than only reachable by accident.

The seed verification tests are worth knowing about, because the mock reproduces the
two librepo behaviours the feature exists for. `MOCK_REPUBLISHED` gives a package new
content *and* a new checksum — an upstream rebuild under the same NEVRA.
`MOCK_CLOBBER` makes the mock rewrite an existing path in place with `>`, which is
exactly what `open_target_file()`'s `O_TRUNC` does to a hardlink. The suite asserts
that the first is prevented and the second is detected, and in the detection case it
checks that the seed's bytes really did change — the test proves the hazard, not just
the plumbing.

Locking is tested for real. `tests/holdlock.py` takes an actual `flock` and holds it,
including the case that matters most: a child that inherited the descriptor keeps the
lock after its parent exits, which is what stops a second run joining one that was
SIGKILLed. There is no `flock` mock to make that vacuous any more.

What it does **not** cover still needs a real dnf. `check_hardlinkable`'s refusal
path is unexercised, since tripping `fs.protected_hardlinks` needs a seed owned by a
different user that an unprivileged test cannot stage. The in-place rewrite is
modelled on the librepo source rather than observed, so the first real sync is still
worth watching. Treat a green suite as "the control flow is intact", not "it works
against a real repository".

### Layout

Two entry points over one package, which is what makes a second command cheap —
`reposync-publish` reuses `Snapshot`, `status_of`, `abspath` and `RepoLock` rather
than reimplementing them.

```
examples/
    reposync.conf            # commented, every key against its default
reposync-snapshot            # entry point: take a snapshot
reposync-publish             # entry point: push one to Nexus
reposync-lint                # entry point: report problems in a tree
reposync_snapshot/
    settings.py     # reposync.conf, the precedence chain, the shared settings object
    cli.py          # argparse and the usage text
    run.py          # the sync flow: preflight, lock, claim, seed, sync, publish
    snapshot.py     # ids, sequencing, status, run.env, rpms.list
    ownership.py    # group, umask, setgid, the checks on what already exists
    verify.py       # repomd/primary parsing, seed verification, mutation detection
    repos.py        # repos.d scanning, dnf.conf reading
    external.py     # dnf/createrepo_c/cp/du, and the lock
    report.py       # the already-complete and failed reports
    publish_cli.py  # argparse and usage for reposync-publish
    publish_run.py  # path resolution and error handling for it
    publish.py      # the publish flow: check, diff, create, upload
    nexus.py        # the Nexus client, urllib only
    lint_cli.py     # argparse and usage for reposync-lint
    lint.py         # the checks, split by cost: the sync runs the cheap ones
```

This was bash until it wasn't. The work is process orchestration, path arithmetic and
status files, which bash is good at, and it needed nothing beyond the base system.
What ended that was seed verification needing to parse `primary.xml`: `python3`
became a hard runtime dependency, and the argument for staying was spent. Multi-repo
support is next and is markedly cleaner in Python, so porting first meant building it
once.

The CLI, the `.meta/status` semantics and the on-disk layout were the contract
through the port, and all three are unchanged — `run.env` deliberately stayed
`key=value` rather than becoming JSON, since changing it would have broken both the
on-disk contract and every assertion in the end-to-end suite, turning a verifiable
rewrite into an unverifiable one. Still on the list: JSON manifests, parallel repo
syncs with aggregated status, retention by age as well as count. (Diffing two
snapshots' package sets was on this list; `.meta/rpms.list` made it a `diff`.)
