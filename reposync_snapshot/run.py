"""The linear run flow: preflight, lock, seed, sync, publish, prune.

Split out from cli.py, which the plan had holding both.  Parsing plus the verbatim
usage text is already ~200 lines, and the flow will be more than that again, so they
are better apart.
"""

from .cli import Options


def run(opts: Options, prog: str) -> int:
    raise NotImplementedError("run flow lands in the next steps of the port")
