#!/usr/bin/env python3
"""Run pytest while requiring execution (including collection) of selected paths."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest


class RequiredCoverage:
    def __init__(self, paths):
        self.paths = paths
        self.executed = set()
        self.skipped = set()

    def matches(self, nodeid, path):
        return nodeid == path or nodeid.startswith(path + "/") or nodeid.startswith(path + "::")

    def pytest_runtest_logreport(self, report):
        if report.when == "call" and not report.skipped:
            self.executed.add(report.nodeid)
        if report.skipped:
            self.skipped.add(report.nodeid)

    def pytest_collectreport(self, report):
        if report.skipped:
            self.skipped.add(report.nodeid)

    def summary(self):
        return {
            "required": self.paths,
            "executed": {path: sum(self.matches(node, path) for node in self.executed)
                         for path in self.paths},
            "skipped": sorted(node for node in self.skipped
                              if any(self.matches(node, path) for path in self.paths)),
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require", action="append", required=True, help="required pytest path, repeatable")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    paths = [Path(path).as_posix().rstrip("/") for path in args.require]
    if any(Path(path).is_absolute() or ".." in Path(path).parts for path in paths):
        parser.error("required paths must be relative to the test working directory")
    pytest_args = args.pytest_args
    if pytest_args[:1] == ["--"]:
        pytest_args = pytest_args[1:]
    plugin = RequiredCoverage(paths)
    status = int(pytest.main(pytest_args, plugins=[plugin]))
    report = plugin.summary()
    report["pytest_exit_code"] = status
    report["passed"] = status == 0 and all(report["executed"].values()) and not report["skipped"]
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    if not report["passed"]:
        print("Required test coverage failed: " + json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else status or 1


if __name__ == "__main__":
    raise SystemExit(main())
