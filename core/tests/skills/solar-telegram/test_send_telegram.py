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
    curl.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$CURL_ARGS"\necho \'{"ok":true}\'\n')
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


@pytest.mark.parametrize('response,curl_status,expected,ref', [
    ('{"ok": true, "result":{"message_id":77, "nested":{"message_id":88}}}', 0, 0, '77'),
    ('{"ok":true,"result":{"message_id":false}}', 0, 0, None),
    ('{"ok":true,"result":{"message_id":0}}', 0, 0, None),
    ('{"ok":false,"error_code":401}', 0, 80, None),
    ('{"ok":false,"error_code":500}', 0, 1, None),
    ('broken', 0, 1, None),
    ('', 28, 1, None),
    ('', 80, 1, None),
])
def test_delivery_evidence(tmp_path, response, curl_status, expected, ref):
    curl = tmp_path / 'curl'
    curl.write_text('#!/bin/bash\necho "$RESPONSE"\nexit "$CURL_STATUS"\n')
    curl.chmod(0o755)
    env = dict(PATH=f'{tmp_path}:{os.environ["PATH"]}', RESPONSE=response, CURL_STATUS=str(curl_status),
               TELEGRAM_BOT_TOKEN='fake', TELEGRAM_CHAT_ID='456', SOLAR_TELEGRAM_PRINT_MESSAGE_ID='1')
    result = subprocess.run(['bash', str(SEND), 'Question'], cwd=tmp_path, env=env,
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == expected
    ids = [line for line in result.stdout.splitlines() if line.startswith("MESSAGE_ID:")]
    assert ids == ([f"MESSAGE_ID: {ref}"] if ref else [])
