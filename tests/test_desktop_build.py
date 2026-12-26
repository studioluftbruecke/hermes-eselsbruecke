"""The Desktop half's build box: the committed desktop/plugin.js, data/o200k_base.json and
THIRD_PARTY_NOTICES.md equal a fresh build, the runtime loader accepts the bundle, no vendored package
runs at Desktop's start and register() makes its contributions, Hermes' admission lint is clean
and the install scan says `safe`, and the JavaScript engines equal the Python ones on the parity
fixture. The Desktop behaviour tests (tests/test_desktop_outbox.mjs, tests/test_desktop_surfaces.mjs)
run here too.

Needs node and `npm ci` in desktop/build (the pinned packages); without them these tests are skipped,
and the PR says so. The loader scan reads Hermes' Desktop source and the Hermes checks run with
Hermes' own Python: both are found from HERMES_SOURCE (tests/esb_fakes.py `hermes_source`).
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from esb_fakes import ROOT, hermes_python, hermes_source

BUILD = ROOT / "desktop" / "build"
NODE = shutil.which("node")
SOURCE = hermes_source()
HERMES_PY = hermes_python(SOURCE)
needs_node = pytest.mark.skipif(not NODE or not (BUILD / "node_modules" / "esbuild").is_dir(),
                                reason="node and desktop/build/node_modules (npm ci) are needed for the Desktop build box")
needs_source = pytest.mark.skipif(SOURCE is None, reason="Hermes' source tree is needed: set HERMES_SOURCE")


def _last_json(text: str) -> dict:
    return json.loads(text.strip().splitlines()[-1])


def _build_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "HERMES_SOURCE"}
    if SOURCE is not None:
        env["HERMES_SOURCE"] = str(SOURCE)
    env.update(extra)
    return {k: v for k, v in env.items() if v is not None}


@pytest.fixture(scope="module")
def fresh_build(tmp_path_factory):
    out = tmp_path_factory.mktemp("esb-build")
    run = subprocess.run([NODE, str(BUILD / "build.mjs"), "--out", str(out)], capture_output=True, text=True,
                         timeout=600, env=_build_env())
    report = _last_json(run.stdout)
    report["_out"] = out
    return report


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


@needs_node
def test_committed_bundle_equals_a_fresh_build(fresh_build):
    assert fresh_build["plugin_js"]["sha256"] == _sha(ROOT / "desktop" / "plugin.js"), \
        "desktop/plugin.js is stale: run node desktop/build/build.mjs and commit it with the source change"
    assert fresh_build["ranks"]["sha256"] == _sha(ROOT / "data" / "o200k_base.json")
    assert fresh_build["notices"]["sha256"] == _sha(ROOT / "THIRD_PARTY_NOTICES.md"), \
        "THIRD_PARTY_NOTICES.md is stale: run node desktop/build/build.mjs and commit it"
    assert fresh_build["plugin_js"]["underCap"] and fresh_build["plugin_js"]["bytes"] < 4 * 1024 * 1024


@needs_node
@needs_source
def test_loader_accepts_it_and_no_vendored_package_runs_at_start(fresh_build):
    scan = fresh_build["loaderScan"]
    assert scan.get("ok") and scan["unsupported"] == [] and scan["controlRefused"], scan
    ev = fresh_build["evaluation"]
    print("evaluation CPU ms", ev["cpuMs"], "load", ev["loadAverage"])  # reported only: it follows the machine's load
    assert ev["vendoredIdle"], f"a function of {ev['largestRun']} characters runs at every Desktop start (a vendored package?)"
    assert ev["registered"]
    assert {":page", ":nav", ":chip", ":open", ":pad-add", "settings:toolbox"} <= set(ev["contributions"])
    assert fresh_build["ok"] is True


@needs_node
def test_the_start_check_sees_a_vendored_package_that_runs_too_early(tmp_path):
    """The smallest of them, so the check does not depend on Prettier's size or on the machine's speed."""
    copy = tmp_path / "plugin"
    shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns("node_modules", "tests", "docs", "__pycache__"))
    (copy / "desktop" / "build" / "node_modules").symlink_to(BUILD / "node_modules")
    index = copy / "desktop" / "src" / "index.js"
    index.write_text("import { tiktokenLite } from './vendor.js'\nglobalThis.early = tiktokenLite()\n"
                     + index.read_text(encoding="utf-8"), encoding="utf-8")
    run = subprocess.run([NODE, "build.mjs"], cwd=copy / "desktop" / "build", capture_output=True, text=True, timeout=600,
                         env=_build_env())
    report = _last_json(run.stdout)
    assert run.returncode == 1 and report["evaluation"]["vendoredIdle"] is False, report["evaluation"]


@needs_node
@pytest.mark.parametrize("source", [None, "empty"])
def test_build_fails_loudly_without_the_desktop_loader(source, tmp_path):
    """A missing runtime-loader.ts is a failed check, never a passed one."""
    env = _build_env(HERMES_SOURCE=str(tmp_path) if source else None)
    if not source:
        env.pop("HERMES_SOURCE", None)
    run = subprocess.run([NODE, str(BUILD / "build.mjs"), "--check-only"], capture_output=True, text=True, timeout=600, env=env)
    report = _last_json(run.stdout)
    scan = report["loaderScan"]
    assert run.returncode == 1 and report["ok"] is False, report
    assert "skipped" not in scan and not scan.get("ok")
    assert "HERMES_SOURCE" in scan["error"]
    if source:
        assert "runtime-loader.ts" in scan["error"] and str(tmp_path) in scan["error"]


@needs_node
@needs_source
@pytest.mark.skipif(HERMES_PY is None, reason="Hermes' own Python is needed for its lint and install scan")
def test_admission_lint_clean_and_install_scan_safe():
    run = subprocess.run([str(HERMES_PY), str(ROOT / "tests" / "hermes_checks.py"), str(ROOT)], capture_output=True, text=True,
                         timeout=600, env={**os.environ, "PYTHONPATH": str(SOURCE)})
    assert run.returncode == 0, run.stderr[-2000:]
    out = _last_json(run.stdout)
    print("install scan findings", out["findings"])
    print("private core imports", out["private_imports"])
    assert out["lint"] == []
    assert out["review"] == []  # no warning for the catalog reviewer (an app markup selector, a bridge call)
    assert out["verdict"] == "safe" and out["high"] == []
    # what `hermes plugins validate` warns about is exactly the two guarded imports test_release.py accepts
    assert {site.split(" ", 1)[1].split(".finite_turn_required")[0] for site in out["private_imports"]} == \
        {"hermes_time", "gateway.session_finite"}, out["private_imports"]


@needs_node
def test_javascript_engines_equal_the_python_ones():
    run = subprocess.run([NODE, str(ROOT / "tests" / "test_desktop_parity.mjs"), str(BUILD / "node_modules")],
                         capture_output=True, text=True, timeout=300)
    out = _last_json(run.stdout)
    assert out["failed"] == 0, out["failures"]
    assert out["cases"] >= 60


@pytest.mark.skipif(not NODE, reason="node is needed")
def test_parity_script_without_its_argument_says_how_to_run_it():
    run = subprocess.run([NODE, str(ROOT / "tests" / "test_desktop_parity.mjs")], capture_output=True, text=True, timeout=60)
    assert run.returncode == 2
    assert "usage: node test_desktop_parity.mjs <desktop/build/node_modules>" in run.stderr
    assert "TypeError" not in run.stderr


# Desktop behaviour in node against a fake backend (tests/desktop_harness.mjs): the outbox, timer
# errors, alerts and the hours label (outbox), the beside pane, palette rows and the regex worker
# (surfaces), the world clock's maths, places, smart paste and drafts (clock), the dashboard, chip and
# settings (dashboard), the world clock, pad and time-log pages (tools). Each prints one JSON line
# { cases, failed, failures }.
@needs_node
@pytest.mark.parametrize("name, minimum", [
    ("test_desktop_outbox.mjs", 11),
    ("test_desktop_surfaces.mjs", 12),
    ("test_desktop_clock.mjs", 9),
    ("test_desktop_dashboard.mjs", 23),
    ("test_desktop_tools.mjs", 21),
])
def test_desktop_behaviour(name, minimum):
    run = subprocess.run([NODE, str(ROOT / "tests" / name), str(BUILD / "node_modules")],
                         capture_output=True, text=True, timeout=300)
    assert run.stdout.strip(), run.stderr[-2000:]
    out = _last_json(run.stdout)
    assert out["failed"] == 0, out["failures"]
    assert out["cases"] >= minimum
    assert run.returncode == 0


def test_ci_rebuilds_the_generated_files_and_compares_each():
    yaml = pytest.importorskip("yaml")
    flow = yaml.safe_load((ROOT / ".github" / "workflows" / "bundle.yml").read_text(encoding="utf-8"))
    steps = flow["jobs"]["rebuild"]["steps"]
    runs = "\n".join(step.get("run", "") for step in steps)
    assert "npm ci" in runs and "node build.mjs --out" in runs
    for name in ("desktop/plugin.js", "data/o200k_base.json", "THIRD_PARTY_NOTICES.md"):
        assert name in runs, f"the workflow does not compare {name}"
    assert "cmp -s" in runs and "exit $status" in runs


def test_ci_builds_against_a_fixed_hermes_source_and_fixed_actions():
    """Upstream's default branch can move or rename the loader the build reads, so the job would go red
    without any change here; a tag can be moved, a commit cannot."""
    yaml = pytest.importorskip("yaml")
    flow = yaml.safe_load((ROOT / ".github" / "workflows" / "bundle.yml").read_text(encoding="utf-8"))
    steps = flow["jobs"]["rebuild"]["steps"]
    upstream = [s for s in steps if (s.get("with") or {}).get("repository") == "NousResearch/hermes-agent"]
    assert len(upstream) == 1 and re.fullmatch(r"[0-9a-f]{40}", str(upstream[0]["with"].get("ref", "")))
    for step in steps:
        if "uses" in step:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
