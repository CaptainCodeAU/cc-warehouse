"""`python -m cc_warehouse.ssh_relay ...`: ssh, with one word of rsync's put right.

A Mac's own rsync asks a server for `--relative` when it is given a list of files. The
server's checker (rrsync 3.5.0) knows that only by its short name, `-R`, and refuses the
long one. Every other word goes on as it came, so a refusal is still the server's own.
"""

import os
import sys


def words(args: list[str]) -> list[str]:
    return ["-R" if one == "--relative" else one for one in args]


if __name__ == "__main__":
    os.execvp("ssh", ["ssh", *words(sys.argv[1:])])
