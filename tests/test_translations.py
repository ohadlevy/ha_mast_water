"""Guard the config-flow text that Home Assistant renders with ICU MessageFormat.

The frontend formats translations/en.json with ICU MessageFormat, not Python
str.format: ``'{...}'`` is a quoted literal whose quotes get dropped, and
``{{}}`` is shown as is. Literal braces therefore break copy-paste snippets
(issue #33), so only simple ``{name}`` placeholders are allowed.
"""

import json
import re
from pathlib import Path

COMPONENT = Path(__file__).parent.parent / "custom_components" / "mast_water"
PLACEHOLDER = re.compile(r"\{[a-z_]+\}")


def _strings(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}.{key}" if path else key)
    elif isinstance(node, str):
        yield path, node


def test_en_matches_strings():
    strings = json.loads((COMPONENT / "strings.json").read_text())
    en = json.loads((COMPONENT / "translations" / "en.json").read_text())
    assert en == strings


def test_only_simple_placeholders():
    en = json.loads((COMPONENT / "translations" / "en.json").read_text())
    for path, text in _strings(en):
        stripped = PLACEHOLDER.sub("", text)
        assert "{" not in stripped and "}" not in stripped, path
        assert not re.search(r"'[{}]", text), path


def test_token_snippet_renders_as_valid_js():
    en = json.loads((COMPONENT / "translations" / "en.json").read_text())
    snippets = [t for _, t in _strings(en) if "localStorage" in t]
    assert snippets
    for text in snippets:
        assert "copy(JSON.parse(localStorage.getItem('user')).token)" in text
