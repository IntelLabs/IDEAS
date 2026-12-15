import os
import json
import shutil
import subprocess
from typing import Literal
from pathlib import Path

import pytest
from hydra import compose, initialize
from omegaconf import OmegaConf

from ideas import supervise
from ideas import refactor as refactor_mod
from ideas.codex import CodexResult
from ideas.gates import Baseline, check_tests
from ideas.model import ModelConfig, UsageTracker
from ideas.refactor import (
    RefactorConfig,
    RefactorTask,
    RefactorWorkspace,
    check_api,
    check_direction,
)
from ideas.supervise import CheckConfig, JudgeConfig, snapshot


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _package(name: str) -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2024"\n'


@pytest.fixture
def workspace(tmp_path: Path) -> RefactorWorkspace:
    _write(tmp_path / "Cargo.toml", '[workspace]\nmembers = ["driver-rs", "driver-ox"]\n')
    for name in ("driver-rs", "driver-ox"):
        _write(tmp_path / name / "Cargo.toml", _package(name))
    _write(tmp_path / "driver-rs/src/lib.rs", "pub fn value() -> i32 { 1 }\n")
    _write(tmp_path / "driver-rs/tests/io.rs", "#[test]\nfn preserved() {}\n")
    _write(tmp_path / "driver-ox/src/lib.rs", "")
    workspace = RefactorWorkspace.open(tmp_path / "driver-rs/Cargo.toml")
    shutil.copytree(workspace.compatibility, workspace.original)
    return workspace


@pytest.fixture
def cfg(workspace: RefactorWorkspace) -> RefactorConfig:
    return RefactorConfig(
        cargo_toml=workspace.compatibility / "Cargo.toml",
        model=ModelConfig(name="worker"),
        judge=JudgeConfig(model=ModelConfig(name="judge")),
    )


def _judgment(decision: str = "accept", status: str = "continue") -> dict:
    return {
        "decision": decision,
        "status": status,
        "evidence": "driver-rs/src/lib.rs still owns the algorithm",
        "assignment": "Move the algorithm into the implementation crate",
        "acceptance": ["Compatibility function delegates to the implementation crate"],
        "branch": "move-algorithm",
        "progress": {"done": 0, "total": 1},
        "summary": "Migration requires another assignment",
    }


def _result(
    answer: dict,
    cost: float = 0.1,
    exit_code: int | Literal["timeout"] = 0,
    thread: str = "",
) -> CodexResult:
    return CodexResult(
        json.dumps(answer), {"cost": cost}, "", "", exit_code=exit_code, thread_id=thread
    )


def _loop(workspace: RefactorWorkspace, cfg: RefactorConfig):
    task = RefactorTask(workspace, cfg, Baseline(frozenset({"preserved"})))
    return supervise.iterate(task, cfg)


def _call(workspace: RefactorWorkspace, cfg: RefactorConfig, *args):
    return supervise._call(RefactorTask(workspace, cfg), cfg, *args)


# Regenerate after an intended prompt change with UPDATE_GOLDEN=1
def test_prompts_match_golden(monkeypatch, workspace, cfg) -> None:
    failing = iter([{}, {"tests": "broken_marker"}, {}, {}])
    monkeypatch.setattr(refactor_mod, "gates", lambda *args: next(failing))
    revise = {**_judgment("revise"), "evidence": "lib.rs:1 misses a case", "branch": ""}
    reviews = iter([_judgment(), _judgment(), revise, _judgment(status="complete")])
    source = workspace.implementation / "src/lib.rs"
    prompts = []

    def run(prompt, runner, model, root, schema, **kwargs):
        prompts.append(f"===== {model.name} =====\n{prompt}\n")
        if model.name == "judge":
            return _result(next(reviews))
        source.write_text(source.read_text() + f"turn {len(prompts)}\n")
        return _result({"summary": "done"}, thread="session-1")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert _loop(workspace, cfg).status == "complete"
    text = "".join(prompts).replace(str(workspace.root), "<root>")
    text = text.replace(workspace.scratch.name, "<key>")
    golden = Path(__file__).parent / "data" / "refactor_prompts.txt"
    if os.environ.get("UPDATE_GOLDEN"):
        golden.parent.mkdir(exist_ok=True)
        golden.write_text(text)
    assert text == golden.read_text()


