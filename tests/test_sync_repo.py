"""sync-repo updates a task repository's framework and never overwrites contributors' work."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _tool():
    spec = importlib.util.spec_from_file_location("aisle_tool", ROOT / "tools/aisle.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["aisle_tool"] = module
    spec.loader.exec_module(module)
    return module


def _digest(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


def _old_task_repo(target: Path) -> None:
    """A task repository made from an older framework, with two contributor tasks."""
    for name in ("aisle_lab.py", "README.md", "LICENSE", ".gitignore"):
        shutil.copy(ROOT / name, target / name)
    for folder in ("tools", "tests", ".github"):
        shutil.copytree(ROOT / folder, target / folder, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "tasks", target / "tasks", ignore=shutil.ignore_patterns("__pycache__"))
    old_runtime = b"# an older runtime\n"
    (target / "aisle_lab.py").write_bytes(old_runtime)
    (target / "tools" / "retired_tool.py").write_text("# removed from the framework since\n")
    (target / "README.md").write_text("old framework README\n")
    shutil.copytree(ROOT / "tasks/example-recorded", target / "tasks/example-retired",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for task, runtime in (("my-task", old_runtime), ("edited-task", b"# runtime edited by the contributor\n")):
        shutil.copytree(ROOT / "tasks/example-recorded", target / "tasks" / task,
                        ignore=shutil.ignore_patterns("__pycache__"))
        (target / "tasks" / task / "instruction.md").write_text(f"contributor's own {task} instruction\n")
        (target / "tasks" / task / "notes.md").write_text("contributor's private notes\n")
        (target / "tasks" / task / "environment/aisle_lab.py").write_bytes(runtime)


def test_sync_repo_updates_the_framework_and_leaves_contributor_work_alone(tmp_path, capsys):
    tool = _tool()
    target = tmp_path / "aisle-task-mine"
    target.mkdir()
    _old_task_repo(target)
    local_workflow = target / ".github/workflows/lab-checks.yml"
    local_workflow.write_text("name: Lab checks\n")
    shared_workflow = target / ".github/workflows/checks.yml"
    shared_workflow.write_text("name: Old template checks\n")
    diagram = Path("assets/aisle-integrated-workflow.png")
    local_image = target / "assets/lab.png"
    local_image.parent.mkdir()
    local_image.write_bytes(b"lab photo")
    mine_before = _digest(target / "tasks/my-task")
    edited_before = _digest(target / "tasks/edited-task")

    assert tool.sync_repo(target, dry_run=True) == 0
    assert not (target / diagram).exists()
    assert (target / "tools/retired_tool.py").exists()                    # a dry run changes nothing

    assert tool.sync_repo(target) == 0
    out = capsys.readouterr().out
    runtime = (ROOT / "aisle_lab.py").read_bytes()
    assert (target / "aisle_lab.py").read_bytes() == runtime
    for doc in ("README.md", "CONTRIBUTING.md"):
        assert (target / doc).read_bytes() == (ROOT / doc).read_bytes()
        assert diagram.as_posix() in (target / doc).read_text(encoding="utf-8")
    assert "(CONTRIBUTING.md)" in (target / "README.md").read_text(encoding="utf-8")
    assert (target / diagram).read_bytes() == (ROOT / diagram).read_bytes()
    assert local_image.read_bytes() == b"lab photo"
    assert (target / "AGENTS.md").read_bytes() == (ROOT / "AGENTS.md").read_bytes()
    assert not (target / "agent.md").exists()
    assert local_workflow.read_text() == "name: Lab checks\n"              # task repos keep their own workflows
    assert shared_workflow.read_bytes() == (ROOT / ".github/workflows/checks.yml").read_bytes()
    assert not (target / "tools/retired_tool.py").exists()                 # framework files removed upstream go
    assert not (target / "tasks/example-retired").exists()                 # so do retired examples
    assert _digest(target / "tasks/example-recorded") == _digest(ROOT / "tasks/example-recorded")

    mine_after = _digest(target / "tasks/my-task")                          # only its unedited runtime copy moved
    assert {k for k in mine_before if mine_before[k] != mine_after[k]} == {"environment/aisle_lab.py"}
    assert (target / "tasks/my-task/environment/aisle_lab.py").read_bytes() == runtime
    assert (target / "tasks/my-task/notes.md").read_text() == "contributor's private notes\n"
    assert _digest(target / "tasks/edited-task") == edited_before          # an edited copy is left as it was
    assert "left tasks/edited-task/environment/aisle_lab.py unchanged" in out
    assert (target / ".aisle-framework").is_file()

    (target / "AGENTS.md").write_text("Local agent instructions.\n")
    capsys.readouterr()
    assert tool.sync_repo(target) == 0                                      # a second run has nothing to do
    assert (target / "AGENTS.md").read_text() == "Local agent instructions.\n"
    assert capsys.readouterr().out.splitlines()[-1].startswith("0 change(s)")


def test_first_sync_adds_contributor_guide_and_keeps_existing_agent_instructions(tmp_path):
    tool = _tool()
    _old_task_repo(tmp_path)
    instructions = tmp_path / "AGENTS.md"
    instructions.write_text("Local lab instructions.\n")

    assert tool.sync_repo(tmp_path) == 0
    assert (tmp_path / "CONTRIBUTING.md").read_bytes() == (ROOT / "CONTRIBUTING.md").read_bytes()
    assert instructions.read_text() == "Local lab instructions.\n"


@pytest.mark.parametrize("has_current", [False, True])
def test_sync_renames_legacy_instructions_only_if_needed(tmp_path, has_current):
    tool = _tool()
    _old_task_repo(tmp_path)
    old, current = tmp_path / "agent.md", tmp_path / "AGENTS.md"
    old.write_bytes(b"Local lab instructions.\r\n")
    if has_current:
        current.write_text("Team rules")

    assert tool.sync_repo(tmp_path, dry_run=True) == 0
    assert old.is_file() and current.exists() == has_current
    assert tool.sync_repo(tmp_path) == 0
    if has_current:
        assert current.read_text() == "Team rules"
        assert old.read_bytes() == b"Local lab instructions.\r\n"
    else:
        assert current.read_bytes() == b"Local lab instructions.\r\n"
        assert not old.exists()


@pytest.mark.parametrize("name", ["agent.md", "AGENTS.md"])
def test_sync_replaces_unedited_agent_instructions(tmp_path, monkeypatch, name):
    tool = _tool()
    _old_task_repo(tmp_path)
    shipped = b"Guide from an earlier template\n"
    monkeypatch.setattr(tool, "_OLD_GUIDE_HASHES", {hashlib.sha256(shipped).hexdigest()})
    (tmp_path / name).write_bytes(shipped)

    assert tool.sync_repo(tmp_path) == 0
    assert (tmp_path / "AGENTS.md").read_bytes() == (ROOT / "AGENTS.md").read_bytes()
    assert not (tmp_path / "agent.md").exists()


def test_sync_follows_template_instructions_until_they_are_edited(tmp_path):
    tool = _tool()
    _old_task_repo(tmp_path)
    assert tool.sync_repo(tmp_path) == 0
    instructions, marker = tmp_path / "AGENTS.md", tmp_path / ".aisle-framework"
    previous = b"Guide from the last sync\n"
    instructions.write_bytes(previous)
    marker.write_text(json.dumps({**json.loads(marker.read_text()),
                                  "agents_sha256": hashlib.sha256(previous).hexdigest()}))

    assert tool.sync_repo(tmp_path) == 0
    assert instructions.read_bytes() == (ROOT / "AGENTS.md").read_bytes()
    instructions.write_text("Local rules\n")
    assert tool.sync_repo(tmp_path) == 0
    assert instructions.read_text() == "Local rules\n"


def test_sync_repo_refuses_what_is_not_a_task_repository(tmp_path):
    tool = _tool()
    assert tool.sync_repo(tmp_path) == 1
    assert tool.sync_repo(ROOT) == 1


def test_sync_installs_and_refreshes_only_the_shared_skill_files(tmp_path):
    tool = _tool()
    _old_task_repo(tmp_path)
    shared = tmp_path / ".agents/skills/aisle-task-builder"
    link = tmp_path / ".claude/skills/aisle-task-builder"
    source = ROOT / ".agents/skills/aisle-task-builder"
    for folder in (shared, link):
        local = folder.parent / "lab-notes/SKILL.md"
        local.parent.mkdir(parents=True)
        local.write_text("Local lab instructions")
    assert tool.sync_repo(tmp_path, dry_run=True) == 0
    assert not shared.exists() and not link.is_symlink()

    assert tool.sync_repo(tmp_path) == 0
    assert link.readlink() == Path("../../.agents/skills/aisle-task-builder")
    for name in ("SKILL.md", "agents/openai.yaml"):
        assert (shared / name).read_bytes() == (source / name).read_bytes()
        (shared / name).write_text("Old skill")
    assert (link / "SKILL.md").read_text() == "Old skill"
    (shared / "notes.md").write_text("Lab notes")
    assert tool.sync_repo(tmp_path) == 0
    for name in ("SKILL.md", "agents/openai.yaml"):
        assert (shared / name).read_bytes() == (source / name).read_bytes()
    assert (shared / "notes.md").read_text() == "Lab notes"
    for folder in (shared, link):
        assert (folder.parent / "lab-notes/SKILL.md").read_text() == "Local lab instructions"


def test_skill_rename_retires_template_files_and_keeps_local_edits(tmp_path, capsys):
    tool = _tool()
    _old_task_repo(tmp_path)
    shared = tmp_path / ".agents/skills/aisle-task"
    (shared / "agents").mkdir(parents=True)
    (shared / "SKILL.md").write_text("Local lab instructions")
    metadata = shared / "agents/openai.yaml"
    metadata.write_text(
        'interface:\n'
        '  display_name: "AISLE Task Author"\n'
        '  short_description: "Create, review and test AISLE benchmark tasks"\n'
        '  default_prompt: "Use $aisle-task to create an AISLE task from my experiment description '
        'and check it locally."\n'
    )
    old = tmp_path / ".claude/skills/aisle-task"
    old.parent.mkdir(parents=True)
    old.symlink_to("../../.agents/skills/aisle-task", target_is_directory=True)
    assert tool.sync_repo(tmp_path, dry_run=True) == 0
    assert old.is_symlink() and metadata.exists()

    assert tool.sync_repo(tmp_path) == 0
    assert not old.is_symlink() and not metadata.exists()
    assert (shared / "SKILL.md").read_text() == "Local lab instructions"
    assert (tmp_path / ".claude/skills/aisle-task-builder").samefile(tmp_path / ".agents/skills/aisle-task-builder")
    capsys.readouterr()
    assert tool.sync_repo(tmp_path) == 0
    assert capsys.readouterr().out.splitlines()[-1].startswith("0 change(s)")


@pytest.mark.parametrize("has_notes", [False, True])
def test_sync_links_a_claude_copy_without_removing_local_files(tmp_path, has_notes, capsys):
    tool = _tool()
    _old_task_repo(tmp_path)
    folder = tmp_path / ".claude/skills/aisle-task-builder"
    folder.mkdir(parents=True)
    old = folder / "SKILL.md"
    old.write_text("Old skill")
    if has_notes:
        (folder / "notes.md").write_text("Claude-only notes")
    assert tool.sync_repo(tmp_path, dry_run=True) == 0
    assert old.read_text() == "Old skill" and not folder.is_symlink()

    assert tool.sync_repo(tmp_path) == 0
    shared = tmp_path / ".agents/skills/aisle-task-builder"
    assert old.samefile(shared / "SKILL.md")
    if has_notes:
        assert old.readlink() == Path("../../../.agents/skills/aisle-task-builder/SKILL.md")
        assert (folder / "notes.md").read_text() == "Claude-only notes"
        assert not (shared / "notes.md").exists()
    else:
        assert folder.readlink() == Path("../../.agents/skills/aisle-task-builder")
    capsys.readouterr()
    assert tool.sync_repo(tmp_path) == 0
    assert capsys.readouterr().out.splitlines()[-1].startswith("0 change(s)")


def test_sync_repairs_a_misdirected_skill_link_without_touching_its_target(tmp_path):
    tool = _tool()
    _old_task_repo(tmp_path)
    link = tmp_path / ".claude/skills/aisle-task-builder"
    other = link.parent / "lab-notes"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text("Local lab instructions")
    link.symlink_to("lab-notes", target_is_directory=True)
    assert tool.sync_repo(tmp_path) == 0
    assert link.readlink() == Path("../../.agents/skills/aisle-task-builder")
    assert (other / "SKILL.md").read_text() == "Local lab instructions"


def test_new_tasks_cannot_take_an_example_name(tmp_path, monkeypatch):
    tool = _tool()
    monkeypatch.setattr(tool, "ROOT", tmp_path)
    assert tool.new("example-mine", "example-recorded") == 1


def test_a_failed_scaffold_leaves_no_partial_task(tmp_path, monkeypatch):
    tool = _tool()
    shutil.copytree(ROOT / "tasks/example-recorded", tmp_path / "tasks/example-recorded")
    monkeypatch.setattr(tool, "ROOT", tmp_path)

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(tool, "_scaffold", broken)
    with pytest.raises(OSError):
        tool.new("my-task", "example-recorded")
    assert sorted(p.name for p in (tmp_path / "tasks").iterdir()) == ["example-recorded"]


def test_bundle_records_what_each_trial_ran(tmp_path, monkeypatch):
    tool = _tool()
    monkeypatch.setattr(tool, "_git", lambda *args: "c" * 40)
    trial = tmp_path / "job/trial"
    (trial / "artifacts/state").mkdir(parents=True)
    (trial.parent / "lock.json").write_text("{}")
    (trial / "lock.json").write_text(json.dumps({"task": {"digest": "sha256:" + "a" * 64}}))
    (trial / "config.json").write_text(json.dumps({"agent": {"name": None, "import_path": "tools.suspend_agent:X"}}))
    (trial / "artifacts/state/ledger.json").write_text(json.dumps({"calls": [], "runtime_sha256": "b" * 64}))
    out = tmp_path / "results.tar.gz"
    assert tool.bundle(trial.parent, out) == 0
    with tarfile.open(out) as archive:
        manifest = json.load(archive.extractfile("manifest.json"))
    summary, = manifest["trials"]
    assert manifest["runtime_sha256"] == summary["runtime_sha256"] == "b" * 64
    assert summary["task_digest"] == "sha256:" + "a" * 64 and summary["agent"] == "tools.suspend_agent:X"


@pytest.mark.parametrize(("simulator", "oracle_reward", "runs", "status"), [
    (False, 0, [("nop", "1")], 0),
    (True, 1, [("oracle", "0"), ("nop", "1")], 0),
    (True, 0, [("oracle", "0"), ("nop", "1")], 1),
])
def test_live_check_runs_the_oracle_only_on_a_declared_simulator(tmp_path, monkeypatch, simulator, oracle_reward,
                                                                 runs, status):
    tool = _tool()
    task = tmp_path / "my-task"
    task.mkdir()
    (task / "task.toml").write_text(f'[metadata]\nfeedback = "live"\nsimulator = {str(simulator).lower()}\n')
    monkeypatch.setattr(tool, "ROOT", tmp_path)
    monkeypatch.setattr(tool, "static_problems", lambda task: [])
    seen = []

    def harbor(command, *, env, **kwargs):
        agent = command[command.index("-a") + 1]
        seen.append((agent, env["AISLE_LIVE"]))
        reward = Path(command[command.index("-o") + 1]) / "verifier/reward.txt"
        reward.parent.mkdir(parents=True)
        reward.write_text(str(oracle_reward if agent == "oracle" else 0))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(tool.subprocess, "run", harbor)
    assert tool.check(task, run=True) == status
    assert seen == runs


def test_simulator_is_only_for_live_tasks(tmp_path):
    tool = _tool()
    task = tmp_path / "t"
    shutil.copytree(ROOT / "tasks/example-recorded", task, ignore=shutil.ignore_patterns("__pycache__"))
    toml = task / "task.toml"
    toml.write_text(toml.read_text().replace('feedback = "recorded"', 'feedback = "recorded"\nsimulator = true'))
    assert any("simulator" in p for p in tool.static_problems(task))


def test_sync_repo_removes_retired_framework_workflows_only(tmp_path):
    tool = _tool()
    target = tmp_path / "aisle-task-mine"
    target.mkdir()
    _old_task_repo(target)
    assert tool.sync_repo(target) == 0
    retired, own = target / ".github/workflows/retired.yml", target / ".github/workflows/lab-checks.yml"
    retired.write_text("name: Retired\n")
    own.write_text("name: Lab checks\n")
    marker = json.loads((target / ".aisle-framework").read_text())
    marker["github_files"].append(str(Path("workflows/retired.yml")))
    (target / ".aisle-framework").write_text(json.dumps(marker))
    assert tool.sync_repo(target) == 0
    assert not retired.exists() and own.exists()
