"""The page's routes run the code of an update. Hermes imports `dashboard/plugin_api.py` again after one;
the import has to load the updated package and leave the one before it alone."""
import importlib.util
import json
import re
import shutil
import sys

import pytest

from esb_fakes import ROOT

NAME = "hermes_dashboard_plugin_eselsbruecke"  # the name Hermes imports the file under


@pytest.fixture
def folder(tmp_path):
    pytest.importorskip("fastapi")
    copy = tmp_path / "eselsbruecke"
    shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns("node_modules", "tests", "docs", "desktop", "__pycache__"))
    before = set(sys.modules)
    yield copy
    for name in set(sys.modules) - before:
        if name.startswith((NAME, "hermes_eselsbruecke_dashboard")):
            del sys.modules[name]


def _mount(folder):
    """The file as Hermes imports it: a new module under the same name each time."""
    spec = importlib.util.spec_from_file_location(NAME, folder / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[NAME] = module
    spec.loader.exec_module(module)
    return module


def _release(folder, version):
    for name, pattern in (("plugin.yaml", r'(?m)^version: .*$'), ("dashboard/manifest.json", r'"version": "[^"]*"')):
        path = folder / name
        line = f'version: "{version}"' if name == "plugin.yaml" else f'"version": "{version}"'
        path.write_text(re.sub(pattern, line, path.read_text(encoding="utf-8"), count=1), encoding="utf-8")
    api = folder / "api.py"
    api.write_text(api.read_text(encoding="utf-8").replace("SCHEMA = 1\n", "SCHEMA = 7\n"), encoding="utf-8")


def _health(module):
    body = json.loads(module.health().body)
    return body["version"], body["schema"]


def test_routes_mounted_after_an_update_run_its_code_and_the_old_ones_keep_theirs(folder):
    old = _mount(folder)
    was = _health(old)
    _release(folder, "9.9.9")
    new = _mount(folder)
    assert _health(new) == ("9.9.9", 7)
    assert _health(old) == was


def test_every_release_changes_what_hermes_watches_and_an_update_that_does_not_load_fails_the_import(folder):
    revision = pytest.importorskip("hermes_cli.plugins_revision")
    before = revision.source_digest(str(folder / "dashboard"))
    _release(folder, "9.9.9")
    assert revision.source_digest(str(folder / "dashboard")) != before
    (folder / "api.py").write_text("raise RuntimeError('half an update')\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="half an update"):
        _mount(folder)
