"""Exercise assistant transport boundaries without reaching an external service."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, closing
from decimal import Decimal
from hashlib import sha256
import json
import sqlite3
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

from PIL import Image
from pydantic import BaseModel, ConfigDict
import pytest

from company_bid import material_deepseek_ocr as official, provider as chat
from company_bid.platform import archive_assistant_ocr as ocr, archive_assistant_provider as provider
from company_bid.platform import tender_ocr
from company_bid.storage import LocalStore, atomic_json, digest, json_bytes


_FAKE_KEY = 'sk-wave-g-synthetic-test-token'
_PRICE_KEYS = {'prompt_tokens': 100, 'prompt_cache_hit_tokens': 40,
               'prompt_cache_miss_tokens': 60, 'completion_tokens': 30}


class Plan(BaseModel):
    model_config = ConfigDict(extra='forbid')
    count: int


def _no_transport(*args, **kwargs):
    pytest.fail('The test reached a transport without a controlled response.')


@pytest.fixture
def library(tmp_path, monkeypatch):
    for key in ('COMPANY_BID_PLATFORM_BACKEND', 'COMPANY_BID_DEEPSEEK_API_KEY',
                'COMPANY_BID_SEMI_FINISHED_KEY_FILE', 'COMPANY_BID_ASSISTANT_MAX_USD',
                'COMPANY_BID_API_KEY', 'DEEPSEEK_API_KEY'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(chat, 'http_request', _no_transport)
    monkeypatch.setattr(official, '_transport', _no_transport)
    monkeypatch.setattr(official, '_request_once', _no_transport)
    monkeypatch.setenv('COMPANY_BID_PLATFORM_BACKEND', 'deepseek')
    monkeypatch.setenv('COMPANY_BID_DEEPSEEK_API_KEY', _FAKE_KEY)
    db = object()

    @contextmanager
    def slot(actual_db, kind):
        assert actual_db is db and kind in {'ocr', 'model'}
        yield

    monkeypatch.setattr(provider, 'standalone_slot', slot)
    monkeypatch.setattr(ocr, 'standalone_slot', slot)
    return SimpleNamespace(store=LocalStore(tmp_path / 'controlled-store'), db=db)


def _ledger(library):
    path = library.store.resolve('assistant-calls/ledger.sqlite3')
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return [{**row, 'evidence': json.loads(row['evidence'])}
                for row in db.execute('SELECT * FROM calls ORDER BY rowid')]


def _scan(tmp_path, name='scan.png', color='brown'):
    path = tmp_path / name
    Image.new('RGB', (120, 180), color=color).save(path, format='PNG')
    return path, sha256(path.read_bytes()).hexdigest()


def _ocr_reply(text='官网识别合成证明', *, finish='stop'):
    return 200, {}, json_bytes({
        'id': 'ocr-wave-g-test', 'object': 'ocr.result', 'created': 0,
        'purpose': 'rich_layout_recognition', 'page_count': 1,
        'pages': [{'index': 0, 'text': text, 'finish_reason': finish}],
        'usage': {'input_tokens': 2, 'output_tokens': 3, 'total_tokens': 5},
    })


def _chat_reply(content='{"count": 2}', *, usage=_PRICE_KEYS, finish='stop'):
    return json_bytes({'usage': usage, 'choices': [{'finish_reason': finish, 'message': {'content': content}}]})


def _plan(library, payload=None):
    return provider.json_call(library, 'archive_test_search', {'query': '巡检业绩'} if payload is None else payload,
                              '提取数量', Plan, max_tokens=64)


def _assert_absent_from_store(library, secret):
    needle = secret.encode('utf-8')
    for path in library.store.root.rglob('*'):
        if path.is_file():
            assert needle not in path.read_bytes(), path.relative_to(library.store.root)


def test_credential_sources_are_explicit_and_offline_needs_no_token(library, monkeypatch, tmp_path, capsys):
    key_file = tmp_path / 'credential.local'
    key_file.write_text('sk-from-controlled-fixture-file\n', encoding='utf-8-sig')
    monkeypatch.setenv('COMPANY_BID_SEMI_FINISHED_KEY_FILE', str(key_file))
    assert provider.credential() == _FAKE_KEY
    monkeypatch.delenv('COMPANY_BID_DEEPSEEK_API_KEY')
    assert provider.credential() == 'sk-from-controlled-fixture-file'
    monkeypatch.delenv('COMPANY_BID_SEMI_FINISHED_KEY_FILE')
    monkeypatch.setenv('COMPANY_BID_API_KEY', 'sk-unrelated-application-token')
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'sk-unapproved-environment-token')
    with pytest.raises(provider.ArchiveAssistantError, match='^assistant_credential_missing$') as exc:
        _plan(library)
    assert exc.value.status == 503
    assert 'token' not in exc.value.message
    assert _ledger(library) == []

    monkeypatch.setenv('COMPANY_BID_PLATFORM_BACKEND', 'offline')
    with pytest.raises(provider.ArchiveAssistantError, match='^assistant_offline$'):
        _plan(library)
    path, image_sha = _scan(tmp_path)
    assert ocr.read_page(library, path, image_sha, 'offline')['ocr_status'] == 'simulated'
    assert _ledger(library) == []
    captured = capsys.readouterr()
    assert captured.out == captured.err == ''


def test_model_credential_is_transport_only_and_returned_usage_settles(library, monkeypatch):
    calls = []

    def transport(endpoint, request, credential, timeout):
        assert (endpoint, credential) == (chat.DEEPSEEK_DIRECT_ENDPOINT, _FAKE_KEY)
        assert request['model'] == chat.DEEPSEEK_DIRECT_MODEL
        assert request['thinking'] == {'type': 'enabled'} and request['reasoning_effort'] == 'low'
        assert request['response_format'] == {'type': 'json_object'} and request['max_tokens'] == 64
        assert _FAKE_KEY not in json.dumps(request)
        assert timeout > 0
        calls.append(request)
        return _chat_reply()

    monkeypatch.setattr(chat, 'http_request', transport)
    assert _plan(library).count == 2
    first, = _ledger(library)
    assert first['state'] == 'completed'
    assert first['operation'] == 'archive_test_search'
    cost = Decimal('0.00005424')
    assert Decimal(first['charged_upper']) == cost
    assert Decimal(first['reserved']) > cost
    evidence = first['evidence']
    assert evidence['automatic_retries'] == 0
    assert evidence['usage'] == _PRICE_KEYS
    assert library.store.read_json(evidence['request']) == calls[0]
    assert library.store.read_json(evidence['response']) == json.loads(_chat_reply())
    _assert_absent_from_store(library, _FAKE_KEY)

    monkeypatch.setenv('COMPANY_BID_ASSISTANT_MAX_USD', str(Decimal(first['reserved']) + cost))
    assert _plan(library).count == 2
    assert len(calls) == len(_ledger(library)) == 2


@pytest.mark.parametrize('secret', [_FAKE_KEY, 'fixture-token-with-"-and-\\'])
def test_credential_cannot_be_sent_as_user_data(library, monkeypatch, secret):
    monkeypatch.setenv('COMPANY_BID_DEEPSEEK_API_KEY', secret)
    with pytest.raises(provider.ArchiveAssistantError) as exc:
        _plan(library, {'nested': [{'source': secret}]})
    assert exc.value.code in {'assistant_private_input', 'assistant_credential_missing'}
    assert _ledger(library) == []
    _assert_absent_from_store(library, secret)


def test_model_credential_echo_is_rejected_and_capture_is_redacted(library, monkeypatch):
    monkeypatch.setattr(chat, 'http_request', lambda *_: _chat_reply().replace(b'"usage":',
                        b'"echo":"' + _FAKE_KEY.encode() + b'","usage":', 1))
    with pytest.raises(provider.ArchiveAssistantError, match='^assistant_response_invalid$') as exc:
        _plan(library)
    assert _FAKE_KEY not in exc.value.message
    row, = _ledger(library)
    assert row['state'] == 'response_invalid'
    assert row['charged_upper'] is None
    evidence = row['evidence']
    assert len(evidence['response_sha256']) == 64
    assert library.store.read_json(evidence['response'])['echo'] == '[REDACTED]'
    _assert_absent_from_store(library, _FAKE_KEY)


@pytest.mark.parametrize('wire', [
    _chat_reply('{"count":"2"}'),
    _chat_reply('{"count":2,"unknown":true}'),
    _chat_reply(finish='length'),
    json_bytes({'usage': _PRICE_KEYS, 'choices': [None]}),
    json_bytes({'usage': _PRICE_KEYS, 'choices': [{'message': {'content': '{"count":2}'}}] * 2}),
    b'{not valid JSON',
])
def test_model_schema_or_wire_failure_has_one_attempt(library, monkeypatch, wire):
    calls = []

    def transport(*_):
        calls.append('model')
        return wire

    monkeypatch.setattr(chat, 'http_request', transport)
    with pytest.raises(provider.ArchiveAssistantError, match='^assistant_response_invalid$') as exc:
        _plan(library)
    assert exc.value.status == 502
    assert calls == ['model']
    row, = _ledger(library)
    assert row['state'] == 'response_invalid'
    assert row['evidence']['automatic_retries'] == 0


@pytest.mark.parametrize('unknown', ['transport', 'missing_usage', 'contradictory_usage'])
def test_unreconciled_model_call_keeps_full_reservation(library, monkeypatch, unknown):
    calls = []

    def transport(*_):
        calls.append('model')
        if unknown == 'transport':
            raise OSError(f'Simulated interruption with {_FAKE_KEY}')
        return _chat_reply(usage=None if unknown == 'missing_usage' else {**_PRICE_KEYS, 'prompt_tokens': 110})

    monkeypatch.setattr(chat, 'http_request', transport)
    expected = 'assistant_transport_failed' if unknown == 'transport' else 'assistant_usage_unreconciled'
    with pytest.raises(provider.ArchiveAssistantError, match=f'^{expected}$') as exc:
        _plan(library)
    assert exc.value.status == 502 and _FAKE_KEY not in exc.value.message
    row, = _ledger(library)
    assert row['state'] == ('transport_unknown' if unknown == 'transport' else 'response_invalid')
    assert row['charged_upper'] is None
    monkeypatch.setenv('COMPANY_BID_ASSISTANT_MAX_USD', row['reserved'])
    with pytest.raises(provider.ArchiveAssistantError, match='^assistant_budget_exceeded$'):
        _plan(library)
    assert calls == ['model']
    assert _ledger(library) == [row]
    _assert_absent_from_store(library, _FAKE_KEY)


@pytest.mark.parametrize('cap', ['0', '-1', 'NaN', 'not-a-decimal'])
def test_cap_refuses_before_either_transport(library, tmp_path, monkeypatch, cap):
    monkeypatch.setenv('COMPANY_BID_ASSISTANT_MAX_USD', cap)
    path, image_sha = _scan(tmp_path)
    for execute in (lambda: _plan(library), lambda: ocr.read_page(library, path, image_sha, 'deepseek')):
        with pytest.raises(provider.ArchiveAssistantError) as exc:
            execute()
        assert exc.value.code in {'assistant_budget_exceeded', 'assistant_budget_invalid'}
    assert _ledger(library) == []
    assert list(library.store.root.rglob('intent.json')) == []


def test_parallel_spend_admission_is_atomic(library, monkeypatch):
    gate = Barrier(2, timeout=10)
    monkeypatch.setenv('COMPANY_BID_ASSISTANT_MAX_USD', '0.010')

    def reserve(number):
        gate.wait()
        try:
            provider.admit(library, f'fixture-{number}', 'archive_test', Decimal('0.007'), {})
        except provider.ArchiveAssistantError as exc:
            assert exc.code == 'assistant_budget_exceeded'
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(reserve, [1, 2]))
    assert sorted(outcomes) == [False, True]
    row, = _ledger(library)
    assert row['state'] == 'reserved' and row['charged_upper'] is None


def test_ocr_live_never_accepts_simulated_cache_and_live_hit_is_replayed(library, monkeypatch, tmp_path):
    path, image_sha = _scan(tmp_path)
    monkeypatch.setenv('COMPANY_BID_PLATFORM_BACKEND', 'offline')
    simulated = ocr.read_page(library, path, image_sha, 'offline')
    assert simulated['ocr_status'] == 'simulated' and simulated['called'] == 1
    assert ocr.lookup(library, path, image_sha, 'offline') == simulated['text']
    assert ocr.lookup(library, path, image_sha, 'deepseek') is None
    assert _ledger(library) == []

    calls = []
    expected_body, expected_type = official.multipart(path.read_bytes(), image_sha)

    def transport(body, media, credential, timeout):
        assert (body, media, credential) == (expected_body, expected_type, _FAKE_KEY)
        assert timeout > 0
        calls.append('ocr')
        return _ocr_reply()

    monkeypatch.setenv('COMPANY_BID_PLATFORM_BACKEND', 'deepseek')
    monkeypatch.setattr(official, '_transport', transport)
    result = ocr.read_page(library, path, image_sha, 'deepseek')
    assert result == {'text': '官网识别合成证明', 'ocr_status': 'recognized', 'ocr_error_code': None, 'called': 1}
    assert ocr.lookup(library, path, image_sha, 'offline') == result['text']
    first, = _ledger(library)
    assert first['state'] == 'completed'
    assert Decimal(first['charged_upper']) == Decimal('0.000225')
    assert first['evidence']['returned_pages'] == 1
    assert Decimal(first['evidence']['page_fee_cny']) == Decimal('0.0015')
    assert library.store.read_bytes(first['evidence']['request']) == expected_body
    assert library.store.read_bytes(first['evidence']['raw_response']) == _ocr_reply()[2]
    _assert_absent_from_store(library, _FAKE_KEY)

    monkeypatch.delenv('COMPANY_BID_DEEPSEEK_API_KEY')
    assert ocr.read_page(library, path, image_sha, 'deepseek') == {
        **result, 'ocr_status': 'cached', 'called': 0,
    }
    assert calls == ['ocr']
    assert _ledger(library) == [first]


@pytest.mark.parametrize('what', ['image', 'raw_response', 'intent'])
def test_ocr_cache_damage_fails_closed_without_new_dispatch(library, monkeypatch, tmp_path, what):
    path, image_sha = _scan(tmp_path)
    monkeypatch.setattr(official, '_transport', lambda *_: _ocr_reply())
    assert ocr.read_page(library, path, image_sha, 'deepseek')['ocr_status'] == 'recognized'
    folder = library.store.resolve(f'assistant-ocr/deepseek/{image_sha[:2]}/{image_sha}')
    receipt = json.loads((folder / 'success.json').read_bytes())
    if what == 'image':
        Image.new('RGB', (120, 180), color='orange').save(path, format='PNG')
    elif what == 'raw_response':
        library.store.resolve(receipt['raw_response']['path']).write_bytes(b'altered capture')
    else:
        intent = json.loads((folder / 'intent.json').read_bytes())
        atomic_json(folder / 'intent.json', {**intent, 'request_sha256': '0' * 64})
    monkeypatch.setattr(official, '_transport', _no_transport)
    with pytest.raises(provider.ArchiveAssistantError, match='^assistant_ocr_cache_integrity$'):
        ocr.read_page(library, path, image_sha, 'deepseek')
    assert len(_ledger(library)) == 1


def _official_tender_receipt(library, path, image_sha):
    image = path.read_bytes()
    config = tender_ocr.ocr_configuration()
    key = {'source_sha256': 'a' * 64, 'page': 1, 'rendered_png_sha256': image_sha,
           'engine_fingerprint_sha256': config['engine_fingerprint_sha256']}
    run_id, call_id = uuid4().hex, uuid4().hex
    text = '历史官网原件转录'
    raw = _ocr_reply(text)[2]
    raw_ref = library.store.put_bytes(run_id, f'ocr-response-raw-{call_id}.bin', raw)
    body, _ = official.multipart(image, image_sha, config['adapter']['purpose'])
    request = {'call_id': call_id, 'operation': 'semi_finished_tender_ocr', 'purchase_key': digest(key),
               'identity': tender_ocr._identity(key), 'body_sha256': sha256(body).hexdigest(),
               'engine_fingerprint': config['adapter']['expected_engine_fingerprint']}
    result = {'call_id': call_id, 'actual_external_call': True, 'response_raw_ref': raw_ref,
              'response_raw_sha256': sha256(raw).hexdigest(), 'text': text}
    validation = {'call_id': call_id, 'validation_status': 'passed', 'validated_output': result,
                  'validated_output_hash': digest(result)}
    receipt = tender_ocr._call_receipt(run_id, key, result, False, library.store.put_json(run_id, 'capture', request),
                                       library.store.put_json(run_id, 'capture', validation))
    return text, receipt


def test_existing_official_tender_ocr_receipt_is_authenticated_and_reused(library, tmp_path):
    path, image_sha = _scan(tmp_path)
    text, receipt = _official_tender_receipt(library, path, image_sha)
    receipt_path, _, _ = tender_ocr._paths(library.store, receipt['key'], False)
    atomic_json(receipt_path, receipt)
    assert ocr.read_page(library, path, image_sha, 'deepseek') == {
        'text': text, 'ocr_status': 'cached', 'ocr_error_code': None, 'called': 0,
    }
    library._checked_path = lambda _: path
    material = {'sha256': image_sha, 'source_metadata': {'basis': 'archive_assistant_intake', 'ocr_status': 'cached'}}
    assert ocr.certified_archive_excerpt(library, material) == text
    assert _ledger(library) == []

    atomic_json(receipt_path, {**receipt, 'text_sha256': '0' * 64})
    with pytest.raises(provider.ArchiveAssistantError, match='^assistant_ocr_cache_integrity$'):
        ocr.read_page(library, path, image_sha, 'deepseek')
    assert ocr.certified_archive_excerpt(library, material) is None
    assert _ledger(library) == []


@pytest.mark.parametrize('completed', [False, True], ids=['pending-intent', 'successful-receipt'])
def test_tender_purchase_visible_when_shared_ocr_slot_opens_is_not_rebought(library, monkeypatch, tmp_path, completed):
    path, image_sha = _scan(tmp_path)
    text, receipt = _official_tender_receipt(library, path, image_sha)
    receipt_path, intent_path, _ = tender_ocr._paths(library.store, receipt['key'], False)

    @contextmanager
    def slot(db, kind):
        assert (db, kind) == (library.db, 'ocr')
        assert ocr.lookup(library, path, image_sha, 'deepseek') is None
        if completed:
            atomic_json(receipt_path, receipt)
        else:
            request = library.store.read_json(receipt['request_ref'])
            atomic_json(intent_path, {'schema_version': 'bid.tender-ocr-intent.v1', 'key': receipt['key'],
                                      'run_id': receipt['run_id'], 'call_id': receipt['call_id'],
                                      'simulated': False, 'input_hash': request['body_sha256']})
        yield

    monkeypatch.setattr(ocr, 'standalone_slot', slot)
    if completed:
        assert ocr.read_page(library, path, image_sha, 'deepseek') == {
            'text': text, 'ocr_status': 'cached', 'ocr_error_code': None, 'called': 0,
        }
    else:
        with pytest.raises(provider.ArchiveAssistantError, match='^assistant_ocr_prior_intent$'):
            ocr.read_page(library, path, image_sha, 'deepseek')
    assert _ledger(library) == []
    assert not list(library.store.root.glob('assistant-ocr/**/intent.json'))


def test_another_images_valid_response_cannot_be_rebound_to_ocr_receipt(library, monkeypatch, tmp_path):
    first = _scan(tmp_path, 'first.png', 'red')
    second = _scan(tmp_path, 'second.png', 'green')
    texts = iter(['原件甲正确转录', '原件乙独立转录'])
    monkeypatch.setattr(official, '_transport', lambda *_: _ocr_reply(next(texts)))
    receipts = []
    for image in (first, second):
        assert ocr.read_page(library, *image, 'deepseek')['ocr_status'] == 'recognized'
        image_sha = image[1]
        receipt_path = library.store.resolve(f'assistant-ocr/deepseek/{image_sha[:2]}/{image_sha}/success.json')
        receipts.append((receipt_path, json.loads(receipt_path.read_bytes())))
    location, initial = receipts[0]
    _, replacement = receipts[1]
    atomic_json(location, {**initial, 'raw_response': replacement['raw_response'], 'text_sha256': replacement['text_sha256']})
    monkeypatch.setattr(official, '_transport', _no_transport)
    with pytest.raises(provider.ArchiveAssistantError, match='^assistant_ocr_cache_integrity$'):
        ocr.read_page(library, *first, 'deepseek')
    assert ocr.lookup(library, *second, 'deepseek') == '原件乙独立转录'
    assert len(_ledger(library)) == 2


@pytest.mark.parametrize(('failure', 'error_code'), [
    (None, None),
    ('timeout', 'MATERIAL_OCR_TIMEOUT_OUTCOME_UNKNOWN'),
    ('operating_system', 'MATERIAL_OCR_TRANSPORT_OUTCOME_UNKNOWN'),
], ids=['success', 'timeout', 'transport-start'])
def test_same_image_concurrent_ocr_and_later_request_dispatch_only_once(library, monkeypatch, tmp_path, failure, error_code):
    path, image_sha = _scan(tmp_path)
    entered = Event()
    release = Event()
    second_started = Event()
    calls = []

    def transport(*_):
        calls.append('ocr')
        entered.set()
        assert release.wait(10)
        if failure == 'timeout':
            raise official.MaterialDeepSeekOCRFailure(error_code)
        if failure == 'operating_system':
            raise OSError(f'Simulated transport startup failure with {_FAKE_KEY}')
        return _ocr_reply()

    def second_read():
        second_started.set()
        return ocr.read_page(library, path, image_sha, 'deepseek')

    monkeypatch.setattr(official, '_transport', transport)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ocr.read_page, library, path, image_sha, 'deepseek')
        assert entered.wait(10)
        second = pool.submit(second_read)
        assert second_started.wait(10)
        release.set()
        results = [first.result(timeout=10), second.result(timeout=10)]
    results.append(ocr.read_page(library, path, image_sha, 'deepseek'))
    assert calls == ['ocr']
    assert [result['called'] for result in results] == [1, 0, 0]
    row, = _ledger(library)
    if failure:
        assert [result['ocr_status'] for result in results] == ['failed'] * 3
        assert all(result['ocr_error_code'] == error_code and result['text'] == '' for result in results)
        assert row['state'] == 'transport_unknown' and row['charged_upper'] is None
        assert Decimal(row['reserved']) > 0
        monkeypatch.setenv('COMPANY_BID_ASSISTANT_MAX_USD', row['reserved'])
        with pytest.raises(provider.ArchiveAssistantError, match='^assistant_budget_exceeded$'):
            _plan(library)
        assert _ledger(library) == [row]
        _assert_absent_from_store(library, _FAKE_KEY)
    else:
        assert [result['ocr_status'] for result in results] == ['recognized', 'cached', 'cached']
        assert row['state'] == 'completed'


def test_billable_truncated_ocr_is_recorded_but_never_reused_as_text(library, monkeypatch, tmp_path):
    path, image_sha = _scan(tmp_path)
    monkeypatch.setattr(official, '_transport', lambda *_: _ocr_reply('原件片段', finish='length'))
    failed = ocr.read_page(library, path, image_sha, 'deepseek')
    assert failed == {'text': '', 'ocr_status': 'failed', 'called': 1,
                      'ocr_error_code': 'MATERIAL_OCR_OUTPUT_INCOMPLETE'}
    row, = _ledger(library)
    assert row['state'] == 'response_invalid'
    assert Decimal(row['charged_upper']) == Decimal('0.000225')
    assert ocr.lookup(library, path, image_sha, 'deepseek') is None
    monkeypatch.setattr(official, '_transport', _no_transport)
    assert ocr.read_page(library, path, image_sha, 'deepseek') == {**failed, 'called': 0}
    assert _ledger(library) == [row]


def test_ocr_echo_cannot_leave_capture_or_become_a_cache_hit(library, monkeypatch, tmp_path):
    path, image_sha = _scan(tmp_path)
    monkeypatch.setattr(official, '_transport', lambda *_: _ocr_reply('返回合成凭据 ' + _FAKE_KEY))
    result = ocr.read_page(library, path, image_sha, 'deepseek')
    assert result['text'] == '' and result['ocr_status'] == 'failed' and result['called'] == 1
    row, = _ledger(library)
    assert row['state'] == 'response_invalid'
    assert b'[REDACTED]' in library.store.read_bytes(row['evidence']['raw_response'])
    assert ocr.lookup(library, path, image_sha, 'deepseek') is None
    _assert_absent_from_store(library, _FAKE_KEY)
