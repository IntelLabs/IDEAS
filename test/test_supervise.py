import json
import shutil
import subprocess
from typing import Literal
from pathlib import Path
from collections.abc import Callable

import pytest

from ideas import supervise
from ideas.codex import CodexResult, _parse_events
from ideas.model import ModelConfig, UsageTracker
from ideas.supervise import JudgeConfig, SuperviseConfig, restore, snapshot, validate_judgment


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


# Workers may edit notes/; everything else is a protected input
class ToyTask:
    name = "toy"
    label = "notes"
    key = "key"
    role = "a toy note-writing task"
    rubric = "# Goal\n\nWrite every note."
    rules = "# Rules\n\n- Edit only `notes/`."
    progress = "how many (`done`) of the `total` notes are written."
    sessions: Literal["turn", "assignment"] = "assignment"

    def __init__(self, root: Path) -> None:
        self.root = root
        # Check name -> predicate returning a failure report, or "" when it passes
        self.checks: dict[str, Callable[[Path], str]] = {}

    def editable(self, key: str) -> bool:
        return key.startswith("notes/")

    def setup(self) -> None:
        pass

    def context(self) -> str:
        return "# Workspace\n\nNotes live in `notes/`."

    def gates(self) -> dict[str, str]:
        results = {name: check(self.root) for name, check in self.checks.items()}
        return {name: problem for name, problem in results.items() if problem}

    def started(self) -> tuple[str, list[str]]:
        return "Set up notes", []

    def finished(self) -> str:
        return "Wrote notes"


@pytest.fixture
def task(tmp_path: Path) -> ToyTask:
    _write(tmp_path / "notes/a.txt", "")
    _write(tmp_path / "protected.txt", "keep")
    return ToyTask(tmp_path)


@pytest.fixture
def note(task: ToyTask) -> Path:
    return task.root / "notes/a.txt"


@pytest.fixture
def cfg() -> SuperviseConfig:
    return SuperviseConfig(
        model=ModelConfig(name="worker"),
        judge=JudgeConfig(model=ModelConfig(name="judge")),
    )


