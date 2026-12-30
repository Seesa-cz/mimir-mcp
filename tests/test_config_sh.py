"""config.yaml parsing in src/mimir_config.sh."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def resolve(tmp_path, yaml_text, var):
    (tmp_path / "mimir").mkdir(exist_ok=True)
    (tmp_path / "mimir" / "config.yaml").write_text(yaml_text)
    script = 'source "$1"; mimir_resolve_config; printf %s "${!2}"'
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script, "_", str(ROOT / "src/mimir_config.sh"), var],
        env={"HOME": "/home/u", "PATH": "/usr/bin:/bin", "XDG_CONFIG_HOME": str(tmp_path), "APP_DIR": str(tmp_path)},
        capture_output=True, text=True, check=True).stdout


@pytest.mark.parametrize("raw,expected", [
    ("~/notes", "/home/u/notes"),
    ("~/notes          # read-only", "/home/u/notes"),
    ("/a b/c\t# x # y", "/a b/c"),
    ("/a#b", "/a#b"),
    ('"/a # b"', "/a # b"),
    ('"/a # b"  # comment "quoted"', "/a # b"),
    ("'~/n' # it's", "/home/u/n"),
    ("# only a comment", ""),
    ("", ""),
])
def test_value_and_comment(tmp_path, raw, expected):
    assert resolve(tmp_path, f"index_dir: {raw}\n", "MIMIR_INDEX_DIR") == expected


def test_template_options_can_be_uncommented(tmp_path):
    template = (ROOT / "config.yaml.template").read_text()
    options = re.findall(r"^# [* ] ([a-z_]+: ?.*)$", template, re.MULTILINE)
    text = "\n".join(options)
    assert len(options) > 15
    for var, expected in {
        "MIMIR_INDEX_DIR": "/home/u/obsidian", "MIMIR_PORT": "65501", "MIMIR_CHROMA_DIR": "<app_dir>/.chroma",
        "MIMIR_SYNC_INTERVAL": "5", "MIMIR_AUTH_TOKEN": "", "MIMIR_BIND_HOST": "127.0.0.1",
        "MIMIR_USAGE_LOG_DETAIL": "summary", "MIMIR_UPGRADE_CHECK_INTERVAL": "360",
    }.items():
        assert resolve(tmp_path, text, var) == expected
