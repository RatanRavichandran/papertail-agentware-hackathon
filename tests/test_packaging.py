import re
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_dockerignore_keeps_secrets_and_state_out():
    rules = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert {
        ".env", "**/.env", ".git", ".venv", "data", ".superpowers",
        "web/node_modules", "*.bundle",
    } <= set(rules)


def test_constraints_cover_every_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    constraints = (ROOT / "constraints.txt").read_text(encoding="utf-8")
    for dependency in project["project"]["dependencies"]:
        name = re.split(r"[<>=!~;\[ ]", dependency, maxsplit=1)[0]
        assert re.search(rf"^{re.escape(name)}==[^\s*]+$", constraints, re.M | re.I), name


def test_image_never_names_the_env_file():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert ".env" not in dockerfile


def test_compose_publishes_loopback_only():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    port_blocks = re.findall(r"(?m)^    ports:\s*\n((?:^      - [^\n]+\n?)+)", compose)
    assert port_blocks
    ports = re.findall(r'^      - ["\']?([^"\'\n]+)', "".join(port_blocks), re.M)
    assert ports
    assert all(port.startswith("127.0.0.1:") for port in ports)