def _judgment(decision: str = "accept", status: str = "continue") -> dict:
    return {
        "decision": decision,
        "status": status,
        "evidence": "notes/a.txt is empty",
        "assignment": "Write the first note",
        "acceptance": ["notes/a.txt is not empty"],
        "branch": "first-note",
        "progress": {"done": 0, "total": 1},
        "summary": "The note needs another assignment",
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


def _call(task: ToyTask, cfg: SuperviseConfig, *args):
    return supervise._call(task, cfg, *args)


@pytest.mark.parametrize(
    "judge,exit_code,invalid",
    [
        (False, 0, False),
        (False, "timeout", False),
        (True, 0, False),
        (True, 0, True),
        (True, 1, False),
    ],
)
def test_call_logs_individual_and_cumulative_usage(
    monkeypatch, task, cfg, caplog, judge, exit_code, invalid
) -> None:
    caplog.set_level("INFO", logger="ideas.supervise")
    monkeypatch.setattr(
        supervise,
        "run_codex_turn",
        lambda *args, **kwargs: _result({} if invalid else _judgment(), exit_code=exit_code),
    )
    tracker = UsageTracker()
    tracker.add("previous", {"cost": 0.25})
    if judge and (exit_code or invalid):
        with pytest.raises(RuntimeError if exit_code else ValueError):
            _call(task, cfg, "prompt", judge, 1, tracker)
    else:
        _call(task, cfg, "prompt", judge, 1, tracker)
    assert f"{'Judge' if judge else 'Worker'} call 1 [$0.100000" in caplog.text
    assert "total [$0.350000" in caplog.text


@pytest.mark.parametrize("sandbox", ["read-only", "danger-full-access"])
def test_judge_honors_configured_sandbox(monkeypatch, task, cfg, sandbox) -> None:
    monkeypatch.setenv("IDEAS_CODEX_SANDBOX", sandbox)
    cfg.judge.codex = JudgeConfig().codex
    assert cfg.judge.codex.sandbox == sandbox

    def run(prompt, runner, *args, **kwargs):
        assert runner.sandbox == sandbox
        return _result(_judgment())

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    _call(task, cfg, "prompt", True, 1, UsageTracker())


@pytest.mark.parametrize("judge", [False, True])
def test_agents_keep_scratch_but_only_workers_keep_sessions(
    monkeypatch, task, cfg, judge
) -> None:
    seen = {}

    def run(prompt, runner, model, root, schema, **kwargs):
        seen.update(kwargs, ephemeral=runner.ephemeral)
        return _result(_judgment(), thread="session")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    report = _call(task, cfg, "prompt", judge, 1, UsageTracker(), "previous")
    assert seen["scratch"] == task.root / "target/toy-agents/key" / (
        "judge" if judge else "worker"
    )
    assert not seen["scratch"].is_relative_to(supervise._scratch(task))
    assert seen["resume"] == "previous"
    assert seen["ephemeral"] == judge
    assert cfg.codex.ephemeral
    if not judge:
        assert report["thread"] == "session"


@pytest.mark.parametrize(
    "name,slug",
    [
        ("Lexer Primitives & Tokens!", "lexer-primitives-tokens"),
        ("../-.lock", "lock"),
        ("--", "task"),
        ("", "task"),
        ("x" * 39 + "-yz", "x" * 39),
    ],
)
def test_branch_slugs_are_safe_ref_components(name, slug) -> None:
    assert supervise._slug(name) == slug


# Counts from a real resumed `codex exec` thread, whose usage is a running total
def test_resumed_turn_is_charged_only_its_own_tokens() -> None:
    second = {
        "input_tokens": 23385,
        "cached_input_tokens": 11681,
        "cache_write_input_tokens": 11698,
        "output_tokens": 10,
        "reasoning_output_tokens": 0,
    }
    third = {
        "input_tokens": 35103,
        "cached_input_tokens": 23379,
        "cache_write_input_tokens": 11715,
        "output_tokens": 15,
        "reasoning_output_tokens": 0,
    }
    stdout = json.dumps({"type": "turn.completed", "usage": third})
    result = _parse_events(stdout, "worker", prior=second)
    assert result.thread_tokens == third
    assert result.usage["prompt_tokens"] == 11718
    assert result.usage["completion_tokens"] == 5
    assert result.usage["cached_input_tokens"] == 11698
    assert result.usage["cache_write_input_tokens"] == 17
    # A turn killed before it reported keeps the thread's earlier totals
    assert _parse_events("", "worker", prior=second).thread_tokens == second


def test_snapshot_restores_directory_replaced_by_file(task) -> None:
    saved = snapshot(task.root)
    shutil.rmtree(task.root / "notes")
    (task.root / "notes").write_text("replacement")
    restore(task.root, saved)
    assert snapshot(task.root) == saved


def test_snapshot_restores_added_deleted_and_symlink_files(task, note) -> None:
    link = task.root / "notes/link.txt"
    link.symlink_to("a.txt")
    saved = snapshot(task.root)
    note.unlink()
    link.unlink()
    link.write_text("changed")
    added = task.root / "notes/added.txt"
    added.write_text("added")
    restore(task.root, saved)
    assert note.read_text() == ""
    assert link.is_symlink()
    assert not added.exists()
    assert snapshot(task.root) == saved


@pytest.mark.parametrize(
    "field,value",
    [
        ("decision", "maybe"),
        ("status", "done"),
        ("summary", ""),
        ("evidence", ""),
        ("assignment", ""),
        ("branch", 1),
        ("acceptance", []),
        ("acceptance", [1]),
        ("progress", {"done": 2, "total": 1}),
        ("progress", {"done": -1, "total": 1}),
        ("progress", {"done": True, "total": 1}),
        ("progress", {"done": 0}),
        ("progress", {"converted": 0, "total": 1}),
    ],
)
def test_judgment_rejects_invalid_protocol(field, value) -> None:
    with pytest.raises(ValueError):
        validate_judgment({**_judgment(), field: value})


@pytest.mark.parametrize(
    "decision,status", [("reject", "complete"), ("revise", "complete"), ("revise", "blocked")]
)
def test_judgment_completes_only_accepted_and_revisions_continue(decision, status) -> None:
    with pytest.raises(ValueError):
        validate_judgment(_judgment(decision, status))


def test_prompts_combine_protocol_and_task_text(monkeypatch, task, cfg) -> None:
    reviews = iter([_judgment(), _judgment(status="complete")])
    prompts = {}

    def run(prompt, runner, model, root, schema, **kwargs):
        prompts.setdefault(model.name, prompt)
        if model.name == "judge":
            return _result(next(reviews))
        return _result({"summary": "done"})

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "complete"
    judge, worker = prompts["judge"], prompts["worker"]
    assert judge.startswith("You are the technical lead and judge of a toy note-writing task.")
    assert f"- `progress`: {task.progress}" in judge
    assert task.rubric in judge and task.rules not in judge
    assert worker.startswith("You are the implementation worker of a toy note-writing task.")
    assert task.rules in worker and task.rubric not in worker
    assert task.context() in judge and task.context() in worker


def test_judge_drives_worker_and_decides_completion(monkeypatch, task, cfg, note) -> None:
    calls = []

    def run(prompt, runner, model, root, schema, **kwargs):
        calls.append(model.name)
        if model.name == "worker":
            note.write_text("written")
            return _result({"summary": "implemented"})
        if len(calls) == 3:
            assert note.read_text() == "written"
        return _result(_judgment(status="complete" if len(calls) == 3 else "continue"))

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    result = supervise.iterate(task, cfg)
    assert result.status == "complete"
    assert result.rounds == 1
    assert calls == ["judge", "worker", "judge"]
    assert note.read_text() == "written"
    assert result.usage["judge"]["cost"] == pytest.approx(0.2)
    assert result.usage["worker"]["cost"] == pytest.approx(0.1)


def test_rejection_restores_checkpoint_before_next_assignment(
    monkeypatch, task, cfg, note
) -> None:
    reviews = iter([_judgment(), _judgment("reject"), _judgment(status="complete")])
    workers = 0

    def run(prompt, runner, model, root, schema, **kwargs):
        nonlocal workers
        if model.name == "judge":
            return _result(next(reviews))
        assert note.read_text() == ""
        assert kwargs["resume"] is None
        workers += 1
        note.write_text(f"candidate {workers}")
        return _result({"summary": "candidate"}, thread=f"session-{workers}")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "complete"
    assert note.read_text() == "candidate 2"


def test_revision_keeps_candidate_and_resumes_worker(monkeypatch, task, cfg, note) -> None:
    revise = {**_judgment("revise"), "evidence": "a.txt:1 misses a case", "branch": ""}
    reviews = iter([_judgment(), revise, _judgment(status="complete")])
    judges, workers = [], []

    def run(prompt, runner, model, root, schema, **kwargs):
        if model.name == "judge":
            judges.append(prompt)
            return _result(next(reviews))
        workers.append((prompt, kwargs["resume"], kwargs["prior"]))
        note.write_text(note.read_text() + f"turn {len(workers)}\n")
        result = _result({"summary": "done"}, thread="session-1")
        result.thread_tokens = {"output_tokens": 5 * len(workers)}
        return result

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "complete"
    assert note.read_text() == "turn 1\nturn 2\n"
    assert [resume for _, resume, _ in workers] == [None, "session-1"]
    assert [prior for _, _, prior in workers] == [None, {"output_tokens": 5}]
    assert "returned for revision" in workers[1][0]
    assert "a.txt:1 misses a case" in workers[1][0]
    assert "implementation worker" not in workers[1][0]
    assert "Changes since the previous review" not in judges[1]
    assert "Changes since the previous review" in judges[2]
    assert "+turn 2" in judges[2].split("Changes since the previous review")[1]


@pytest.mark.parametrize(
    "sessions,changed", [("assignment", False), ("assignment", True), ("turn", False)]
)
def test_worker_resumes_only_over_the_workspace_it_left(
    monkeypatch, task, cfg, note, sessions, changed
) -> None:
    # A check with a side effect stands in for anything that edits the workspace between turns
    def outside(root: Path) -> str:
        if changed and note.read_text():
            note.write_text(note.read_text() + "outside\n")
        return ""

    task.checks["outside"] = outside
    task.sessions = sessions
    revise = {**_judgment("revise"), "branch": ""}
    reviews = iter([_judgment(), revise, _judgment(status="complete")])
    workers = []

    def run(prompt, runner, model, root, schema, **kwargs):
        if model.name == "judge":
            return _result(next(reviews))
        workers.append((prompt, kwargs["resume"]))
        note.write_text(note.read_text() + "turn\n")
        return _result({"summary": "done"}, thread=f"session-{len(workers)}")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "complete"
    resumed = sessions == "assignment" and not changed
    assert workers[1][1] == ("session-1" if resumed else None)
    assert ("Prior work" in workers[1][0]) != resumed


def test_discarded_turn_starts_a_new_session(monkeypatch, task, cfg, note) -> None:
    revise = {**_judgment("revise"), "branch": ""}
    reviews = iter([_judgment(), revise, revise, _judgment(status="complete")])
    resumes = []

    def run(prompt, runner, model, root, schema, **kwargs):
        if model.name == "judge":
            return _result(next(reviews))
        resumes.append(kwargs["resume"])
        note.write_text(note.read_text() + "turn\n")
        if len(resumes) == 2:
            (task.root / "protected.txt").write_text("tampered")
        return _result({"summary": "done"}, thread=f"session-{len(resumes)}")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "complete"
    assert resumes == [None, "session-1", None]
    assert note.read_text() == "turn\nturn\n"


@pytest.mark.parametrize("final", ["complete", "blocked"])
def test_git_keeps_tasks_on_branches_and_squashes_when_done(
    monkeypatch, task, cfg, note, final
) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(task.root), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    _write(task.root / ".gitignore", "target/\n")
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("config", "commit.gpgsign", "false")
    git("add", "-A")
    git("commit", "-q", "-m", "Initial")
    cfg.vcs = "git"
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
        note.write_text(f"candidate {workers}")
        return _result({"summary": f"wrote candidate {workers}"})

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == final
    started = "Round 0: judge accepted candidate, continue, 0/1 done"
    first = "toy-task/notes/01-first-step"
    assert git("log", "--format=%s", first).splitlines()[:3] == [
        "Round 1: judge rejected candidate, continue, 0/1 done",
        "Round 1: worker finished",
        started,
    ]
    assert git("show", f"{first}:notes/a.txt") == "candidate 1"
    second = "toy-task/notes/02-second-step"
    assert git("log", "--format=%s", second).splitlines()[:3] == [
        f"Round 2: judge accepted candidate, {final}, 0/1 done",
        "Round 2: worker finished",
        started,
    ]
    assert [
        author.split("/")[0] for author in git("log", "--format=%an", second).splitlines()[:3]
    ] == ["judge", "worker", "judge"]
    assert "wrote candidate 2" in git("log", "-1", "--format=%B", f"{second}~1")
    branch = "toy/notes"
    assert git("log", "--format=%s", branch).splitlines() == [
        "Task 02 (second-step): accepted, 0/1 done",
        started,
        "Set up notes",
        "Initial",
    ]
    assert git("show", f"{branch}:notes/a.txt") == "candidate 2"
    assert git("symbolic-ref", "--short", "HEAD") == "main"
    squashed = git("log", "--format=%s", "main").splitlines()
    assert squashed[0].startswith("Wrote notes")
    assert squashed[1:] == ["Initial"]
    git("diff", "--quiet", "HEAD")


def test_gate_failures_override_false_completion(monkeypatch, task, cfg) -> None:
    task.checks["tests"] = lambda root: "regression"
    cfg.max_budget = 0.1
    monkeypatch.setattr(
        supervise,
        "run_codex_turn",
        lambda *args, **kwargs: _result(_judgment(status="complete")),
    )
    result = supervise.iterate(task, cfg)
    assert result.status == "exhausted"
    assert "required checks failed: tests" in result.summary


def test_gate_failures_return_candidate_to_same_worker(monkeypatch, task, cfg, note) -> None:
    task.checks["tests"] = lambda root: "broken_marker" if note.read_text() == "x" else ""
    reviews = iter([_judgment(), _judgment(), _judgment(status="complete")])
    prompts, resumes = [], []

    def run(prompt, runner, model, root, schema, **kwargs):
        if model.name == "judge":
            return _result(next(reviews))
        prompts.append(prompt)
        resumes.append(kwargs["resume"])
        note.write_text(note.read_text() + "x")
        return _result({"summary": "candidate"}, thread="session-1")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "complete"
    assert note.read_text() == "xx"
    assert resumes == [None, "session-1"]
    assert "Write the first note" in prompts[1]
    assert "broken_marker" in prompts[1] and "broken_marker" not in prompts[0]
    assert "Reviewer's evidence" not in prompts[1]


def test_failures_without_spend_abort_the_run(monkeypatch, task, cfg) -> None:
    def run(*args, **kwargs):
        raise RuntimeError("codex is not installed")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    with pytest.raises(RuntimeError, match="not installed"):
        supervise.iterate(task, cfg)


def test_unpriced_models_run_until_the_judge_stops(monkeypatch, task, cfg) -> None:
    cfg.max_budget = 0.01
    reviews = iter([_judgment(), _judgment(), _judgment(status="complete")])
    prompts = []

    def run(prompt, runner, model, root, schema, **kwargs):
        answer = next(reviews) if model.name == "judge" else {"summary": "done"}
        prompts.append(prompt)
        return CodexResult(json.dumps(answer), {"cost_missing": 1}, "", "")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "complete"
    assert "spending is not limited" in prompts[-1]


def test_max_rounds_limits_judge_calls(monkeypatch, task, cfg) -> None:
    cfg.max_rounds = 2
    calls = []

    def run(prompt, runner, model, root, schema, **kwargs):
        calls.append(model.name)
        answer = _judgment() if model.name == "judge" else {"summary": "done"}
        return CodexResult(json.dumps(answer), {"cost_missing": 1}, "", "")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "exhausted"
    assert calls == ["judge", "worker", "judge"]


def test_budget_exhaustion_is_not_completion(monkeypatch, task, cfg) -> None:
    cfg.max_budget = 0.25
    calls = []

    def run(prompt, runner, model, root, schema, **kwargs):
        calls.append(model.name)
        return _result(_judgment() if model.name == "judge" else {"summary": "work"})

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "exhausted"
    assert calls == ["judge", "worker", "judge"]


def test_budget_includes_judge_and_restores_unreviewed_candidate(
    monkeypatch, task, cfg, note
) -> None:
    cfg.max_budget = 0.15

    def run(prompt, runner, model, root, schema, **kwargs):
        if model.name == "judge":
            return _result(_judgment())
        note.write_text("unreviewed")
        return _result({"summary": "done"})

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    assert supervise.iterate(task, cfg).status == "exhausted"
    assert note.read_text() == ""


def test_invalid_judgments_are_bounded_by_budget_and_keep_transcripts(
    monkeypatch, task, cfg
) -> None:
    monkeypatch.setattr(supervise, "run_codex_turn", lambda *args, **kwargs: _result({}))
    cfg.max_budget = 0.25
    result = supervise.iterate(task, cfg)
    assert result.status == "exhausted"
    assert result.rounds == 0
    assert len(list((supervise._scratch(task) / "transcripts").glob("*-judge"))) == 3


@pytest.mark.parametrize("judge", [False, True])
def test_agent_cannot_modify_protected_inputs(monkeypatch, task, cfg, judge) -> None:
    original = snapshot(task.root)

    def run(*args, **kwargs):
        (task.root / "protected.txt").write_text("tampered")
        _write(task.root / "other/new.txt", "tampered")
        _write(supervise._scratch(task) / "state.json", "tampered")
        return _result(_judgment())

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    with pytest.raises(RuntimeError, match="protected inputs"):
        _call(task, cfg, "prompt", judge, 1, UsageTracker())
    assert snapshot(task.root) == original
    assert not (supervise._scratch(task) / "state.json").exists()


def test_judge_cannot_modify_candidate(monkeypatch, task, cfg, note) -> None:
    def run(*args, **kwargs):
        note.write_text("tampered")
        return _result(_judgment(status="complete"))

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    with pytest.raises(RuntimeError, match="protected inputs"):
        _call(task, cfg, "prompt", True, 1, UsageTracker())
    assert note.read_text() == ""


def test_worker_timeout_keeps_candidate_for_review(monkeypatch, task, cfg, note) -> None:
    def run(*args, **kwargs):
        note.write_text("partial work")
        return _result({"summary": ""}, exit_code="timeout")

    monkeypatch.setattr(supervise, "run_codex_turn", run)
    report = _call(task, cfg, "prompt", False, 1, UsageTracker())
    assert report["exit_code"] == "timeout"
    assert note.read_text() == "partial work"


def test_blocked_and_resume_preserve_usage_and_refuse_external_edits(
    monkeypatch, task, cfg, note
) -> None:
    monkeypatch.setattr(
        supervise,
        "run_codex_turn",
        lambda *args, **kwargs: _result(_judgment(status="blocked")),
    )
    assert supervise.iterate(task, cfg).status == "blocked"
    assert supervise.iterate(task, cfg).usage["judge"]["cost"] == pytest.approx(0.2)
    note.write_text("user changes")
    with pytest.raises(ValueError, match="refusing to discard edits"):
        supervise.iterate(task, cfg)
    assert note.read_text() == "user changes"


@pytest.mark.parametrize("attribute", ["role", "rubric", "rules", "progress", "key"])
def test_changed_prompts_cannot_reuse_previous_decisions(
    monkeypatch, task, cfg, attribute
) -> None:
    monkeypatch.setattr(
        supervise,
        "run_codex_turn",
        lambda *args, **kwargs: _result(_judgment(status="blocked")),
    )
    supervise.iterate(task, cfg)
    if attribute == "key":
        # A new key has its own state directory, so carry the old state over to reach the check
        shutil.copytree(supervise._scratch(task), task.root / "target/toy/different")
    setattr(task, attribute, "different")
    with pytest.raises(ValueError, match="Prompts changed"):
        supervise.iterate(task, cfg)
