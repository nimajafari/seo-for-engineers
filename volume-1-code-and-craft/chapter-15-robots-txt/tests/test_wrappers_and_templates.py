"""The Google-parser shell wrapper (with a stand-in binary), the URL
lists the shell and Node scripts share with tests/robots-tests.yaml,
the Jinja template, and the nginx map."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys

import jinja2
import pytest
import yaml
from conftest import CHAPTER, load_script

CI = load_script("robots-ci-check.py", "robots_ci_check_for_wrappers")
SUITE = yaml.safe_load((CHAPTER / "tests" / "robots-tests.yaml").read_text())
SHELL = CHAPTER / "check-robots-google-parser.sh"
NODE = CHAPTER / "check-robots-nodejs.mjs"

SHIPPING = "User-agent: *\nDisallow: /admin/\nDisallow: /cart\nDisallow: /account/\nDisallow: /search\n"


def googlebot_urls(key):
    return [e["url"] for e in SUITE[key] if e["user_agent"] == "Googlebot"]


# The shared URL lists -------------------------------------------------------------

def shell_list(name):
    block = re.search(rf"{name}=\((.*?)\)", SHELL.read_text(), re.DOTALL).group(1)
    return re.findall(r'"([^"]+)"', block)


def node_list(name):
    text = NODE.read_text()
    origin = re.search(r"ORIGIN = '([^']+)'", text).group(1)
    block = re.search(rf"{name} = \[(.*?)\]", text, re.DOTALL).group(1)
    return [origin + p for p in re.findall(r"'([^']+)'", block)]


@pytest.mark.parametrize("key, shell_name, node_name", [
    ("allowed", "CRAWLABLE_URLS", "MUST_BE_CRAWLABLE"),
    ("blocked", "BLOCKED_URLS", "MUST_BE_BLOCKED"),
])
def test_shell_and_node_lists_match_the_suite(key, shell_name, node_name):
    assert shell_list(shell_name) == googlebot_urls(key)
    assert node_list(node_name) == googlebot_urls(key)


# The shell wrapper ------------------------------------------------------------------

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@pytest.fixture
def fake_robots(tmp_path):
    """A stand-in for Google's binary with its output format and exit
    codes (0 allowed, 1 disallowed), deciding with robots-ci-check.py.
    The URL .../broken makes it fail with exit 2."""
    script = tmp_path / "robots"
    script.write_text(
        f"#!{sys.executable}\n"
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('ci', {str(CHAPTER / 'robots-ci-check.py')!r})\n"
        "ci = importlib.util.module_from_spec(spec); spec.loader.exec_module(ci)\n"
        "path, agent, url = sys.argv[1:4]\n"
        "if url.endswith('/broken'):\n"
        "    print('cannot read', file=sys.stderr); sys.exit(2)\n"
        "ok = ci.is_allowed(ci.parse_robots(open(path, encoding='utf-8').read()), agent, url)\n"
        "print(f\"user-agent '{agent}' with URI '{url}': {'ALLOWED' if ok else 'DISALLOWED'}\")\n"
        "sys.exit(0 if ok else 1)\n"
    )
    script.chmod(0o755)
    return script


def run_shell(robots_text, binary, tmp_path):
    robots = tmp_path / "robots.txt"
    robots.write_text(robots_text)
    return subprocess.run(["bash", str(SHELL), str(robots)], capture_output=True, text=True, check=False,
                          env={"PATH": "/usr/bin:/bin", "ROBOTS_BIN": str(binary)})


@needs_bash
def test_shell_wrapper_passes_the_shipping_file(fake_robots, tmp_path):
    result = run_shell(SHIPPING, fake_robots, tmp_path)
    assert result.returncode == 0, result.stdout
    assert result.stdout.strip() == "OK: all assertions passed"


@needs_bash
def test_shell_wrapper_reports_every_failure(fake_robots, tmp_path):
    result = run_shell("User-agent: *\nDisallow: /\n", fake_robots, tmp_path)
    assert result.returncode == 1
    assert result.stdout.count("should be ALLOWED but got DISALLOWED") == len(googlebot_urls("allowed"))


@needs_bash
def test_shell_wrapper_reports_binary_errors(tmp_path):
    broken = tmp_path / "robots"
    broken.write_text("#!/bin/sh\necho 'cannot read file' >&2\nexit 2\n")
    broken.chmod(0o755)
    result = run_shell(SHIPPING, broken, tmp_path)
    assert result.returncode == 1
    assert "ERROR (exit 2): cannot read file" in result.stdout


@needs_bash
@pytest.mark.parametrize("missing", ["file", "binary"])
def test_shell_wrapper_setup_errors_exit_two(fake_robots, tmp_path, missing):
    args = ["bash", str(SHELL), str(tmp_path / "nope.txt") if missing == "file" else str(SHELL)]
    env = {"PATH": "/usr/bin:/bin", "ROBOTS_BIN": str(fake_robots) if missing == "file" else "no-such-robots"}
    assert subprocess.run(args, capture_output=True, env=env, check=False).returncode == 2


# The Jinja template and the nginx map ------------------------------------------------------

def render(**context):
    def _raise(message):
        raise RuntimeError(message)

    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(CHAPTER)),
                             undefined=jinja2.StrictUndefined, trim_blocks=True)
    env.globals["fail"] = _raise
    return env.get_template("robots.txt.j2").render(**context)


def sanity(text):
    return {f.check for f in CI.run_sanity_checks(CI.parse_robots(text), text, False)}


def test_template_production_body():
    body = render(environment="production")
    assert body.startswith("User-agent: *\n")
    assert sanity(body) == set()


@pytest.mark.parametrize("environment", ["staging", "preview", "dev"])
def test_template_non_production_blocks_everything(environment):
    assert "catch_all_disallow" in sanity(render(environment=environment))


@pytest.mark.parametrize("context, error", [
    ({"environment": "prod"}, RuntimeError),
    ({"environment": None}, RuntimeError),
    ({}, jinja2.UndefinedError),
])
def test_template_fails_loudly_on_unknown_environments(context, error):
    with pytest.raises(error):
        render(**context)


def nginx_bodies():
    text = (CHAPTER / "serve-robots-nginx.conf").read_text()
    block = re.search(r"map \$host \$robots_body \{(.*?)\n\}", text, re.DOTALL).group(1)
    return {key: value.encode().decode("unicode_escape")
            for key, value in re.findall(r'^\s*("[^"]+"|default)\s+"([^"]*)";', block, re.MULTILINE)}


def test_nginx_map_bodies():
    bodies = nginx_bodies()
    assert "catch_all_disallow" in sanity(bodies["default"])
    production = [v for k, v in bodies.items() if k != "default"]
    assert production and all(sanity(body) == set() for body in production)


def test_nginx_sets_content_type_without_a_second_header():
    text = (CHAPTER / "serve-robots-nginx.conf").read_text()
    location = re.search(r"location = /robots\.txt \{(.*?)\}", text, re.DOTALL).group(1)
    assert "default_type text/plain;" in location
    assert "add_header Content-Type" not in location
