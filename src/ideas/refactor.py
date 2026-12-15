import os
import sys
import json
import shlex
import shutil
import hashlib
import logging
import difflib
from typing import Any, Literal, cast
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Iterator

import hydra
import tomlkit
from omegaconf import MISSING, OmegaConf
from tree_sitter import Node
from hydra.core.config_store import ConfigStore
from hydra.core.hydra_config import HydraConfig

from ideas.ast_rust import RUST_PARSER
from ideas.gates import Baseline, check_build, check_fmt, check_tests, run_check
from ideas.model import format_usage
from ideas.oracle import extract_test_events
from ideas.supervise import (
    IGNORED,
    SuperviseConfig,
    SuperviseResult,
    _tail,
    iterate,
    restore,
    snapshot,
)
from ideas.tools import Crate

logger = logging.getLogger("ideas.refactor")


@dataclass
class RefactorConfig(SuperviseConfig):
    cargo_toml: Path = MISSING
    implementation: Path | None = None
    test_cargo_toml: Path | None = None
    tests: str = "io"


ConfigStore.instance().store(name="refactor", node=RefactorConfig)

INVARIANTS = """# Refactoring invariants

- The compatibility crate keeps its original public API and observable behavior.
- It becomes a thin adapter: all substantive logic lives in the implementation crate, and
  the compatibility crate only converts between the two interfaces and delegates.
- The implementation crate never depends, even transitively, on the compatibility crate.
- Relocating or renaming the original code is not a completed migration.
- Assignments cannot waive these invariants or the required checks.
- Protected inputs must not change: existing tests (including test modules inside the
  compatibility crate's sources), other crates, workspace configuration, the original
  snapshot, and the controller's records under `target/refactor/`.
"""

ROLE = "a Rust refactoring"

PROGRESS = """how many (`done`) of the compatibility crate's `total` public functions
  and methods delegate their substantive logic to the implementation crate in the candidate.
"""

