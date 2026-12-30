"""Release graph, permissions and failure propagation (all checks are offline).

2026-11-13: an interactive SSH prompt and then over-eager cancellation each
froze publication. Bound actual jobs, never cancel a running release, and
never hold a lock for the other site. YAML parsing keeps comments out of the
contract. PyYAML is already a required dependency of sync and the test suite.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github/workflows"


def workflow(name):
    # BaseLoader preserves the Actions key "on" rather than treating it as True.
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


DEPLOY = workflow("hexo.yml")
GUARD = workflow("site-guard.yml")
SITE = workflow("deploy-site.yml")
BUILD = SITE["jobs"]["build"]
SERVER = DEPLOY["jobs"]["deploy-server"]
PAGES = SITE["jobs"]["deploy-github-pages"]


def steps(job, action):
    return [s for s in job["steps"] if s.get("uses", "").startswith(f"actions/{action}@")]


def code(job):
    return "\n".join(line for step in job["steps"] for line in step.get("run", "").splitlines()
                     if not line.strip().startswith("#"))


def test_master_and_dispatch_both_require_the_same_quality_gate():
    assert DEPLOY["on"]["push"]["branches"] == ["master"]
    assert "workflow_dispatch" in DEPLOY["on"]
    jobs = DEPLOY["jobs"]
    assert set(jobs) == {"quality", "primary", "mirror", "deploy-server"}
    assert jobs["quality"] == {"if": "github.ref == 'refs/heads/master'",
                               "uses": "./.github/workflows/site-guard.yml"}
    assert "workflow_call" in GUARD["on"] and "pull_request" in GUARD["on"]
    assert set(GUARD["jobs"]) == {"labs", "guard"}
    assert "npm run test:labs" in code(GUARD["jobs"]["labs"])
    assert GUARD["permissions"] == DEPLOY["permissions"] == {"contents": "read"}
    assert "secrets." not in json.dumps(GUARD)
    assert "workflow_call" in SITE["on"] and len(SITE["on"]) == 1
    assert set(SITE["jobs"]) == {"build", "deploy-github-pages"}
    assert BUILD["if"] == "github.ref == 'refs/heads/master'" and "needs" not in BUILD
    for job in [*GUARD["jobs"].values(), BUILD, SERVER, PAGES]:
        assert "continue-on-error" not in job
        assert all("continue-on-error" not in step for step in job["steps"])
    for target, publish in (("primary", SERVER), ("mirror", PAGES)):
        call = jobs[target]
        assert call["uses"] == "./.github/workflows/deploy-site.yml"
        assert call["with"] == {"target": target}
        assert call["needs"] == "quality"
        assert not {"if", "secrets", "continue-on-error"}.intersection(call)
    assert "secrets" not in SITE["on"]["workflow_call"] and "secrets." not in json.dumps(SITE)
    assert SITE["on"]["workflow_call"]["outputs"]["version"]["value"] == "${{ jobs.build.outputs.version }}"
    assert SERVER["needs"] == "primary" and SERVER["if"] == "github.ref == 'refs/heads/master'"
    assert PAGES["needs"] == "build" and PAGES["if"] == "inputs.target == 'mirror' && github.ref == 'refs/heads/master'"
    assert SERVER["steps"][0]["env"] == {"PIN": "${{ secrets.VIP_ACTIVE_KEY_SHA256 }}",
                                         "HOST_KEYS": "${{ secrets.DEPLOY_KNOWN_HOSTS }}"}


def test_sites_queue_independently_without_cancelling_running_versions():
    assert "concurrency" not in DEPLOY and "concurrency" not in SITE
    locks = [DEPLOY["jobs"][target]["concurrency"] for target in ("deploy-server", "mirror")]
    assert len({lock["group"] for lock in locks}) == 2
    for lock in locks:
        assert re.fullmatch(r"[a-z-]+", lock["group"]) and lock["cancel-in-progress"] == "false"
    for config in (DEPLOY, SITE, GUARD, workflow("reading-rank.yml")):
        for job in config["jobs"].values():
            if "uses" in job:  # workflow_call has no runner and disallows timeout-minutes.
                assert (REPO / job["uses"]).is_file()
            else:
                assert job["timeout-minutes"] == "30"


def test_locked_node_and_python_versions_and_real_lock_file():
    for job in [BUILD, *GUARD["jobs"].values()]:
        setup, = steps(job, "setup-node")
        assert setup["with"] == {"node-version": "22", "cache": "npm"}
        assert "npm ci " in code(job) and "npm install" not in code(job)
    for job in [BUILD, SERVER, PAGES, GUARD["jobs"]["guard"], workflow("reading-rank.yml")["jobs"]["refresh"]]:
        setup, = steps(job, "setup-python")
        assert setup["with"]["python-version"] == "3.12"
    lock = REPO / "package-lock.json"
    assert json.loads(lock.read_text())["lockfileVersion"] >= 3
    # Locally a new lock may be awaiting staging. CI checks a clean checkout.
    assert subprocess.run(["git", "check-ignore", lock.name], cwd=REPO).returncode == 1
    if os.environ.get("GITHUB_ACTIONS") == "true":
        subprocess.run(["git", "ls-files", "--error-unmatch", lock.name], cwd=REPO, check=True)


@pytest.mark.parametrize("rc", [0, 1, 2, 3, 4, 5, 137])
def test_guard_syncs_before_bootstrap_and_keeps_the_real_pytest_status(tmp_path, rc):
    guard = GUARD["jobs"]["guard"]
    assert steps(guard, "checkout")[0]["with"]["fetch-depth"] == "0"
    script = code(guard)
    assert script.index("npm run build:public") < script.index("test -d source/_posts") < script.index(
        "build-knowledge.py validate --check-coverage") < script.index("pytest tests/")
    assert script.index("npm run build:public") < script.index("tools/check-mermaid.py --list")
    step, = [s for s in guard["steps"] if "pytest tests/" in s.get("run", "")]
    # Execute the actual shell under the runner's errexit + pipefail. Collection
    # failures, internal errors and signals need not print a FAILED or ERROR line.
    stub = 'python3() { if (( RC == 1 )); then echo "FAILED fake"; fi; return "$RC"; }\n'
    proc = subprocess.run(["bash", "-eo", "pipefail", "-c", stub + step["run"]],
                          env={**os.environ, "RC": str(rc), "RUNNER_TEMP": str(tmp_path)},
                          text=True, capture_output=True)
    assert proc.returncode == rc, proc.stderr
    if rc == 1:
        assert "::error" in proc.stdout


def test_no_private_data_in_artifacts_or_mirror():
    assert BUILD["permissions"] == {"contents": "read"}
    assert DEPLOY["jobs"]["primary"]["permissions"] == {"contents": "read"}
    assert SERVER["permissions"] == {"contents": "read", "issues": "write"}
    assert DEPLOY["jobs"]["mirror"]["permissions"] == {
        "contents": "read", "pages": "write", "id-token": "write"}
    for job in [BUILD, PAGES, *GUARD["jobs"].values()]:
        assert not re.search(r"secrets\.|vip|init-gitalk-issues", json.dumps(job), re.I)
    assert SERVER["environment"] == "production" and PAGES["environment"]["name"] == "github-pages"
    assert all(not steps(job, "upload-artifact") and not steps(job, "upload-pages-artifact")
               for job in (SERVER, PAGES))
    for target, action in (("primary", "upload-artifact"), ("mirror", "upload-pages-artifact")):
        upload, = steps(BUILD, action)
        assert upload["if"] == f"inputs.target == '{target}'"
        assert upload["with"]["path"] == "./public"
        assert all("path" == key or "path" not in key for key in upload["with"])
        finalize = next(s for s in BUILD["steps"] if "site-release.py finalize" in s.get("run", ""))
        assert BUILD["steps"].index(finalize) < BUILD["steps"].index(upload)
    download, = steps(SERVER, "download-artifact")
    assert download["with"] == {"name": "blog-public", "path": "./public"}
    assert steps(BUILD, "upload-artifact")[0]["with"]["name"] == "blog-public"
    assert steps(BUILD, "upload-artifact")[0]["with"]["include-hidden-files"] == "true"
    for path in WORKFLOWS.glob("*.yml"):
        assert not re.search(r"vip-service|vip-unlock|systemctl|quiz\.json|pay\.json|afdian\.json",
                             json.dumps(workflow(path.name)))


def test_encrypted_vip_only_after_public_artifact_and_before_rsync():
    _, private = steps(SERVER, "checkout")
    args = private["with"]
    assert args["repository"] == "growduai/vip" and args["ref"] == "main"
    assert args["path"] == ".private-vip" and args["persist-credentials"] == "false"
    assert args["ssh-key"] == "${{ secrets.DEPLOY_VIP_KEY }}"
    assert args["sparse-checkout"].splitlines() == ["/_index.md", "/*/*/index.md", "/content-key", "/vvip.json"]
    assert SERVER["steps"].index(steps(SERVER, "download-artifact")[0]) < SERVER["steps"].index(private)
    script = code(SERVER)
    assert script.index("site-release.py check-key") < script.index(
        "tools/build-vip.py --vip-dir .private-vip --out public/vip >/dev/null 2>&1") < script.index(
        "site-release.py check-vip") < script.index("rm -rf -- .private-vip") < script.index("rsync -")
    assert "--gen-key" not in script and "VIP_ACTIVE_KEY_SHA256" in json.dumps(SERVER)
    assert "./public/" in script


def test_ssh_is_pinned_non_interactive_and_release_switch_is_atomic():
    script = code(SERVER)
    opts = re.search(r'SSH_OPTS="([^"]+)"', script).group(1)
    assert all(flag in opts for flag in ("BatchMode=yes", "ConnectTimeout=20", "StrictHostKeyChecking=yes"))
    assert "ssh-keyscan" not in script
    assert script.index("${DEPLOY_KNOWN_HOSTS:?}") < script.index("ssh ${SSH_OPTS}")
    calls = [line for line in script.splitlines() if re.search(r"\bssh\s", line)]
    assert len(calls) >= 4 and all("${SSH_OPTS}" in line for line in calls)
    assert "--link-dest" in script and "--checksum" in script
    assert script.index("rsync -") < script.index("ln -sfn") < script.index("mv -Tf") < script.index("tail -n +11")


def test_post_deploy_probes_use_the_actual_artifact_version():
    assert BUILD["outputs"]["version"] == "${{ steps.release.outputs.version }}"
    for target, job in (("primary", SERVER), ("mirror", PAGES)):
        last = job["steps"][-1]
        dependency = "primary" if target == "primary" else "build"
        assert last["env"]["VERSION"] == "${{ needs." + dependency + ".outputs.version }}"
        assert last["run"] == f'python3 tools/site-release.py smoke {target} --version "$VERSION"'
    assert steps(PAGES, "deploy-pages")


def test_only_one_place_creates_shared_gitalk_issues():
    creators = [step for path in WORKFLOWS.glob("*.yml") for job in workflow(path.name)["jobs"].values()
                for step in job.get("steps", []) if "init-gitalk-issues.js" in step.get("run", "")]
    creator, = creators
    assert creator in SERVER["steps"]
    assert creator["env"] == {"GITHUB_TOKEN": "${{ github.token }}", "GITALK_SITE_URL": "https://growdu.cn",
                              "GITALK_SITE_ROOT": "/"}


def test_font_subsetting_remains_an_optional_optimization_for_both_sites():
    subset, = [s for s in BUILD["steps"] if "tools/subset-icons.py" in s.get("run", "")]
    assert "if" not in subset and "|| echo '::warning::" in subset["run"]
