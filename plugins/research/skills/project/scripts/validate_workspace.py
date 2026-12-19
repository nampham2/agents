#!/usr/bin/env python3
"""Validate an agentic workspace project without mutating it."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from workspace_invocations import Invocation
from workspace_lib import launcher_version_warning, validate_project


def main() -> int:
    parser = argparse.ArgumentParser(prog="research-validate", description=__doc__)
    parser.add_argument("project_directory", type=Path)
    parser.add_argument(
        "--close",
        action="store_true",
        help="Enforce completion invariants (workflow readiness groups these findings as advisory output)",
    )
    parser.add_argument(
        "--check-index",
        action="store_true",
        help="Require the parent workspace INDEX.md to match canonical project state",
    )
    report_options = parser.add_mutually_exclusive_group()
    report_options.add_argument(
        "--report",
        action="store_true",
        help="Also check artifacts/report.md and artifacts/report.html against the report contract",
    )
    report_options.add_argument(
        "--report-format",
        choices=("markdown", "html", "both"),
        help="Require and check only the selected report format(s)",
    )
    parser.add_argument(
        "--report-profile", choices=("concise", "execution"),
        help="concise omits task-graph accounting; execution retains the legacy report contract",
    )
    parser.add_argument(
        "--allow-legacy-close",
        action="store_true",
        help="Acknowledge the limited guarantees of closing an unmigrated schema-v1 project",
    )
    args = parser.parse_args()
    skew = launcher_version_warning()
    if skew:
        print(f"WARNING: {skew}", file=sys.stderr)

    # Logged like `research-project` calls, so a retro sees validation runs and what they found.
    invocation = Invocation("research-validate", args, command="validate", action="close" if args.close else "")
    try:
        report = validate_project(
            args.project_directory,
            close=args.close,
            check_index=args.check_index,
            check_report=args.report,
            report_format=args.report_format,
            report_profile=args.report_profile,
            allow_legacy_close=args.allow_legacy_close,
        )
    except Exception as error:
        invocation.record(1, error)
        raise
    for warning in report.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if report.errors:
        for error in report.errors:
            print(f"ERROR: {error}", file=sys.stderr)
        invocation.record(1)
        return 1

    print(f"Workspace valid: {args.project_directory.expanduser().resolve()}")
    invocation.record(0)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