RUBRIC = """# Goal

Turn the compatibility crate into a thin adapter over a genuinely idiomatic Rust
implementation crate, not a mechanical relocation of the original code. The
implementation crate should make sense to a Rust developer who has never seen the
compatibility API; the compatibility crate should only convert between the two
interfaces and delegate.

# Design priorities

Weigh these in order of impact for the actual domain.

1. **Behavior and completeness.** Preserve results, errors, state transitions, ordering,
   callbacks, and externally visible output, including edge cases. Passing the existing
   tests is necessary evidence, not proof of equivalence. Stubs, constant results, and
   calls back into the original C code are not implementations.
2. **Ownership and invariants.** Represent ownership with owned values, references,
   lifetimes, and appropriate standard collections. Prefer types that prevent invalid
   states. Eliminate simulated pointers, integer-encoded addresses, manual resource
   management, and untyped storage when they merely reproduce the original design.
   Stable handles and shared ownership are acceptable when the domain genuinely needs
   them; judge the invariant and its enforcement, not the spelling of a type.
3. **Rust-native interfaces.** Use meaningful domain types, enums, `Option`, `Result`,
   slices, iterators, closures, and standard traits where they simplify the design.
   Keep compatibility-specific status codes, sentinels, out-parameters, and conversions
   at the boundary. Do not demand a particular abstraction without a concrete benefit.
4. **Safety and failure handling.** Keep the implementation in safe Rust. Handle
   expected failures explicitly rather than hiding them behind panics or unchecked
   assumptions. An `unwrap` justified by a local invariant is different from one on
   untrusted input. Avoid unnecessary runtime borrowing and interior mutability.
5. **Module structure.** Put algorithms, data structures, parsing, formatting, and
   command behavior in the implementation crate, in module files that each own one
   domain responsibility with its types, invariants, and operations. Keep `lib.rs` to
   module declarations, the public interface, and necessary orchestration. A small,
   cohesive crate may stay in one file when its responsibilities, not its line count,
   justify it. Empty modules, cosmetic file splits, and modules sharing unrestricted
   mutable state do not count as structure. Avoid needless generic layers,
   dependencies, unbounded resource use, and algorithmic regressions.
6. **Tests and documentation.** Add focused implementation tests for changed behavior
   and risky invariants. Document the non-obvious contracts of public implementation
   interfaces. Examples should use the Rust-native interface, not the compatibility
   layer.

# Reviews

On the first review, identify the largest architectural obstacle and propose a module
map: source-file paths, each module's responsibility and owned types, and the
interfaces between them. The map must cover every area of the compatibility crate
that holds substantive logic, such as each pipeline stage of a compiler. Derive it
from the domain rather than the original file layout, and revise it when the source
shows a better design.

Migrate breadth-first. On every review, note which areas still keep their logic in
the compatibility crate. Once an area delegates to a reasonable design, move on to an
unmigrated area instead of refining the migrated one; return to refinement when every
area delegates, unless a defect is material. Scope each assignment to a whole
responsibility rather than a single function so large areas advance steadily.

On later reviews, verify what the worker actually did by following important
operations across both crates. Do not infer delegation or completeness from names,
file sizes, or worker reports. Accept a candidate that makes meaningful progress
without a material regression, even if the migration is unfinished; reject one that
conceals unfinished behavior or makes the design materially worse. Transitional code
is acceptable while the migration is in progress, but not as a reason to leave logic
behind.

For each material finding, cite a source location, explain the consequence, and state
the desired outcome. Distinguish defects from preferences, revisit a finding only if
it is unresolved or new evidence warrants it, and do not oscillate between equally
reasonable designs.

# Assignments

Name the affected types or operations, the design change, and the behavior that must
not change. For a difficult redesign, sketch the ownership, interfaces, and conversion
boundaries instead of asking to "make it idiomatic". When an assignment adds a
responsibility, name the module file it belongs in and require its declaration and
visibility; establish module boundaries as the implementation grows instead of
accumulating code in `lib.rs`. Include only the part of the module map the assignment
needs.

Prioritize failing checks and architectural problems over local polish; logic still in
the compatibility crate is the largest architectural problem. Do not ask for unrelated
changes or for fixes to failures already present at baseline.

# Completion

Declare completion only after reviewing the whole implementation and confirming that:

- all substantive operations live in the implementation crate, and the compatibility
  crate only converts and delegates, with no duplicate implementation;
- the implementation is coherent, safe, and substantially Rust-native rather than a
  renamed copy of the original design;
- distinct responsibilities occupy cohesive module files with explicit interfaces;
- no material correctness, ownership, interface, or maintainability problem remains.

Do not continue only for renaming, rearrangement, exhaustive documentation, a preferred
style, or speculative optimization.
"""

RULES = """# Rules

- Use the original snapshot as the reference for behavior.
- Edit only the compatibility crate's `src/` and the implementation crate; Cargo may update
  the workspace `Cargo.lock`. Do not run `cargo clean`.
"""


def _manifest(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], tomlkit.parse(path.read_text()))


