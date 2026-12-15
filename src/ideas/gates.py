#
# Copyright (C) 2026 Intel Corporation
#
# SPDX-License-Identifier: Apache-2.0
#

import json
from pathlib import Path
from dataclasses import dataclass

from ideas.oracle import extract_test_events
from ideas.supervise import CheckConfig, _tail
from ideas.tools import Crate, run_subprocess


@dataclass(frozen=True)
class Baseline:
    passing: frozenset[str]
    failing: frozenset[str] = frozenset()


def check_build(cargo_toml: Path) -> str:
    try:
        ok, output = Crate(cargo_toml).cargo_build()
    except ValueError as error:
        ok, output = False, str(error)
    return "" if ok else _tail(output)


def check_fmt(cargo_toml: Path) -> str:
    ok, output = Crate(cargo_toml).cargo_fmt(check=True)
    return "" if ok else _tail(output)


def check_tests(cargo_toml: Path, tests: str, baseline: Baseline) -> str:
    ok, output, error, code = Crate(cargo_toml).cargo_test(tests, message_format="libtest-json")
    events = extract_test_events(output)
    passing = {name for name, event in events.items() if event == "ok"}
    failing = {name for name, event in events.items() if event == "failed"}
    missing = sorted(baseline.passing - passing)
    if missing:
        summary = (
            f"{len(missing)}/{len(baseline.passing)} baseline test(s) no longer pass: "
            f"{', '.join(missing)}"
        )
    elif not ok and (not failing or failing - baseline.failing or code == "timeout"):
        summary = "Test execution timed out" if code == "timeout" else "Test execution failed"
    else:
        return ""
    report = [summary]
    captured = _captured(output)
    shown = [
        name for name in sorted(set(missing) | (failing - baseline.failing)) if name in captured
    ]
    for name in shown[:5]:
        report.append(f"--- {name} ---\n{_tail(captured[name].strip(), 3000)}")
    if len(shown) > 5:
        report.append(f"Output of {len(shown) - 5} more failing test(s) omitted.")
    if error.strip():
        report.append(f"--- cargo stderr ---\n{_tail(error.strip(), 4000)}")
    return "\n\n".join(report)


# The output libtest captured from each failing test, which holds its panic message
def _captured(output: str) -> dict[str, str]:
    captured = {}
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(event, dict)
            and event.get("type") == "test"
            and event.get("event") == "failed"
        ):
            name = str(event.get("name", "")).rsplit("$", 1)[-1].strip()
            captured[name] = str(event.get("stdout") or "")
    return captured


def run_check(root: Path, check: CheckConfig) -> str:
    if not check.command or check.timeout <= 0:
        raise ValueError("Checks need a command and a positive timeout")
    ok, output, error, code = run_subprocess(check.command, cwd=root, timeout=check.timeout)
    return "" if ok else f"Exit {code}: {_tail(output + error)}"
