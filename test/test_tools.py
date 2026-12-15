from pathlib import Path

from ideas.tools import VCS, Crate


def _crate() -> Crate:
    crate = Crate.__new__(Crate)
    crate.cargo_toml = Path("/workspace/Cargo.toml")
    crate.jobs = 2
    crate.metadata = {"workspace_root": "/workspace"}
    crate.vcs = VCS(repo_dir=Path("/workspace"), vcs="none")
    return crate


def test_cargo_test_builds_before_running_with_separate_output(monkeypatch):
    crate = _crate()
    monkeypatch.setattr(crate, "_cargo_env", lambda: {"RUSTFLAGS": "-C opt-level=1"})
    calls = []
    results = iter(
        [
            (True, "build stdout", "build stderr", 0),
            (True, '{"type":"test"}\n', "test stderr", 0),
        ]
    )

    def run_subprocess(cmd, env, cwd):
        assert cwd == Path("/workspace")
        calls.append((cmd, env))
        return next(results)

    monkeypatch.setattr("ideas.tools.run_subprocess", run_subprocess)

    result = crate.cargo_test("integration", skip=["ignored"], message_format="libtest-json")

    assert result == (True, '{"type":"test"}\n', "build stderr\ntest stderr", 0)
    assert len(calls) == 2
    build_cmd, build_env = calls[0]
    run_cmd, run_env = calls[1]
    assert "--no-run" in build_cmd
    assert "--no-run" not in run_cmd
    assert "--message-format" not in build_cmd
    assert "--message-format" in run_cmd
    assert build_cmd[build_cmd.index("-E") + 1] == run_cmd[run_cmd.index("-E") + 1]
    assert "NEXTEST_EXPERIMENTAL_LIBTEST_JSON" not in build_env
    assert run_env["NEXTEST_EXPERIMENTAL_LIBTEST_JSON"] == "1"


def test_cargo_test_does_not_run_tests_after_build_failure(monkeypatch):
    crate = _crate()
    monkeypatch.setattr(crate, "_cargo_env", lambda: {})
    calls = []

    def run_subprocess(cmd, env, cwd):
        calls.append(cmd)
        return False, "", "compile failed", 101

    monkeypatch.setattr("ideas.tools.run_subprocess", run_subprocess)

    result = crate.cargo_test("integration")

    assert result == (False, "", "compile failed", 101)
    assert len(calls) == 1
    assert "--no-run" in calls[0]


def test_cargo_test_build_only_runs_once(monkeypatch):
    crate = _crate()
    monkeypatch.setattr(crate, "_cargo_env", lambda: {})
    calls = []

    def run_subprocess(cmd, env, cwd):
        calls.append(cmd)
        return True, "", "", 0

    monkeypatch.setattr("ideas.tools.run_subprocess", run_subprocess)

    result = crate.cargo_test("integration", build_only=True)

    assert result == (True, "", "", 0)
    assert len(calls) == 1
    assert "--no-run" in calls[0]