@dataclass
class RefactorWorkspace:
    root: Path
    compatibility: Path
    implementation: Path
    tested: Path

    @classmethod
    def open(
        cls,
        cargo_toml: Path,
        implementation: Path | None = None,
        test_cargo_toml: Path | None = None,
    ) -> "RefactorWorkspace":
        compatibility = cargo_toml.resolve().parent
        if "package" not in _manifest(compatibility / "Cargo.toml"):
            raise ValueError("cargo_toml must name the compatibility package")
        root = next(
            (
                parent
                for parent in [compatibility, *compatibility.parents]
                if (parent / "Cargo.toml").is_file()
                and "workspace" in _manifest(parent / "Cargo.toml")
            ),
            None,
        )
        if root is None:
            raise ValueError("The compatibility crate must belong to a Cargo workspace")
        target = compatibility.name.removesuffix("-rs")
        destination = (
            implementation.resolve().parent
            if implementation is not None
            else compatibility.with_name(f"{target}-ox")
        )
        default_tests = compatibility.with_name(f"{target}-ffi") / "Cargo.toml"
        tested = (
            test_cargo_toml.resolve().parent
            if test_cargo_toml is not None
            else default_tests.parent
            if default_tests.is_file()
            else compatibility
        )
        for path in (compatibility, destination, tested):
            if not path.is_relative_to(root) or path == root:
                raise ValueError("Crates must be below the same workspace root")
        if destination == compatibility or any(
            first.is_relative_to(second)
            for first, second in ((destination, compatibility), (compatibility, destination))
        ):
            raise ValueError("Compatibility and implementation crates must be disjoint")
        if not (tested / "Cargo.toml").is_file():
            raise ValueError(f"Missing test crate: {tested}")
        if (
            tested.is_relative_to(destination)
            or destination.is_relative_to(tested)
            and tested != compatibility
        ):
            raise ValueError(
                "The baseline test crate must not overlap the implementation crate"
            )
        if any(
            part in IGNORED
            for path in (compatibility, destination, tested)
            for part in path.relative_to(root).parts
        ):
            raise ValueError("Crates cannot live in controller or build-output directories")
        return cls(root, compatibility, destination, tested)

    @property
    def scratch(self) -> Path:
        key = hashlib.sha256(
            f"{self.compatibility}:{self.implementation}:{self.tested}".encode()
        ).hexdigest()[:16]
        return self.root / "target" / "refactor" / key

    @property
    def original(self) -> Path:
        return self.scratch / "original"

    # Outside `scratch`, which agents must not modify
    @property
    def agents(self) -> Path:
        return self.root / "target" / "refactor-agents" / self.scratch.name

    def editable(self, key: str) -> bool:
        path = self.root / key
        return (
            path == self.root / "Cargo.lock"
            or path.is_relative_to(self.compatibility / "src")
            or path.is_relative_to(self.implementation)
        )


def setup(workspace: RefactorWorkspace, cfg: RefactorConfig) -> Baseline:
    workspace.scratch.mkdir(parents=True, exist_ok=True)
    before = snapshot(workspace.root)
    control = snapshot(workspace.scratch)
    had_original = workspace.original.exists()
    try:
        return _setup(workspace, cfg)
    except BaseException:
        restore(workspace.root, before)
        restore(workspace.scratch, control)
        if not had_original and workspace.original.exists():
            shutil.rmtree(workspace.original)
        raise


def _setup(workspace: RefactorWorkspace, cfg: RefactorConfig) -> Baseline:
    baseline_path = workspace.scratch / "baseline.json"
    identity = {"tests": cfg.tests, "checks": [vars(check) for check in cfg.checks]}
    if baseline_path.exists():
        data = json.loads(baseline_path.read_text())
        if data["identity"] != identity:
            raise ValueError("Validation configuration changed; use a new refactor state")
        return Baseline(frozenset(data["passing"]), frozenset(data["failing"]))
    if workspace.original.exists():
        raise ValueError("Incomplete baseline; restore the original crates before restarting")
    ok, output = Crate(workspace.compatibility / "Cargo.toml").cargo_fmt()
    if not ok:
        raise RuntimeError(f"Cannot format original compatibility crate:\n{output}")
    _, output, error, _ = Crate(workspace.tested / "Cargo.toml").cargo_test(
        cfg.tests, message_format="libtest-json"
    )
    events = extract_test_events(output)
    if not events:
        raise RuntimeError(f"Baseline produced no test results:\n{_tail(output + error)}")
    baseline = Baseline(
        frozenset(name for name, event in events.items() if event == "ok"),
        frozenset(name for name, event in events.items() if event == "failed"),
    )
    if not baseline.passing:
        raise RuntimeError("At least one passing baseline test is required")
    shutil.copytree(
        workspace.compatibility, workspace.original, ignore=shutil.ignore_patterns("target")
    )
    destination = workspace.implementation / "Cargo.toml"
    if not destination.exists():
        (workspace.implementation / "src").mkdir(parents=True, exist_ok=True)
        doc = tomlkit.document()
        doc["package"] = {
            "name": workspace.implementation.name,
            "version": "0.1.0",
            "edition": "2024",
        }
        destination.write_text(tomlkit.dumps(doc))
        (workspace.implementation / "src" / "lib.rs").write_text("")
    workspace_manifest = workspace.root / "Cargo.toml"
    doc = tomlkit.parse(workspace_manifest.read_text())
    members = cast(dict[str, Any], doc["workspace"]).setdefault("members", [])
    relative = workspace.implementation.relative_to(workspace.root).as_posix()
    if relative not in members:
        members.append(relative)
        workspace_manifest.write_text(tomlkit.dumps(doc))
    compatibility_manifest = workspace.compatibility / "Cargo.toml"
    doc = tomlkit.parse(compatibility_manifest.read_text())
    name = _manifest(destination)["package"]["name"]
    dependencies = doc.setdefault("dependencies", tomlkit.table())
    if name not in dependencies:
        entry = tomlkit.inline_table()
        entry["path"] = os.path.relpath(workspace.implementation, workspace.compatibility)
        dependencies[name] = entry
        compatibility_manifest.write_text(tomlkit.dumps(doc))
    ok, output = Crate(destination).cargo_fmt()
    if not ok:
        raise RuntimeError(f"Cannot format implementation crate:\n{output}")
    # Records the new dependency in Cargo.lock before the first checkpoint
    ok, output = Crate(compatibility_manifest).cargo_build()
    if not ok:
        raise RuntimeError(f"Cannot build with the implementation crate:\n{_tail(output)}")
    for check in cfg.checks:
        if problem := run_check(workspace.root, check):
            raise RuntimeError(f"Baseline check {check.name} failed:\n{problem}")
    baseline_path.write_text(
        json.dumps(
            {
                "identity": identity,
                "passing": sorted(baseline.passing),
                "failing": sorted(baseline.failing),
            }
        )
        + "\n"
    )
    return baseline


