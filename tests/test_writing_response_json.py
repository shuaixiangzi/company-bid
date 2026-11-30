import json

import pytest
from pydantic import ValidationError

from company_bid.writing_generation import validate_writing_candidate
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


@pytest.mark.parametrize("damaged_end", ['"}]}]', '"],"}]', '"}]'])
@pytest.mark.parametrize("next_member", [
    '"paragraphs":["正文"]',
    '"steps":["核查"]',
    '"coverage":[{"item_index":0,"paragraph_indices":[0]}]',
    '"proposed_tables":[{"title":"表","columns":["字段"],"rows":[["值"]]}]',
])
def test_step_boundary_recovery_is_independent_of_following_top_level_member(damaged_end, next_member):
    prefix = r'{"subsections":[{"heading":"标题","steps":["正文 \"}、\\'
    valid = prefix + '"]}],\n ' + next_member + "}"
    damaged = prefix + damaged_end + ',\n ' + next_member + "}"
    assert decode_writing_candidate(damaged) == json.loads(valid)


@pytest.mark.parametrize("tail", [
    "]} \n",
    ',\n {"paragraphs":["次节正文"],"heading":"次节"}]}',
    '],\n "proposed_tables":[]}',
])
@pytest.mark.parametrize("field", ["paragraphs", "steps"])
def test_missing_text_array_close_retains_complete_successor(tail, field):
    prefix = '{"subsections":[{"heading":"标题","' + field + '":["下一步"'
    assert decode_writing_candidate(prefix + "}" + tail) == json.loads(prefix + "]}" + tail)


def test_recovery_keeps_original_schema_validation():
    damaged = ('{"paragraphs":["正文"],"subsections":['
               '{"heading":"一","paragraphs":["一"],"steps":["步骤"],"}],'
               '"proposed_tables":"未知"}')
    repaired = decode_writing_candidate(damaged)
    assert repaired["proposed_tables"] == "未知"
    with pytest.raises(ValidationError) as error:
        validate_writing_candidate(repaired, None)
    assert error.value.errors()[0]["loc"] == ("proposed_tables",)


@pytest.mark.parametrize("damaged", [
    r'{"subsections":[{"heading":"一","steps":["a"}]}],"coverage":[',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二","steps":["b"]}],"coverage":[',
    r'{"other":[{"steps":["a"}]}],"coverage":[]}',
    r'{"subsections":[{"steps":["a"],"other":["p"],"}, {"heading":"二"}]}',
    r'{"subsections":[{"steps":[123],"}, {"heading":"二"}]}',
    r'{"subsections":[{"steps":["a"],"}],"proposed_tables" "未知"}',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二","heading":"三"}]}',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二"}], "extra":{ "x":1, "x":2 }}',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二"}], "coverage": NaN}',
    r'{"subsections":[{"steps":["a"],"}, {"heading":"二"}]}{"paragraphs":["续写"]}',
    r'{"steps":["a",],"coverage":[]}',
    r'[{"paragraphs":["正文"]}]',
    r'{"subsections":[{"other":["a"}],"steps":["b"]}',
    r'{"subsections":[{"steps":["a"}],"first":"b","first":"c"}',
    r'{"subsections":[{"steps":["a"}]',
    r'{"subsections":[{"steps":["a","b"}],"next":"unterminated',
    r'{"subsections":[{"steps":["a"}]],"coverage":[]}',
])
def test_ambiguous_unrelated_incomplete_and_nonobject_inputs_are_rejected(damaged):
    with pytest.raises(json.JSONDecodeError):
        decode_writing_candidate(damaged)
