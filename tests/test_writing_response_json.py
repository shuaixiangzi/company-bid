import json

import pytest

from company_bid.writing_response_json import decode_writing_candidate


def test_complete_json_is_decoded_as_before():
    wire = (
        r'{"steps": ["引号 \"}, {\"heading\" 位于正文"],'
        r'"coverage": null, "legacy_extra": 1, "legacy_extra": 2}'
    )
    assert decode_writing_candidate(wire) == json.loads(wire)


def test_single_extra_brace_at_last_subsection_steps_before_coverage():
    damaged = r'{"subsections":[{"heading":"标题","steps":["正文 \"}"}]}],"coverage":[{"item_index":0}]}'
    expected = {"subsections": [{"heading": "标题", "steps": ['正文 "}']}],
                "coverage": [{"item_index": 0}]}
    with pytest.raises(json.JSONDecodeError):
        json.loads(damaged)
    assert decode_writing_candidate(damaged) == expected


def test_repeated_stray_comma_quote_after_subsection_steps():
    damaged = (
        r'{"paragraphs":["留空待核"],"subsections":['
        r'{"heading":"一","steps":["a"],"}, {"heading":"二","steps":["b"],"},'
        r'{"heading":"三","steps":["c"],"}, {"heading":"四","steps":["d"],"}] ,'
        r'"proposed_tables":[{"headers":["H"],"rows":[["值"]]}],"coverage":[]}'
    )
    expected = {
        "paragraphs": ["留空待核"],
        "subsections": [{"heading": label, "steps": [step]} for label, step in zip("一二三四", "abcd")],
        "proposed_tables": [{"headers": ["H"], "rows": [["值"]]}],
        "coverage": [],
    }
    assert decode_writing_candidate(damaged) == expected


@pytest.mark.parametrize("damaged", [
    r'{"subsections":[{"heading":"一","steps":["a"}]}],"coverage":[',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二","steps":["b"]}],"coverage":[',
    r'{"other":[{"steps":["a"}]}],"coverage":[]}',
    r'{"subsections":[{"steps":["a"],"paragraphs":["p"],"}, {"heading":"二"}]}',
    r'{"subsections":[{"steps":[123],"}, {"heading":"二"}]}',
    r'{"subsections":[{"steps":["a"],"}],"proposed_tables":"未知"}',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二","heading":"三"}]}',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二"}], "extra":{ "x":1, "x":2 }}',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二"}], "coverage": NaN}',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二"}]}{"paragraphs":["续写"]}',
    r'{"steps":["a",],"coverage":[]}',
    r'[{"paragraphs":["正文"]}]',
])
def test_ambiguous_unrelated_incomplete_and_nonobject_inputs_are_rejected(damaged):
    with pytest.raises(json.JSONDecodeError):
        decode_writing_candidate(damaged)
