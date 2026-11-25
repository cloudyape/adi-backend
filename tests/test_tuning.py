"""The built-in settings must reproduce the extraction rules exactly as they were written before they became editable."""
import re

import pytest

from app import tuning

ORIGINAL = {
    'fee': ('\\b(doc(?:ument(?:ation)?)?\\.?\\s*fee|doc/setup|title\\s*(?:fee|tax)?|ucc\\b|cit\\b|processing\\s+fee|temp\\s+tag|filing\\s+fee|setup\\s+fee|delivery(?:\\s+charge)?|freight|registration|admin(?:istrative)?\\s+fee|credit\\s+card\\s+fee|[a-z]+\\s+fee)', 34),
    'trade_in': ('(?<!/)\\b(trade[\\s-]?in(?!\\s+totals?:\\s*\\$0)|trade\\s+(?:allowance|offer|value)|net\\s+trade|less\\s+lien)\\b|^\\s*used\\b', 34),
    'discount': ('\\b(total\\s*adjustments?|incentive|rebate|(?:[a-z]+\\s+)?discount\\b(?!\\s*(?:net|sub[\\s-]*total|price|total|pricing))|manufacturer\\s+credit|mfg\\s+credit)', 34),
    'customer_label': ("\\b(?:customer\\s*name|customer|sold\\s*to|bill(?:ed)?\\s*to|purchaser(?:'s)?\\s*name|purchaser|buyer)\\s*[:#]\\s*", 34),
    'customer_line': ('(customer|bill(?:ing)?\\s*(?:to|address)|sold\\s*to|ship(?:ping)?\\s*(?:to|address)|purchaser|buyer|name\\s*:)', 34),
    'options_heading': ('^\\W*(?:(?:optional|factory|selected|additional)\\s+)?(?:options?|equipment\\s+options|optional\\s+equipment|options?\\s*(?:&|and)\\s*attachments|attachments?\\s*(?:&|and)\\s*options?)\\W*$', 42),
    'totals_label': ('^(sales\\s+)?(price\\s+)?(sub\\s*-?\\s*total|total|grand\\s+total|sales\\s+(price\\s+)?total|sales\\s+tax|tax|balance(\\s+due)?|amount\\s+due|selling\\s+price\\s+net|trade\\s+(payoff|allowance))\\b.*$', 34),
}
PROMPT_SHA256 = '60fe4fac9b208a85b49d69e783d9276b2681495cadf96a6cffa27fef5e8839b0'
SERIES = {'SVL': 'S Series', 'SSV': 'S Series', 'KX': 'K Series', 'U': 'U Series', 'B': 'B Series', 'BX': 'BX Series', 'L': 'L Series', 'LX': 'LX Series', 'MX': 'MX Series'}
KTC_SERIES = {'SVL': 'S', 'SCL': 'SC', 'KX': 'K', 'K': 'K', 'U': 'K', 'R': 'R', 'SSV': 'SL'}


@pytest.mark.parametrize("key", sorted(ORIGINAL))
def test_default_patterns_are_the_original_regexes(key):
    pattern, flags = ORIGINAL[key]
    compiled = tuning.LivePattern(key).current()
    assert compiled.pattern == pattern
    assert compiled.flags == flags


def test_default_prompt_series_and_thresholds_unchanged():
    import hashlib

    from app.config import get_settings

    d = tuning.defaults()
    assert hashlib.sha256(d["texts"]["llm_prompt"].encode()).hexdigest() == PROMPT_SHA256
    assert d["mappings"]["series_by_prefix"] == SERIES
    assert d["mappings"]["ktc_series_by_prefix"] == KTC_SERIES
    assert d["thresholds"]["accept_confidence"] == get_settings().accept_confidence


def test_a_version_changes_what_the_pipeline_reads():
    from app.pipeline.engines.us_quote import FEE
    from app.pipeline.kubota import ktc_series

    data = tuning.defaults()
    data["patterns"]["fee"].append(r"hauling")
    data["mappings"]["ktc_series_by_prefix"]["SVL"] = "TL"
    data["thresholds"]["accept_confidence"] = 0.5
    assert not FEE.search("Hauling") and ktc_series("SVL75-3") == "S"
    with tuning.use(tuning.clean(data)):
        assert FEE.search("Hauling")
        assert ktc_series("SVL75-3") == "TL"
        assert tuning.number("accept_confidence") == 0.5
    assert not FEE.search("Hauling") and ktc_series("SVL75-3") == "S"


def test_clean_rejects_broken_patterns_and_empty_prompt():
    data = tuning.defaults()
    data["patterns"]["fee"] = ["doc fee", "(unclosed"]
    data["texts"]["llm_prompt"] = "  "
    with pytest.raises(ValueError) as exc:
        tuning.clean(data)
    assert "(unclosed" in str(exc.value) and "prompt" in str(exc.value).lower()
