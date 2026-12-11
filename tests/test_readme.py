import re
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_settings_table_lists_every_variable_config_reads():
    config = (ROOT / "src/sheet_to_midi/config.py").read_text()
    read = set(re.findall(r'"([A-Z][A-Z0-9_]+)"', config))
    readme = (ROOT / "README.md").read_text()
    table = readme.split("## Settings", 1)[1].split("\n## ", 1)[0]
    listed = set(re.findall(r"^\| `([A-Z][A-Z0-9_]+)` \|", table, flags=re.MULTILINE))
    assert read <= listed
    assert "PORT" in listed
