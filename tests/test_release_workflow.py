"""Exercise the actual publication step without writing to GitHub."""

import os
import shutil
import subprocess

import pytest
import yaml


@pytest.fixture
def workflow(repo_root):
    return yaml.load((repo_root / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)


def test_only_release_publication_triggers_upload_and_deployment(workflow, repo_root):
    assert workflow["on"] == {
        "pull_request": "",
        "release": {"types": ["published"]},
    }
    assert workflow["jobs"]["publish"]["if"] == "github.event_name == 'release'"
    assert workflow["jobs"]["pages"]["needs"] == "publish"
    pages = yaml.load((repo_root / ".github/workflows/pages.yml").read_text(), Loader=yaml.BaseLoader)
    assert pages["on"] == {"workflow_call": ""}


def test_suites_use_one_mac_and_independent_ubuntu_jobs(workflow):
    jobs = workflow["jobs"]
    assert {name for name, job in jobs.items() if job.get("runs-on", "").startswith("macos-")} == {"runtime"}
    assert "strategy" not in jobs["runtime"]
    for name in ("build", "soundbar", "demo"):
        assert jobs[name]["runs-on"] == "ubuntu-latest"
    assert "needs" not in jobs["soundbar"], "The interface tests can start alongside the build"
    for name in ("runtime", "demo"):
        assert jobs[name]["needs"] == "build"

    commands = {
        "soundbar": ["node tests/test_soundbar_ui.cjs"],
        "demo": ["node tests/test_pages.cjs"],
        "runtime": [
            "python3 -m pytest -q",
            'E2E_RELEASE_PACKAGE="$PWD/dist/code-gossip.zip" node tests/test_soundbar_e2e.cjs',
        ],
    }
    for name, expected in commands.items():
        job = jobs[name]
        assert "continue-on-error" not in job
        steps = job["steps"]
        assert all("continue-on-error" not in step for step in steps)
        suites = [step for step in steps if "tests/test_" in step.get("run", "") or "pytest -q" in step.get("run", "")]
        assert [step["run"] for step in suites] == expected
        assert "if" not in suites[0]
        setup = next(step for step in steps if step.get("run") == "bash .github/scripts/install-browser.sh")
        assert steps.index(setup) < steps.index(suites[0])
        if name == "runtime":
            assert setup["id"] == "chromium"
            assert suites[1]["if"] == "${{ !cancelled() && steps.chromium.outcome == 'success' }}"
        assert not any("build_pages.py" in step.get("run", "") or "package_release.py" in step.get("run", "")
                       for step in steps)


def test_website_is_tested_with_package_then_deployed_without_rebuilding(workflow, repo_root):
    pages = yaml.load((repo_root / ".github/workflows/pages.yml").read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["build"]["steps"]
    build = next(step for step in steps if step.get("name") == "Build matching website")
    assert build["env"]["PACKAGE_TAG"] == "${{ github.event_name == 'release' && github.event.release.tag_name || '1.2.3' }}"
    assert '--tag "$PACKAGE_TAG" --package dist/code-gossip.zip' in build["run"]
    upload = next(step for step in steps if step.get("with", {}).get("name") == "website-candidate")
    assert steps.index(build) < steps.index(upload)
    assert upload["with"]["include-hidden-files"] == "true"
    jobs = workflow["jobs"]
    for job, expected in (
        ("soundbar", {}),
        ("runtime", {"installation-package": "dist"}),
        ("demo", {"installation-package": "dist", "website-candidate": "dist/pages"}),
    ):
        downloads = {step["with"]["name"]: step["with"]["path"] for step in jobs[job]["steps"]
                     if "download-artifact@" in step.get("uses", "") and "if" not in step}
        assert downloads == expected
    demo = jobs["demo"]["steps"]
    verify = next(step for step in demo if "scripts/verify_pages.py" in step.get("run", ""))
    assert verify["env"] == {**build["env"], "SOURCE_COMMIT": "${{ github.sha }}"}
    assert '--site dist/pages --package dist/code-gossip.zip --tag "$PACKAGE_TAG" --commit "$SOURCE_COMMIT"' in verify["run"]
    playback = next(step for step in demo if step.get("run") == "node tests/test_pages.cjs")
    assert "if" not in verify and demo.index(verify) < demo.index(playback)
    deploy_steps = pages["jobs"]["deploy"]["steps"]
    assert any(step.get("with", {}).get("name") == "website-candidate" for step in deploy_steps)
    verification = next(step for step in deploy_steps if step.get("name") == "Verify the tested website and installer")
    assert verification["env"]["RELEASE_TAG"] == "${{ github.event.release.tag_name }}"
    assert verification["env"]["RELEASE_COMMIT"] == "${{ github.sha }}"
    assert 'scripts/verify_pages.py' in verification["run"]
    assert not any('build_pages.py' in step.get('run', '') for step in deploy_steps)
    upload_pages = next(step for step in deploy_steps if step.get("name") == "Upload website to Pages")
    assert upload_pages["with"]["path"] == "dist/pages"
    for name in ("Configure Pages", "Upload website to Pages", "Deploy website"):
        assert next(s for s in deploy_steps if s.get("name") == name)["if"] == "steps.latest.outputs.deploy == 'true'"


@pytest.mark.parametrize("failed_job,result", [(None, "success")] + [
    (job, result) for job in ("build", "soundbar", "demo", "runtime")
    for result in ("failure", "cancelled", "skipped")
])
def test_parallel_checks_gate_publication(workflow, failed_job, result):
    jobs = workflow["jobs"]
    gate = jobs["test"]
    assert gate["if"] == "always()", "A skipped suite must not hide a failed check"
    assert set(gate["needs"]) == {"build", "soundbar", "demo", "runtime"}
    assert jobs["publish"]["needs"] == "test"
    step = gate["steps"][0]
    expected = {job.upper() + "_RESULT": job for job in gate["needs"]}
    assert step["env"] == {key: "${{ needs." + job + ".result }}" for key, job in expected.items()}
    env = {**os.environ, **{key: result if job == failed_job else "success" for key, job in expected.items()}}
    completed = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], env=env)
    assert (completed.returncode == 0) == (failed_job is None)


