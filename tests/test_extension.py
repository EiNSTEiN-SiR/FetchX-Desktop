"""Static checks of the MV3 extension plus its rules (Node) and the wire contract it relies on."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

EXT = Path(__file__).resolve().parent.parent / "browser_extension"


def manifest() -> dict:
    return json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))


def test_manifest_is_mv3_and_references_exist():
    m = manifest()
    assert m["manifest_version"] == 3
    refs = [m["background"]["service_worker"], m["action"]["default_popup"], m["options_ui"]["page"]]
    refs += [p for cs in m["content_scripts"] for p in cs["js"]]
    refs += list(m["icons"].values()) + list(m["action"]["default_icon"].values())
    for ref in refs:
        assert (EXT / ref).is_file(), ref
    assert {"downloads", "storage", "cookies", "webRequest"} <= set(m["permissions"])
    assert "onDeterminingFilename" in (EXT / "background.js").read_text(encoding="utf-8")


def test_html_pages_reference_existing_files():
    for page in ("popup.html", "options.html"):
        html = (EXT / page).read_text(encoding="utf-8")
        for ref in re.findall(r'(?:src|href)="([^"]+)"', html):
            assert (EXT / ref).is_file(), f"{page}: {ref}"


def test_extension_only_calls_documented_endpoints():
    from core import ipc_server

    doc = ipc_server.__doc__ or ""
    src = (EXT / "background.js").read_text(encoding="utf-8")
    for path in set(re.findall(r'api\("(/[a-z/]+)"', src)):
        assert path in doc, path


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_rules_and_syntax():
    for f in ("background.js", "rules.js", "content.js", "popup.js", "options.js"):
        r = subprocess.run(["node", "--check", str(EXT / f)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    r = subprocess.run(["node", "--test", str(EXT / "rules.test.mjs")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