def _is_pub(node: Node) -> bool:
    return any(
        child.type == "visibility_modifier" and child.text == b"pub" for child in node.children
    )


def _pub_items(node: Node, code: bytes, owner: str = "") -> Iterator[tuple[str, Node]]:
    attributes = ""
    for child in node.named_children:
        if child.type in ("line_comment", "block_comment"):
            continue
        if child.type == "attribute_item":
            attributes += (child.text or b"").decode() + "\n"
            continue
        body = child.child_by_field_name("body")
        nests = child.type in ("mod_item", "foreign_mod_item") or (
            child.type == "impl_item" and child.child_by_field_name("trait") is None
        )
        if nests and body is not None:
            header = attributes + code[child.start_byte : body.start_byte].decode().rstrip()
            yield from _pub_items(body, code, f"{owner}\n{header}")
        elif child.type != "impl_item" and _is_pub(child):
            yield owner + "\n" + attributes, child
        attributes = ""


def _elided(item: Node, code: bytes) -> str:
    cuts, stack = [], [item]
    while stack:
        node = stack.pop()
        if node.type == "function_item" and (body := node.child_by_field_name("body")):
            cuts.append((body.start_byte, body.end_byte, b"{ .. }"))
            stack += [child for child in node.children if child.end_byte <= body.start_byte]
        elif node.type in ("parameter", "self_parameter", "variadic_parameter"):
            # Callers see only the types; binding names and `mut` are local to the body
            pattern = node.child_by_field_name("pattern")
            mutable = next((c for c in node.children if c.type == "mutable_specifier"), None)
            if pattern is not None and pattern.type != "self":
                cuts.append(((mutable or pattern).start_byte, pattern.end_byte, b"_"))
            elif mutable is not None and not any(c.type == "&" for c in node.children):
                end = (pattern or node.children[-1]).end_byte
                cuts.append((mutable.start_byte, end, b"self"))
        else:
            stack += node.children
    text, start = b"", item.start_byte
    for cut_start, cut_end, replacement in sorted(cuts):
        text += code[start:cut_start] + replacement
        start = cut_end
    return (text + code[start : item.end_byte]).decode()


def _public_api(src: Path) -> list[str]:
    lines = []
    for path in sorted(src.rglob("*.rs")):
        code = path.read_bytes()
        tree = RUST_PARSER.parse(code).root_node
        if tree.has_error:
            raise ValueError(f"Cannot parse Rust source {path}")
        for child in tree.named_children:
            if child.type == "inner_attribute_item":
                lines += [f"// {path.relative_to(src)}", (child.text or b"").decode()]
        for owner, item in _pub_items(tree, code):
            lines += [f"// {path.relative_to(src)}", owner, *_elided(item, code).splitlines()]
    return lines


