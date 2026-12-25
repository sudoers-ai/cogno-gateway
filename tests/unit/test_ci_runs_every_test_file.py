"""Every versioned test file is under a path that a pull request's CI hands to pytest.

A test file no job reaches never runs, and nothing says so: the workflow names the directories it runs
(``pytest tests/unit``), so a file put anywhere else leaves it green. Skipping is not running either, and
the two look alike in a log, so the answer is read from the workflow and from ``git ls-files``, never from
a green tick.

The workflow is read with a YAML parser and its commands with a shell lexer. What could make this check
pass over nothing is held by its own tests below: an option's value read as a path, a neighbouring command
that lends its arguments, a job that only runs under a condition, an empty list of files.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path, PurePosixPath

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"

#: Options that take the NEXT word. One missing here would have its value read as a path that is run.
TAKES_VALUE = frozenset({
    "-k", "-m", "-p", "-n", "-c", "-o", "-W", "-r", "--maxfail", "--rootdir", "--deselect", "--ignore",
    "--ignore-glob", "--confcutdir", "--import-mode", "--basetemp", "--junitxml", "--log-file", "--cov",
    "--cov-report", "--cov-config", "--cov-fail-under", "--timeout", "--durations", "--tb", "--color",
})
#: What may stand before ``pytest`` in the same command.
WRAPPERS = frozenset({"python", "python3", "-m", "env", "time", "nice", "coverage", "run"})
ENDS_A_COMMAND = frozenset({"|", "||", "&", "&&", ";", "(", ")", "<", ">", ">>"})


def _commands(script: str) -> "list[list[str]]":
    """The commands of a ``run:`` block, as lists of words. A line ends one as a ``;`` does."""
    found: "list[list[str]]" = []
    for line in script.replace("\\\n", " ").splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:
            assert "pytest" not in line, f"a line that runs pytest and cannot be read: {line!r}"
            continue
        command: "list[str]" = []
        for word in [*words, ";"]:
            if word in ENDS_A_COMMAND:
                found += [command] if command else []
                command = []
            else:
                command.append(word)
    return found


def _paths(command: "list[str]") -> "list[str] | None":
    """The paths a command hands to pytest, ``[]`` when it names none, ``None`` when it is not pytest."""
    words = iter(command)
    for word in words:
        if word == "pytest":
            break
        if word not in WRAPPERS and "=" not in word:
            return None
    else:
        return None
    paths = []
    for word in words:
        if word in TAKES_VALUE:
            next(words, None)
        elif not word.startswith("-") and not word.isdigit():       # a digit is the 2 of `2>&1`
            paths.append(str(PurePosixPath(word.split("::", 1)[0])))
    return paths


def _run_on_a_pull_request(document: dict, testpaths: "list[str]") -> "set[str]":
    """The paths the unconditional jobs of one workflow hand to pytest, when a pull request starts it."""
    triggers = document.get("on", document.get(True)) or {}         # YAML 1.1 reads a bare `on` as True
    if "pull_request" not in triggers:
        return set()
    steps = [step for job in (document.get("jobs") or {}).values() if not job.get("if")
             for step in job.get("steps") or [] if step.get("run") and not step.get("if")]
    return {path for step in steps for command in _commands(step["run"])
            if (paths := _paths(command)) is not None for path in (paths or testpaths)}


def _invoked(testpaths: "list[str]") -> "set[str]":
    return {path for workflow in sorted(WORKFLOWS.glob("*.y*ml"))
            for path in _run_on_a_pull_request(yaml.safe_load(workflow.read_text(encoding="utf-8")), testpaths)}


def _reached(file: str, invoked: "set[str]") -> bool:
    return any(path == "." or file == path or file.startswith(f"{path}/") for path in invoked)


def _test_files() -> "list[str]":
    """The committed test modules. Not a walk of the disk: a scratch copy is not something CI runs."""
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout: there is no list of the committed files")
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True)
    names = [PurePosixPath(p) for p in listed.stdout.split("\0") if p.endswith(".py")]
    return sorted(str(p) for p in names if p.name.startswith("test_") or p.name.endswith("_test.py"))


@pytest.fixture
def testpaths(pytestconfig) -> "list[str]":
    return [str(path) for path in pytestconfig.getini("testpaths")] or ["."]


def test_every_versioned_test_file_is_run_by_a_pull_request(testpaths):
    files, invoked = _test_files(), _invoked(testpaths)
    assert files and invoked, "nothing was read: this check has no subject"
    assert [f for f in files if not _reached(f, invoked)] == [], f"CI hands pytest {sorted(invoked)}"


def test_a_file_outside_what_ci_names_is_noticed(testpaths):
    invoked = _invoked(testpaths)
    for orphan in ("tests/slow/test_x.py", "examples/test_x.py", "tests/unit_more/test_x.py"):
        assert not _reached(orphan, invoked), (orphan, sorted(invoked))


@pytest.mark.parametrize("line,paths", [
    ("pytest tests/unit -q --cov=pkg --cov-fail-under=85", ["tests/unit"]),
    ("python -m pytest ./tests/unit/", ["tests/unit"]),
    ("MODE=x pytest tests/unit/test_a.py::test_b", ["tests/unit/test_a.py"]),
    ("pytest -q", []),
    ("pytest --rootdir tests -k tests --ignore tests/integration tests/unit", ["tests/unit"]),
    ("ruff check pkg tests examples", None),
    ("pip install pytest tests", None),
])
def test_a_command_is_read_as_the_shell_would(line, paths):
    (command,) = _commands(line)
    assert _paths(command) == paths


def test_a_neighbour_lends_nothing_and_a_condition_does_not_count():
    assert [_paths(c) for c in _commands("ruff check tests && pytest tests/unit || echo tests")] == [
        None, ["tests/unit"], None]
    step = {"run": "pytest tests"}
    read = {"on": {"pull_request": None}, "jobs": {"a": {"steps": [step]}}}
    assert _run_on_a_pull_request(read, []) == {"tests"}
    assert _run_on_a_pull_request({**read, "on": {"schedule": None}}, []) == set()
    assert _run_on_a_pull_request({**read, "jobs": {"a": {"if": "x", "steps": [step]}}}, []) == set()
    assert _run_on_a_pull_request({**read, "jobs": {"a": {"steps": [{**step, "if": "x"}]}}}, []) == set()


def test_nothing_is_published_before_the_unit_suite_and_the_check_of_the_tag():
    jobs = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))["jobs"]
    publishers = [name for name, job in jobs.items()
                  if any("pypi-publish" in str(step.get("uses")) for step in job["steps"])]
    assert publishers == ["publish"]
    assert "verify" in jobs["publish"]["needs"]
    assert not jobs["verify"].get("if") and not jobs["verify"].get("continue-on-error")
    scripts = [step["run"] for step in jobs["verify"]["steps"] if step.get("run")]
    assert ["tests/unit"] in [_paths(command) for script in scripts for command in _commands(script)]
    assert any("GITHUB_REF_NAME" in script and "exit 1" in script for script in scripts)
