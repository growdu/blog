"""Guard the actual shared command chain, not duplicate Python lists in YAML.

Missing knowledge snapshots once left 768 empty posts: Hexo printed ERROR but
returned zero. Both sites must execute the very same checked public build.
"""

import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = json.loads((REPO / "package.json").read_text(encoding="utf-8"))["scripts"]
BUILDER = runpy.run_path(str(REPO / "tools/build-site.py"))
JOBS = yaml.safe_load((REPO / ".github/workflows/deploy-site.yml").read_text(encoding="utf-8"))["jobs"]


def test_both_sites_run_the_shared_public_build_once_after_configuration():
    steps = JOBS["build"]["steps"]
    entry, = [step for step in steps if step.get("run") == "npm run build:public"]
    configure, = [step for step in steps if "site-release.py configure" in step.get("run", "")]
    assert not {"if", "continue-on-error"}.intersection(entry)
    assert configure["env"]["TARGET"] == "${{ inputs.target }}" and "if" not in configure
    assert steps.index(configure) < steps.index(entry)
    assert SCRIPTS["build:public"] == "python3 tools/build-site.py"
    assert list(BUILDER["STEPS"]) == [
        "npm run sync", "python3 tools/patch-theme.py", "python3 tools/copy-vendor.py",
        "hexo generate", "node tools/build-search-index.js", "python3 tools/verify-site.py",
    ]
    # Reintroducing a parallel hand-maintained command list defeats this contract.
    for command in (*BUILDER["STEPS"], *SCRIPTS["sync"].split(" && ")):
        assert command not in json.dumps(steps)


def test_sync_produces_all_required_snapshots_and_checks_the_journey_first():
    required = ["sync-hexo.py", "build-learning-path.py", "build-journey.py --check", "build-journey.py",
                "build-knowledge.py runtime", "build-knowledge.py pages", "build-updates.py",
                "build-reading-rank.py build", "build-study.py"]
    commands = SCRIPTS["sync"].split(" && ")
    assert [cmd.removeprefix("python3 tools/") for cmd in commands
            if cmd.removeprefix("python3 tools/") in required] == required
    assert all((REPO / "tools" / cmd.split()[0]).is_file() for cmd in required)


def test_vip_is_still_part_of_the_full_build_but_not_the_public_one():
    assert SCRIPTS["build"].split(" && ") == ["npm run build:public", "python3 tools/build-vip.py"]
    assert "build-vip" not in SCRIPTS["sync"]
    entry = yaml.safe_load((REPO / ".github/workflows/hexo.yml").read_text(encoding="utf-8"))["jobs"]
    assert "tools/build-vip.py" not in json.dumps(JOBS)
    assert [name for name, job in entry.items() if "tools/build-vip.py" in json.dumps(job)] == ["deploy-server"]


@pytest.mark.parametrize("body", ["raise SystemExit(9)", "print('ERROR page failed')", "print('\\033[31mFATAL error')"])
def test_command_failures_and_hexo_zero_exit_errors_abort_the_build(tmp_path, body):
    program = tmp_path / "fake.py"
    program.write_text(body, encoding="utf-8")
    with pytest.raises((SystemExit, subprocess.CalledProcessError)):
        BUILDER["run"](f"{sys.executable} {program}")