def _trait_api(src: Path) -> set[str]:
    declarations = set()
    for path in sorted(src.rglob("*.rs")):
        code = path.read_bytes()
        pending = [RUST_PARSER.parse(code).root_node]
        while pending:
            node = pending.pop()
            if node.type == "impl_item" and node.child_by_field_name("trait") is not None:
                declarations.add(f"{path.relative_to(src)}\n{_elided(node, code)}")
            else:
                pending.extend(node.named_children)
    return declarations


def check_api(workspace: RefactorWorkspace) -> str:
    try:
        original = _public_api(workspace.original / "src")
        current = _public_api(workspace.compatibility / "src")
    except ValueError as error:
        return str(error)
    problems = "\n".join(
        difflib.unified_diff(original, current, "original API", "current API", lineterm="")
    )
    missing = _trait_api(workspace.original / "src") - _trait_api(
        workspace.compatibility / "src"
    )
    if missing:
        problems += "\nOriginal trait implementations changed or disappeared:\n" + "\n".join(
            sorted(missing)
        )
    return problems


def check_direction(workspace: RefactorWorkspace) -> str:
    metadata = Crate(workspace.compatibility / "Cargo.toml").metadata
    packages = {
        Path(package["manifest_path"]): package["id"] for package in metadata["packages"]
    }
    source = packages.get(workspace.compatibility / "Cargo.toml")
    destination = packages.get(workspace.implementation / "Cargo.toml")
    if source is None or destination is None:
        return "Both configured crates must be members of the dependency graph"
    nodes = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    if not any(
        dep["pkg"] == destination and any(kind["kind"] is None for kind in dep["dep_kinds"])
        for dep in nodes[source]["deps"]
    ):
        return "The compatibility crate must directly depend on the implementation crate"
    seen, pending = set(), [destination]
    while pending:
        package = pending.pop()
        if package == source:
            return "The implementation crate must not depend on the compatibility crate"
        if package not in seen:
            seen.add(package)
            pending.extend(dep["pkg"] for dep in nodes[package]["deps"])
    return ""


def gates(
    workspace: RefactorWorkspace, cfg: RefactorConfig, baseline: Baseline
) -> dict[str, str]:
    results = {"api": check_api(workspace)}
    for path in (workspace.implementation, workspace.compatibility, workspace.tested):
        if problem := check_build(path / "Cargo.toml"):
            results["build"] = problem
            break
    if not results.get("build"):
        results["direction"] = check_direction(workspace)
        results["tests"] = check_tests(workspace.tested / "Cargo.toml", cfg.tests, baseline)
        implementation = Crate(workspace.implementation / "Cargo.toml")
        ok, output, error, code = implementation.cargo_test("")
        results["implementation_tests"] = "" if ok or code == 4 else _tail(output + error)
        ok, output = implementation.cargo_doctest()
        results["doctests"] = "" if ok else _tail(output)
        for path in (workspace.compatibility, workspace.implementation):
            results[f"fmt:{path.name}"] = check_fmt(path / "Cargo.toml")
    for index, check in enumerate(cfg.checks):
        results[f"{check.name}:{index}"] = run_check(workspace.root, check)
    for name, problem in results.items():
        logger.info(f"Gate {name}: {'FAIL' if problem else 'pass'}")
    return {name: problem for name, problem in results.items() if problem}


