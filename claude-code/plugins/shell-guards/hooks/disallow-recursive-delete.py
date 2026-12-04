#!/usr/bin/env python3
"""Thin shim delegating to the compiled shell-guards binary via run-guards.sh."""
import os
import sys

here = os.path.dirname(os.path.realpath(__file__))
os.execvp(
    "bash",
    [
        "bash",
        os.path.join(here, "run-guards.sh"),
        "disallow-recursive-delete.py",
        *sys.argv[1:],
    ],
)
