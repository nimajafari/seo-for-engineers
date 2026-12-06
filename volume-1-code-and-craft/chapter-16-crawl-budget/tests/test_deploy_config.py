"""Checks on the Worker's Wrangler config and the chapter's packaging."""

from __future__ import annotations

import datetime
import json
import re

from conftest import CHAPTER


def load_jsonc(path):
    text = "\n".join(line for line in path.read_text().splitlines() if not line.lstrip().startswith("//"))
    return json.loads(text)


def test_wrangler_config_is_deployable():
    config = load_jsonc(CHAPTER / "wrangler.jsonc")
    assert (CHAPTER / config["main"]).is_file()
    assert config["name"]
    # Wrangler refuses to deploy without a compatibility date.
    date = datetime.date.fromisoformat(config["compatibility_date"])
    assert date <= datetime.date.today()


def test_package_json_marks_the_worker_as_an_es_module():
    package = json.loads((CHAPTER / "package.json").read_text())
    assert package["type"] == "module"
    assert "dependencies" not in package


def test_requirements_list_only_what_is_used():
    names = {
        re.split(r"[<>=!~ ]", line, maxsplit=1)[0].lower()
        for line in (CHAPTER / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert names == {"certifi", "pytest"}
