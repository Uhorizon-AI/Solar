"""send_telegram.sh parse modes, with curl replaced by a stub that records its arguments."""
import os
import subprocess
from pathlib import Path

import pytest

SEND = Path(__file__).resolve().parents[3] / 'skills/solar-telegram/scripts/send_telegram.sh'


def run_send(tmp_path, parse_mode):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    curl = bin_dir / 'curl'
    curl.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$CURL_ARGS"\necho \'{"ok":true}\'\necho 200\n')
    curl.chmod(0o755)
    args_file = tmp_path / 'curl_args'
    env = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'CURL_ARGS': str(args_file),
           'TELEGRAM_BOT_TOKEN': 'fake', 'TELEGRAM_CHAT_ID': '456'}
    env.pop('TELEGRAM_PARSE_MODE', None)
    if parse_mode is not None:
        env['TELEGRAM_PARSE_MODE'] = parse_mode
    result = subprocess.run(['bash', str(SEND), 'Task completed: a_b'], cwd=tmp_path, env=env,
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    return args_file.read_text().splitlines()


@pytest.mark.parametrize('mode', ['none', 'NONE'])
def test_none_sends_plain_text(tmp_path, mode):
    args = run_send(tmp_path, mode)
    assert not any(a.startswith('parse_mode=') for a in args)
    assert 'text=Task completed: a_b' in args


@pytest.mark.parametrize('mode,expected', [(None, 'Markdown'), ('HTML', 'HTML')])
def test_other_modes_keep_parse_mode(tmp_path, mode, expected):
    args = run_send(tmp_path, mode)
    assert f'parse_mode={expected}' in args


@pytest.mark.parametrize('response,http,curl_status,linked,expected,ref', [
    ('{"ok": true, "result":{"message_id":77, "nested":{"message_id":88}}}', 200, 0, True, 0, '77'),
    ('{"ok":true,"result":{"message_id":false}}', 200, 0, True, 0, None),
    ('{"ok":true,"result":{"message_id":0}}', 200, 0, True, 0, None),
    ('{"ok":true,"result":{}}', 200, 0, True, 0, None),
    ('{"ok":false,"error_code":401}', 401, 0, True, 80, None),
    ('{"ok":false,"error_code":429}', 429, 0, True, 80, None),
    ('{"ok":false,"error_code":429}', 429, 0, False, 1, None),
    ('{"ok":false,"error_code":500}', 500, 0, True, 1, None),
    ('{"ok":false,"error_code":429}', 503, 0, True, 1, None),
    ('broken', 200, 0, True, 1, None),
    ('', 0, 28, True, 1, None),
    ('', 0, 80, True, 1, None),
])
def test_delivery_evidence(tmp_path, response, http, curl_status, linked, expected, ref):
    curl = tmp_path / 'curl'
    curl.write_text('#!/bin/bash\n[[ "$3" == --write-out ]] || exit 2\necho "$RESPONSE"\necho "$HTTP"\nexit "$CURL_STATUS"\n')
    curl.chmod(0o755)
    env = dict(PATH=f'{tmp_path}:{os.environ["PATH"]}', RESPONSE=response, HTTP=str(http),
               CURL_STATUS=str(curl_status), TELEGRAM_BOT_TOKEN='fake', TELEGRAM_CHAT_ID='456')
    if linked:
        env['SOLAR_TELEGRAM_PRINT_MESSAGE_ID'] = '1'
    result = subprocess.run(['bash', str(SEND), 'Question'], cwd=tmp_path, env=env,
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == expected
    assert ('OK: message sent' in result.stdout) == (expected == 0)
    ids = [line for line in result.stdout.splitlines() if line.startswith("MESSAGE_ID:")]
    assert ids == ([f"MESSAGE_ID: {ref}"] if ref else [])


def test_missing_python_never_starts_curl(tmp_path):
    curl = tmp_path / 'curl'
    curl.write_text('#!/bin/bash\n: > invoked\n')
    curl.chmod(0o755)
    env = dict(PATH=str(tmp_path), TELEGRAM_BOT_TOKEN='fake', TELEGRAM_CHAT_ID='456',
               SOLAR_TELEGRAM_PRINT_MESSAGE_ID='1')
    result = subprocess.run(['/bin/bash', str(SEND), 'Question'], cwd=tmp_path, env=env,
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 80 and 'Missing dependency: python3' in result.stdout
    assert not (tmp_path / 'invoked').exists()
