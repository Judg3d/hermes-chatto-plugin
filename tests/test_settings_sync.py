import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _names(path, pattern):
    text = (ROOT / path).read_text()
    return set(re.findall(pattern, text, re.MULTILINE))


def test_setting_names_in_step(adapter_module):
    yaml_names = _names("plugin.yaml", r"^  - name: (CHATTO_\w+)")
    docs_names = _names("DOCS.md", r"^\| `(CHATTO_\w+)` \|")
    config_names = {env for _, env, _ in adapter_module._CONFIG}
    assert yaml_names == docs_names, sorted(yaml_names ^ docs_names)
    expected = yaml_names - {"CHATTO_API_KEY"}
    assert config_names == expected, sorted(config_names ^ expected)