def _context(workspace: RefactorWorkspace, cfg: RefactorConfig, baseline: Baseline) -> str:
    def relative(path: Path) -> str:
        return path.relative_to(workspace.root).as_posix()

    suite = f"its `{cfg.tests}` test target" if cfg.tests else "all of its test targets"
    exempt = (
        f"; these already failed at baseline and are exempt: {', '.join(sorted(baseline.failing))}"
        if baseline.failing
        else ""
    )
    configured = "".join(
        f"\n- `{check.name}:{index}`: `{shlex.join(check.command)}` passes when run from the "
        "workspace root."
        for index, check in enumerate(cfg.checks)
    )
    fmt = f"`fmt:{workspace.compatibility.name}` and `fmt:{workspace.implementation.name}`"
    return f"""{INVARIANTS}
# Workspace

Paths are relative to the workspace root `{workspace.root}`.

- Compatibility crate: `{relative(workspace.compatibility)}`
- Implementation crate: `{relative(workspace.implementation)}`
- Test crate: `{relative(workspace.tested)}`, running {suite}
- Original snapshot of the compatibility crate (read-only): `{relative(workspace.original)}`

# Required checks

The controller runs these on every candidate; a candidate failing any of them is rejected.

- `build`: the implementation, compatibility, and test crates build.
- `api`: the compatibility crate's public items, attributes, and trait implementations match
  the original snapshot. Function bodies and parameter bindings (names, `mut`) may change.
- `direction`: the compatibility crate depends directly on the implementation crate, which
  never depends on it.
- `tests`: every test that passed at baseline in the test crate ({len(baseline.passing)})
  still passes{exempt}.
- `implementation_tests` and `doctests`: the implementation crate's tests and doctests pass.
- {fmt}: `cargo fmt --check` passes for each crate.{configured}
"""


class RefactorTask:
    name = "refactor"
    # A revision continues in the session that wrote the candidate
    sessions: Literal["turn", "assignment"] = "assignment"

    def __init__(
        self,
        workspace: RefactorWorkspace,
        cfg: RefactorConfig,
        baseline: Baseline = Baseline(frozenset()),
    ) -> None:
        self.workspace, self.cfg, self.baseline = workspace, cfg, baseline
        self.root = workspace.root
        self.key = workspace.scratch.name
        self.label = workspace.implementation.name
        self.role, self.rubric, self.rules = ROLE, RUBRIC, RULES
        self.progress = PROGRESS

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def editable(self, key: str) -> bool:
        return self.workspace.editable(key)

    def setup(self) -> None:
        self.baseline = setup(self.workspace, self.cfg)

    def context(self) -> str:
        return _context(self.workspace, self.cfg, self.baseline)

    def gates(self) -> dict[str, str]:
        return gates(self.workspace, self.cfg, self.baseline)

    def started(self) -> tuple[str, list[str]]:
        compatibility = self._relative(self.workspace.compatibility)
        implementation = self._relative(self.workspace.implementation)
        return (
            f"Set up refactoring `{compatibility}` into `{implementation}`",
            ["Cargo.toml", f"{compatibility}/Cargo.toml"],
        )

    def finished(self) -> str:
        compatibility = self._relative(self.workspace.compatibility)
        implementation = self._relative(self.workspace.implementation)
        return f"Refactored `{compatibility}` into `{implementation}`"


def refactor(cfg: RefactorConfig) -> SuperviseResult:
    if cfg.max_budget <= 0:
        raise ValueError("Use a positive max_budget")
    if cfg.max_rounds <= 0:
        raise ValueError("Use a positive max_rounds")
    workspace = RefactorWorkspace.open(cfg.cargo_toml, cfg.implementation, cfg.test_cargo_toml)
    task = RefactorTask(workspace, cfg)
    task.setup()
    return iterate(task, cfg)


def _main(cfg: RefactorConfig) -> None:
    result = refactor(cfg)
    record = Path(HydraConfig.get().runtime.output_dir) / ".refactor" / "result.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps(vars(result), indent=2) + "\n")
    logger.info(f"Refactor {result.status}: {result.summary} [{format_usage(result.usage)}]")
    logger.info(
        f"Refactor of `{cfg.cargo_toml.parent.name}` "
        f"{'succeeded' if result.status == 'complete' else 'failed'} "
        f"[{format_usage(result.usage)}]"
    )
    if result.status != "complete":
        sys.exit(1)


@hydra.main(version_base=None, config_name="refactor")
def main(cfg: RefactorConfig) -> None:
    try:
        _main(cast(RefactorConfig, OmegaConf.to_object(cfg)))
    except Exception:
        logger.exception("Refactoring failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
