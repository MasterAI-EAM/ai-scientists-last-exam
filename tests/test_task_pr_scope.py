"""Exercise the task contribution guard against committed Git trees."""

import subprocess
import sys
from pathlib import Path

import pytest


CHECK = Path(__file__).resolve().parents[1] / "tools/check_task_pr.py"
RUNTIME_COPY = "tasks/my-task/environment/aisle_lab.py"


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
         "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def write(repo, path, content):
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content)


def commit(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change files")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "contribution")
    write(tmp_path, "aisle_lab.py", b"# shared runtime\n")
    write(tmp_path, "README.md", b"shared documentation\n")
    commit(tmp_path)
    git(tmp_path, "branch", "base")
    return tmp_path


def check(repo, rejected_path=None):
    result = subprocess.run(
        [sys.executable, str(CHECK), git(repo, "rev-parse", "base"), git(repo, "rev-parse", "HEAD")],
        cwd=repo, capture_output=True, text=True,
    )
    output = result.stdout + result.stderr
    if rejected_path is None:
        assert result.returncode == 0, output
    else:
        assert result.returncode != 0 and rejected_path in output, output


def test_new_task_with_scaffolded_runtime(repo):
    write(repo, "tasks/my-task/tests/test.sh", b"grade the task\n")
    write(repo, RUNTIME_COPY, (repo / "aisle_lab.py").read_bytes())
    commit(repo)
    check(repo)


def test_task_without_a_lab_does_not_need_a_runtime_copy(repo):
    write(repo, "tasks/prediction/environment/data.csv", b"sample,value\n")
    write(repo, "tasks/prediction/tests/test.sh", b"grade the predictions\n")
    commit(repo)
    check(repo)


@pytest.mark.parametrize("use_current_copy", [True, False])
def test_pr_behind_base_uses_only_its_own_changes_and_the_current_runtime(repo, use_current_copy):
    # A framework update lands after the contributor branches off.
    git(repo, "switch", "base")
    current = b"# updated runtime\n"
    write(repo, "aisle_lab.py", current)
    commit(repo)
    git(repo, "switch", "contribution")
    write(repo, RUNTIME_COPY, current if use_current_copy else (repo / "aisle_lab.py").read_bytes())
    commit(repo)
    check(repo, None if use_current_copy else RUNTIME_COPY)


@pytest.mark.parametrize("path", [
    "aisle_lab.py", "tools/aisle.py", "tests/test_framework.py", ".github/workflows/checks.yml",
    "tasks/example-recorded/README.md", "tasks/loose-file.md", "tasks/.hidden/data.csv",
])
def test_mixed_pr_reports_the_protected_path(repo, path):
    write(repo, "tasks/my-task/instruction.md", b"task change\n")
    write(repo, path, b"framework change\n")
    commit(repo)
    check(repo, path)


@pytest.mark.parametrize("move_into_task", [True, False], ids=["rename", "delete"])
def test_removing_a_framework_file_is_rejected(repo, move_into_task):
    source = repo / "README.md"
    if move_into_task:
        dest = repo / "tasks/my-task/README.md"
        dest.parent.mkdir(parents=True)
        source.rename(dest)
    else:
        source.unlink()
    commit(repo)
    check(repo, "README.md")


def test_framework_file_mode_change_is_rejected(repo):
    git(repo, "update-index", "--chmod=+x", "README.md")
    git(repo, "commit", "-qm", "change framework file mode")
    check(repo, "README.md")


@pytest.mark.parametrize("keep_lab", [True, False])
def test_runtime_copy_removal_depends_on_whether_the_lab_remains(repo, keep_lab):
    lab = "tasks/my-task/environment/lab/lab.py"
    write(repo, lab, b"# lab actions\n")
    write(repo, RUNTIME_COPY, (repo / "aisle_lab.py").read_bytes())
    commit(repo)
    git(repo, "branch", "-f", "base", "HEAD")
    (repo / RUNTIME_COPY).unlink()
    if not keep_lab:
        (repo / lab).unlink()
    commit(repo)
    check(repo, RUNTIME_COPY if keep_lab else None)


def test_runtime_copy_must_be_a_regular_file_even_when_the_blob_matches(repo):
    # Write the symlink mode directly to Git so this works on Windows without symlink privileges.
    blob = git(repo, "rev-parse", "base:aisle_lab.py")
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},{RUNTIME_COPY}")
    git(repo, "commit", "-qm", "add symlink")
    check(repo, RUNTIME_COPY)
