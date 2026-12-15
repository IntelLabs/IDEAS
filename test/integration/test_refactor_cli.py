#
# Copyright (C) 2026 Intel Corporation
#
# SPDX-License-Identifier: Apache-2.0
#

import json
from pathlib import Path

import pytest
from conftest import BUILD_ENV

from ideas.convert_tests import convert_tests_for_exec
from ideas import supervise
from ideas import refactor as refactor_mod
from ideas.codex import CodexResult
from ideas.gates import Baseline, check_tests
from ideas.model import ModelConfig
from ideas.refactor import (
    RefactorConfig,
    RefactorWorkspace,
    check_api,
    check_direction,
    setup,
)
from ideas.supervise import JudgeConfig

_ECHO = """\
#![forbid(unsafe_code)]

pub fn main() {
    println!("{}", std::env::args().skip(1).collect::<Vec<_>>().join(" "));
}
"""

_ADAPTER = """\
#![forbid(unsafe_code)]

pub fn main() {
    driver_ox::run(std::env::args().skip(1));
}
"""

_IMPLEMENTATION = """\
#![forbid(unsafe_code)]

pub fn run(args: impl Iterator<Item = String>) {
    println!("{}", args.collect::<Vec<_>>().join(" "));
}
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _package(name: str, extra: str = "") -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2024"\n{extra}'


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch) -> RefactorWorkspace:
    for name, value in BUILD_ENV.items():
        monkeypatch.setenv(name, value)
    members = '["driver-sys", "driver-rs"]'
    _write(tmp_path / "Cargo.toml", f'[workspace]\nresolver = "3"\nmembers = {members}\n')
    _write(tmp_path / "driver-sys" / "Cargo.toml", _package("driver-sys"))
    _write(tmp_path / "driver-sys" / "src" / "lib.rs", "")
    bins = '\n[[bin]]\nname = "driver"\npath = "src/main.rs"\n'
    dev = '\n[dev-dependencies]\nassert_cmd = "2"\npredicates = "3"\n'
    _write(tmp_path / "driver-rs" / "Cargo.toml", _package("driver-rs", bins + dev))
    _write(tmp_path / "driver-rs" / "src" / "lib.rs", _ECHO)
    _write(
        tmp_path / "driver-rs" / "src" / "main.rs",
        "#![forbid(unsafe_code)]\n\nuse driver_rs::main;\n",
    )

    vectors = []
    for name, stdout in [
        ("hello", {"pattern": "hello\n"}),
        ("hello_regex", {"pattern": "^hel+o", "is_regex": True}),
    ]:
        vector = tmp_path / "test_vectors" / f"{name}.json"
        _write(vector, json.dumps({"argv": ["hello"], "stdout": stdout}))
        vectors.append(vector)
    _write(
        tmp_path / "driver-rs" / "tests" / "io.rs",
        convert_tests_for_exec(vectors, ["driver"]),
    )
    return RefactorWorkspace.open(tmp_path / "driver-rs" / "Cargo.toml")


def test_cli_harness_runs_the_rs_binary_through_the_adapter(
    workspace: RefactorWorkspace,
) -> None:
    baseline = setup(workspace, RefactorConfig())

    assert baseline == Baseline(frozenset({"test_case_hello", "test_case_hello_regex"}))
    assert workspace.tested == workspace.compatibility
    assert not (workspace.implementation / "tests").exists()
    assert "[[bin]]" not in (workspace.implementation / "Cargo.toml").read_text()
    assert "driver-ox" in (workspace.compatibility / "Cargo.toml").read_text()

    (workspace.compatibility / "src" / "lib.rs").write_text(_ADAPTER)
    (workspace.implementation / "src" / "lib.rs").write_text(_IMPLEMENTATION)
    assert check_api(workspace) == ""
    assert check_direction(workspace) == ""
    assert check_tests(workspace.tested / "Cargo.toml", "io", baseline) == ""

    broken = _IMPLEMENTATION.replace('.join(" ")', '.join(" ").to_uppercase()')
    (workspace.implementation / "src" / "lib.rs").write_text(broken)
    assert "2/2 baseline test(s)" in check_tests(
        workspace.tested / "Cargo.toml", "io", baseline
    )


@pytest.mark.parametrize("custom", [False, True])
def test_judge_loop_with_real_cargo_checks_and_resume(workspace, monkeypatch, custom) -> None:
    if custom:
        workspace = RefactorWorkspace.open(
            workspace.compatibility / "Cargo.toml",
            workspace.root / "nested/engine/Cargo.toml",
            workspace.compatibility / "Cargo.toml",
        )
    cfg = RefactorConfig(
        cargo_toml=workspace.compatibility / "Cargo.toml",
        implementation=workspace.implementation / "Cargo.toml",
        test_cargo_toml=workspace.tested / "Cargo.toml",
        model=ModelConfig(name="worker"),
        judge=JudgeConfig(model=ModelConfig(name="judge")),
    )
    calls = []

    def run(prompt, runner, model, root, schema, **kwargs):
        calls.append(model.name)
        if model.name == "worker":
            implementation = workspace.implementation.name.replace("-", "_")
            (workspace.compatibility / "src/lib.rs").write_text(
                _ADAPTER.replace("driver_ox", implementation)
            )
            (workspace.implementation / "src/lib.rs").write_text(_IMPLEMENTATION)
            answer = {"summary": "Moved output into implementation"}
        else:
            answer = {
                "decision": "accept",
                "status": "complete" if len(calls) >= 3 else "continue",
                "evidence": "Inspected the compatibility entrypoint and output routine",
                "assignment": "Move command output into the implementation crate",
                "acceptance": ["Compatibility main delegates and preserves output"],
                "branch": "output",
                "progress": {"done": 1, "total": 1},
                "summary": "Reviewed implementation",
            }
        return CodexResult(json.dumps(answer), {"cost": 0.1}, "", "")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    result = refactor_mod.refactor(cfg)
    assert result.status == "complete"
    assert calls == ["judge", "worker", "judge"]
    assert check_api(workspace) == ""
    assert check_direction(workspace) == ""
    assert refactor_mod.refactor(cfg).status == "complete"
    assert calls == ["judge", "worker", "judge", "judge"]


def test_custom_compatibility_and_test_crates_preserve_library_behavior(
    tmp_path, monkeypatch
) -> None:
    for name, value in BUILD_ENV.items():
        monkeypatch.setenv(name, value)
    _write(
        tmp_path / "Cargo.toml", '[workspace]\nresolver = "3"\nmembers = ["api", "harness"]\n'
    )
    _write(tmp_path / "api/Cargo.toml", _package("public-api"))
    _write(
        tmp_path / "api/src/lib.rs",
        "pub fn add(left: i32, right: i32) -> i32 { left + right }\n",
    )
    _write(
        tmp_path / "harness/Cargo.toml",
        _package("harness", '\n[dependencies]\npublic-api = { path = "../api" }\n'),
    )
    _write(tmp_path / "harness/src/lib.rs", "pub use public_api::add;\n")
    _write(
        tmp_path / "harness/tests/io.rs",
        "#[test]\nfn addition() { assert_eq!(harness::add(2, 3), 5); }\n",
    )
    workspace = RefactorWorkspace.open(
        tmp_path / "api/Cargo.toml",
        tmp_path / "engine/Cargo.toml",
        tmp_path / "harness/Cargo.toml",
    )
    baseline = setup(workspace, RefactorConfig())
    assert baseline.passing == frozenset({"addition"})
    (workspace.compatibility / "src/lib.rs").write_text(
        "pub fn add(left: i32, right: i32) -> i32 { engine::sum(left, right) }\n"
    )
    (workspace.implementation / "src/lib.rs").write_text(
        "pub fn sum(left: i32, right: i32) -> i32 { left + right }\n"
    )
    assert check_api(workspace) == ""
    assert check_direction(workspace) == ""
    assert check_tests(workspace.tested / "Cargo.toml", "io", baseline) == ""