@pytest.mark.parametrize("sandbox", [None, "danger-full-access"])
def test_config_has_independent_models_and_default_judge_sandbox(
    sandbox, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with initialize(version_base=None):
        composed = compose(
            config_name="refactor",
            overrides=[
                "model.name=worker",
                "judge.model.name=judge",
                "model.reasoning_effort=low",
                "judge.model.reasoning_effort=high",
                *(
                    [f"codex.sandbox={sandbox}", f"judge.codex.sandbox={sandbox}"]
                    if sandbox
                    else []
                ),
                "cargo_toml=driver-rs/Cargo.toml",
            ],
        )
    cfg = OmegaConf.to_object(composed)
    assert isinstance(cfg, RefactorConfig)
    assert cfg.model.name == "worker"
    assert cfg.judge.model.name == "judge"
    assert cfg.judge.codex.sandbox == (
        sandbox or os.environ.get("IDEAS_CODEX_SANDBOX", "read-only")
    )
    assert cfg.codex.sandbox == (
        sandbox or os.environ.get("IDEAS_CODEX_SANDBOX", "workspace-write")
    )
    assert cfg.tests == "io"


def test_workspace_defaults_and_custom_crates(workspace: RefactorWorkspace) -> None:
    assert workspace.implementation.name == "driver-ox"
    assert workspace.tested == workspace.compatibility
    _write(workspace.root / "driver-ffi/Cargo.toml", _package("driver-ffi"))
    configured = RefactorWorkspace.open(
        workspace.compatibility / "Cargo.toml",
        workspace.root / "nested/engine/Cargo.toml",
        workspace.compatibility / "Cargo.toml",
    )
    assert configured.implementation == workspace.root / "nested/engine"
    assert configured.tested == workspace.compatibility
    automatic = RefactorWorkspace.open(workspace.compatibility / "Cargo.toml")
    assert automatic.tested.name == "driver-ffi"


@pytest.mark.parametrize("destination", ["driver-rs", "driver-rs/inner", ".."])
def test_workspace_rejects_overlapping_or_external_crates(workspace, destination) -> None:
    with pytest.raises(ValueError):
        RefactorWorkspace.open(
            workspace.compatibility / "Cargo.toml",
            workspace.root / destination / "Cargo.toml",
        )


def test_api_allows_bodies_but_not_signatures_or_attributes(workspace) -> None:
    source = workspace.compatibility / "src/lib.rs"
    source.write_text("pub fn value() -> i32 { driver_ox::value() }\n")
    assert not check_api(workspace)
    source.write_text("pub fn value() -> u32 { 1 }\n")
    assert "current API" in check_api(workspace)
    source.write_text('#[cfg(feature = "hidden")]\npub fn value() -> i32 { 1 }\n')
    assert check_api(workspace)


def test_api_ignores_parameter_bindings_but_not_types(workspace) -> None:
    original = workspace.original / "src/lib.rs"
    source = workspace.compatibility / "src/lib.rs"
    original.write_text(
        "pub fn step(out: &mut i32, mut p: i32, (a, b): (u8, u8)) -> i32 { p }\n"
        "pub struct S;\n"
        "impl S { pub fn take(mut self) {} pub fn edit(self: &mut Self) {} }\n"
    )
    source.write_text(
        "pub fn step(_out: &mut i32, pos: i32, _: (u8, u8)) -> i32 { pos }\n"
        "pub struct S;\n"
        "impl S { pub fn take(self) {} pub fn edit(self: &mut Self) {} }\n"
    )
    assert not check_api(workspace)
    for old, new in (
        ("out: &mut i32", "out: &i32"),
        ("take(mut self)", "take(&mut self)"),
        ("self: &mut Self", "this: &mut Self"),
    ):
        source.write_text(original.read_text().replace(old, new))
        assert "current API" in check_api(workspace), new


def test_api_checks_nested_types_reexports_and_parse_errors(workspace) -> None:
    text = "pub mod nested { pub struct Value { pub field: i32 } }\npub use nested::Value;\n"
    source = workspace.compatibility / "src/lib.rs"
    original = workspace.original / "src/lib.rs"
    original.write_text(text)
    source.write_text(text)
    assert not check_api(workspace)
    source.write_text(text.replace("field: i32", "field: u32"))
    assert check_api(workspace)
    source.write_text("pub fn invalid(")
    assert "Cannot parse" in check_api(workspace)


def test_original_trait_implementations_are_preserved_but_new_ones_allowed(workspace) -> None:
    text = "pub struct Value;\nimpl Default for Value { fn default() -> Self { Value } }\n"
    original = workspace.original / "src/lib.rs"
    source = workspace.compatibility / "src/lib.rs"
    original.write_text(text)
    source.write_text(text.replace("{ Value }", "{ Self }"))
    assert not check_api(workspace)
    source.write_text("pub struct Value;\n")
    assert "trait implementations" in check_api(workspace)
    source.write_text(text + "impl Clone for Value { fn clone(&self) -> Self { Value } }\n")
    assert not check_api(workspace)


@pytest.mark.parametrize("final", ["complete", "blocked"])
def test_git_keeps_tasks_on_branches_and_squashes_when_done(
    monkeypatch, workspace, cfg, final
) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(workspace.root), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    _write(workspace.root / ".gitignore", "target/\n")
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("config", "commit.gpgsign", "false")
    git("add", "-A")
    git("commit", "-q", "-m", "Translated")
    cfg.vcs = "git"
    monkeypatch.setattr(refactor_mod, "gates", lambda *args: {})
    reviews = iter(
        [
            {**_judgment(), "branch": "First Step!"},
            {**_judgment("reject"), "branch": "second-step"},
            _judgment(status=final),
        ]
    )
    workers = 0

    def run(prompt, runner, model, root, schema, **kwargs):
        nonlocal workers
        if model.name == "judge":
            return _result(next(reviews))
        workers += 1
        (workspace.implementation / "src/lib.rs").write_text(f"candidate {workers}")
        return _result({"summary": f"wrote candidate {workers}"})

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert _loop(workspace, cfg).status == final
    started = "Round 0: judge accepted candidate, continue, 0/1 done"
    first = "refactor-task/driver-ox/01-first-step"
    assert git("log", "--format=%s", first).splitlines()[:3] == [
        "Round 1: judge rejected candidate, continue, 0/1 done",
        "Round 1: worker finished",
        started,
    ]
    assert git("show", f"{first}:driver-ox/src/lib.rs") == "candidate 1"
    second = "refactor-task/driver-ox/02-second-step"
    assert git("log", "--format=%s", second).splitlines()[:3] == [
        f"Round 2: judge accepted candidate, {final}, 0/1 done",
        "Round 2: worker finished",
        started,
    ]
    assert [
        author.split("/")[0] for author in git("log", "--format=%an", second).splitlines()[:3]
    ] == ["judge", "worker", "judge"]
    assert "wrote candidate 2" in git("log", "-1", "--format=%B", f"{second}~1")
    branch = "refactor/driver-ox"
    assert git("log", "--format=%s", branch).splitlines() == [
        "Task 02 (second-step): accepted, 0/1 done",
        started,
        "Set up refactoring `driver-rs` into `driver-ox`",
        "Translated",
    ]
    assert git("show", f"{branch}:driver-ox/src/lib.rs") == "candidate 2"
    assert git("symbolic-ref", "--short", "HEAD") == "main"
    squashed = git("log", "--format=%s", "main").splitlines()
    assert squashed[0].startswith("Refactored `driver-rs` into `driver-ox`")
    assert squashed[1:] == ["Translated"]
    git("diff", "--quiet", "HEAD")


@pytest.mark.parametrize("judge", [False, True])
def test_agent_cannot_modify_protected_inputs(monkeypatch, workspace, cfg, judge) -> None:
    original = snapshot(workspace.root)

    def run(*args, **kwargs):
        (workspace.compatibility / "tests/io.rs").write_text("tampered")
        _write(workspace.root / "other/new.rs", "tampered")
        (workspace.original / "src/lib.rs").write_text("tampered")
        return _result(_judgment())

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    with pytest.raises(RuntimeError, match="protected inputs"):
        _call(workspace, cfg, "prompt", judge, 1, UsageTracker())
    assert snapshot(workspace.root) == original
    assert "pub fn value" in (workspace.original / "src/lib.rs").read_text()


def test_worker_may_update_derived_cargo_lockfile(monkeypatch, workspace, cfg) -> None:
    def run(*args, **kwargs):
        (workspace.root / "Cargo.lock").write_text("generated lockfile")
        return _result({"summary": "done"})

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    _call(workspace, cfg, "prompt", False, 1, UsageTracker())
    assert (workspace.root / "Cargo.lock").read_text() == "generated lockfile"


@pytest.mark.parametrize("new_failure", [False, True])
def test_baseline_failures_do_not_hide_new_test_failures(
    monkeypatch, workspace, new_failure
) -> None:
    events = [
        {"type": "test", "name": "passing", "event": "ok"},
        {"type": "test", "name": "already_failing", "event": "failed"},
    ]
    if new_failure:
        events.append({"type": "test", "name": "new_failure", "event": "failed"})
    monkeypatch.setattr(
        refactor_mod.Crate,
        "cargo_test",
        lambda *args, **kwargs: (False, "\n".join(map(json.dumps, events)), "failure", 100),
    )
    baseline = Baseline(frozenset({"passing"}), frozenset({"already_failing"}))
    assert (
        bool(check_tests(workspace.tested / "Cargo.toml", "test_cases", baseline))
        == new_failure
    )


def test_test_failures_report_names_and_output_not_json(monkeypatch, workspace) -> None:
    events = [
        {"type": "test", "name": "io$broken", "event": "failed", "stdout": "panicked at boom"},
        {"type": "test", "name": "io$old", "event": "failed", "stdout": "old failure"},
    ]
    monkeypatch.setattr(
        refactor_mod.Crate,
        "cargo_test",
        lambda *args, **kwargs: (False, "\n".join(map(json.dumps, events)), "1 failed", 100),
    )
    problem = check_tests(
        workspace.tested / "Cargo.toml",
        "io",
        Baseline(frozenset({"broken"}), frozenset({"old"})),
    )
    assert problem.startswith("1/1 baseline test(s) no longer pass: broken")
    assert "--- broken ---\npanicked at boom" in problem
    assert "1 failed" in problem
    assert "old failure" not in problem and '"type"' not in problem


def test_failed_setup_restores_original_workspace(monkeypatch, workspace, cfg) -> None:
    shutil.rmtree(workspace.original)
    saved = snapshot(workspace.root)
    monkeypatch.setattr(refactor_mod.Crate, "cargo_fmt", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(refactor_mod.Crate, "cargo_build", lambda *args, **kwargs: (True, ""))
    output = json.dumps({"type": "test", "name": "passing", "event": "ok"})
    monkeypatch.setattr(
        refactor_mod.Crate, "cargo_test", lambda *args, **kwargs: (True, output, "", 0)
    )
    cfg.checks = [CheckConfig(command=["required-check"])]
    monkeypatch.setattr(refactor_mod, "run_check", lambda *args: "failed check")
    with pytest.raises(RuntimeError, match="failed check"):
        refactor_mod.setup(workspace, cfg)
    assert snapshot(workspace.root) == saved
    assert not workspace.original.exists()


@pytest.mark.parametrize("reverse", [False, True])
def test_dependency_direction_includes_transitive_dependencies(
    monkeypatch, workspace, reverse
) -> None:
    def dependency(package):
        return {"pkg": package, "dep_kinds": [{"kind": None}]}

    metadata = {
        "packages": [
            {"manifest_path": str(workspace.compatibility / "Cargo.toml"), "id": "compat"},
            {"manifest_path": str(workspace.implementation / "Cargo.toml"), "id": "impl"},
        ],
        "resolve": {
            "nodes": [
                {"id": "compat", "deps": [dependency("impl")]},
                {"id": "impl", "deps": [dependency("middle")]},
                {"id": "middle", "deps": [dependency("compat")] if reverse else []},
            ]
        },
    }
    monkeypatch.setattr(refactor_mod.Crate, "metadata", property(lambda self: metadata))
    assert bool(check_direction(workspace)) == reverse
