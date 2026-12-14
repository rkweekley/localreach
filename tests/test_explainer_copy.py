"""LR-24: explainer copy must not show raw merge tokens.

Tokens like ``{{ai_snippet}}`` are a reference list for template authors, not
prose. Operators reading the Voice tab or a draft explanation should be told
what the feature does in plain words, with placeholders confined to a clearly
marked code-styled variable list.
"""
from __future__ import annotations

import re
from pathlib import Path

INDEX = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"


def _html() -> str:
    return INDEX.read_text()


def test_voice_explainer_has_no_raw_merge_token():
    html = _html()
    # The Voice tab header is the single explainer paragraph for the AI profile.
    match = re.search(r"<h2>Voice</h2><p>(.*?)</p>", html, re.S)
    assert match, "Voice explainer paragraph not found"
    copy = match.group(1)
    assert "{{" not in copy and "}}" not in copy
    # It still explains what the profile does rather than deleting the copy.
    assert "AI profile" in copy
    assert "readiness" in copy.lower()


def test_sequence_variable_list_is_code_styled():
    html = _html()
    # The reference list stays available, but each token is wrapped in <code>.
    assert '<code>{{business_name}}</code>' in html
    assert '<code>{{ai_snippet}}</code>' in html
    # The old unstyled sentence with bare tokens is gone.
    assert "Variables: {{business_name}}" not in html


def test_no_raw_token_in_draft_prose():
    html = _html()
    assert "so {{business_name}} and {{city}} fill in at send time" not in html
    assert "so the business name and city fill in at send time" in html