@pytest.mark.parametrize("assets,lookup_failure,upload_failure,published,uploads,success", [
    ("", "0", "0", "identical", True, True),
    ("other.zip", "0", "0", "identical", True, True),
    ("code-gossip.zip", "0", "0", "identical", False, True),
    ("code-gossip.zip", "0", "0", "different", False, False),
    ("", "1", "0", "identical", False, False),
    ("", "0", "1", "identical", True, False),
])
def test_publish_step(workflow, tmp_path, assets, lookup_failure, upload_failure, published, uploads, success):
    gh = tmp_path / "gh"
    gh.write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$GH_CALLS"
case "$1 $2" in
  "release view")
    test "$LOOKUP_FAILURE" = 0 || exit 1
    printf '%s\\n' "$EXISTING_ASSETS" ;;
  "release upload") test "$UPLOAD_FAILURE" = 0 ;;
  "release download") printf '%s' "$PUBLISHED" > "$RUNNER_TEMP/published-package/code-gossip.zip" ;;
  *) exit 99 ;;
esac
''')
    gh.chmod(0o755)
    calls = tmp_path / "calls"
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist/code-gossip.zip").write_text("identical")
    step = workflow["jobs"]["publish"]["steps"][-1]
    assert step["env"]["RELEASE_TAG"] == "${{ github.event.release.tag_name }}"
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=tmp_path, env={
        **os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "GH_CALLS": str(calls), "RELEASE_TAG": "0.9.2", "EXISTING_ASSETS": assets,
        "LOOKUP_FAILURE": lookup_failure, "UPLOAD_FAILURE": upload_failure,
        "RUNNER_TEMP": str(tmp_path), "PUBLISHED": published,
    }, capture_output=True, text=True)
    assert (result.returncode == 0) == success, result.stderr
    commands = calls.read_text().splitlines()
    assert commands[0].startswith("release view 0.9.2 --json assets --jq ")
    assert [c for c in commands if c.startswith("release upload")] == (["release upload 0.9.2 dist/code-gossip.zip"] if uploads else [])
    assert all(c.startswith(("release view", "release upload", "release download")) for c in commands)


@pytest.mark.parametrize("latest,deploy", [("1.2.3", True), ("1.2.4", False)])
def test_older_release_cannot_overwrite_latest_page(repo_root, tmp_path, latest, deploy):
    pages = yaml.load((repo_root / ".github/workflows/pages.yml").read_text(), Loader=yaml.BaseLoader)
    step = next(s for s in pages["jobs"]["deploy"]["steps"] if s.get("id") == "latest")
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$LATEST"\n')
    gh.chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], check=True, env={
        **os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "LATEST": latest, "RELEASE_TAG": "1.2.3", "GITHUB_OUTPUT": str(output),
    })
    assert ("deploy=true" in output.read_text()) == deploy
