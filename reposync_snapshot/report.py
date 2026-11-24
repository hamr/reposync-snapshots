"""The reports printed when a snapshot is already complete, or was left broken.

Wording and layout are part of the contract -- tests/smoke.sh greps both -- so these
render the same text the shell version did, down to the 11-space log-tail indent.
"""

from .snapshot import STATUS_IN_PROGRESS, Snapshot, count_rpms

TAIL_INDENT = " " * 11
TAIL_LINES = 5


def report_complete(snap: Snapshot) -> str:
    built = snap.env_get("finished") or "unknown"
    count = snap.env_get("rpms") or str(count_rpms(snap.path))
    return (
        f"Snapshot {snap.repoid}/{snap.snap_id} is already complete -- nothing to do.\n"
        f"  built: {built}\n"
        f"  rpms:  {count}\n"
        f"  path:  {snap.path}\n"
        f"\nRebuild it anyway with --force.\n"
    )


def report_failure(snap: Snapshot, state: str, prog: str) -> str:
    when = snap.env_get("started")
    stage = snap.env_get("failed_stage")
    rc = snap.env_get("failed_exit")
    seed = snap.env_get("seed")

    if state == STATUS_IN_PROGRESS:
        head = (
            f"Snapshot {snap.repoid}/{snap.snap_id} was INTERRUPTED "
            f"(no process holds the lock).\n"
        )
        # A killed run never reaches the failure trap, so fall back to the last
        # stage it managed to record.
        stage = stage or snap.env_get("stage")
    else:
        head = f"Snapshot {snap.repoid}/{snap.snap_id} FAILED.\n"

    exit_part = f"    exit: {rc}" if rc else ""
    out = [
        head,
        f"  when:  {when or 'unknown'}\n",
        f"  stage: {stage or 'unknown'}{exit_part}\n",
        f"  seed:  {seed or 'none'}\n",
    ]

    log = snap.meta / ("createrepo.log" if stage == "createrepo" else "reposync.log")
    try:
        content = log.read_text()
    except OSError:
        content = ""
    if content:
        out.append(f"  log:   {log}\n")
        out.append("  tail:\n")
        for line in content.splitlines()[-TAIL_LINES:]:
            out.append(f"{TAIL_INDENT}{line}\n")

    out.append(f"""
How to proceed:
  fix the error above, then resume:  {prog} --retry -s {snap.snap_id} {snap.repoid}
                                     (packages already downloaded here are kept)
  discard and rebuild this ID:       {prog} --force -s {snap.snap_id} {snap.repoid}
  abandon it and take a new ID:      {prog} {snap.repoid}
""")
    return "".join(out)
