import json
from pathlib import Path

import httpx
import pytest

import checkin
import utils.xingchi as xingchi
from utils.config import AccountConfig, load_accounts_config


@pytest.fixture
def account():
	return AccountConfig(
		cookies=None, provider='xingchi', name='星驰测试', api_user='7', refresh_token='seed-for-tests'
	)


def api(data=None, *, status=200, **extra):
	return httpx.Response(status, json={'code': 0 if status == 200 else status, 'data': data, **extra})


def mock_api(monkeypatch, handler):
	client = httpx.AsyncClient
	monkeypatch.setattr(
		xingchi.httpx, 'AsyncClient', lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs)
	)


@pytest.mark.asyncio
@pytest.mark.parametrize('first_fails', [False, True])
async def test_rotated_session_survives_repeated_runs_and_later_request_failures(
	account, monkeypatch, tmp_path, capsys, first_fails
):
	refreshes = []
	claims = []

	def handler(request):
		path = request.url.path
		if path.endswith('/refresh'):
			refreshes.append(json.loads(request.content)['refresh_token'])
			return api(
				{
					'access_token': f'access-{len(refreshes)}',
					'refresh_token': f'rotated-{len(refreshes)}',
					'expires_in': 3600,
				}
			)
		assert request.headers['Authorization'] == f'Bearer access-{len(refreshes)}'
		if path.endswith('/me'):
			return api({'id': 7, 'balance': 123})
		if request.method == 'GET':
			if first_fails and len(refreshes) == 1:
				return api(status=503)
			return api({'enabled': True, 'claimed_today': True, 'today': '2026-12-02'})
		claims.append(request)
		raise AssertionError('Already signed accounts must not post check-in')

	mock_api(monkeypatch, handler)
	first, _, _ = await xingchi.check_in_xingchi(account, account.name, tmp_path)
	assert first is not first_fails
	second, before, after = await xingchi.check_in_xingchi(account, account.name, tmp_path)
	assert second is True
	assert refreshes == ['seed-for-tests', 'rotated-1']
	assert before['quota'] == after['quota'] == 123
	assert after['check_in_reward'] == 0
	assert claims == []
	files = list(tmp_path.glob('*.enc'))
	assert len(files) == 1
	assert files[0].stat().st_mode & 0o777 == 0o600
	assert b'rotated-2' not in files[0].read_bytes()
	assert not list(tmp_path.glob('*.tmp'))
	output = capsys.readouterr().out
	assert all(value not in output for value in ['seed-for-tests', 'rotated-1', 'access-1'])


@pytest.mark.asyncio
@pytest.mark.parametrize('concurrent', [False, True])
async def test_claim_uses_server_status_and_reward_instead_of_local_date_or_balance_difference(
	account, monkeypatch, tmp_path, concurrent
):
	profiles = 0
	statuses = 0
	claims = 0

	def handler(request):
		nonlocal profiles, statuses, claims
		if request.url.path.endswith('/refresh'):
			return api({'access_token': 'access', 'refresh_token': 'next'})
		if request.url.path.endswith('/me'):
			profiles += 1
			return api({'id': 7, 'balance': 100 if profiles == 1 else 390})
		if request.method == 'GET':
			statuses += 1
			return api(
				{
					'enabled': True,
					'claimed_today': statuses > 1,
					'today': '2026-12-02',
					'next_claim_at': '2026-12-03T00:00:00+08:00',
				}
			)
		claims += 1
		if concurrent:
			return api(status=409, reason='CHECKIN_ALREADY_CLAIMED')
		return api({'amount': 300, 'status': {'claimed_today': True}})

	mock_api(monkeypatch, handler)
	success, before, after = await xingchi.check_in_xingchi(account, account.name, tmp_path)
	assert success is True
	assert claims == 1
	assert after['check_in_reward'] == (0 if concurrent else 300)
	assert after['quota'] - before['quota'] == 290


@pytest.mark.asyncio
@pytest.mark.parametrize(
	'error', ['revoked', 'missing_token', 'wrong_user', 'write_failure', 'invalid_cache', 'timeout']
)
async def test_invalid_session_never_claims_or_retries_refresh(account, monkeypatch, tmp_path, capsys, error):
	requests = []

	def handler(request):
		requests.append(request)
		if error == 'timeout':
			raise httpx.ReadTimeout('seed-for-tests', request=request)
		if request.url.path.endswith('/refresh'):
			if error == 'revoked':
				return api(status=401, message='seed-for-tests')
			return api({'access_token': 'access', **({} if error == 'missing_token' else {'refresh_token': 'next'})})
		return api({'id': 8, 'balance': 100})

	if error == 'write_failure':

		def cannot_replace(self, target):
			raise PermissionError('seed-for-tests')

		monkeypatch.setattr(Path, 'replace', cannot_replace)
	if error == 'invalid_cache':
		import hashlib

		(tmp_path / f'xingchi-{hashlib.sha256(account.refresh_token.encode()).hexdigest()}.enc').write_bytes(b'invalid')
	mock_api(monkeypatch, handler)
	success, _, result = await xingchi.check_in_xingchi(account, account.name, tmp_path)
	assert success is False
	assert result['success'] is False
	assert sum(r.url.path.endswith('/refresh') for r in requests) <= 1
	assert not any(r.url.path.endswith('/checkin') for r in requests)
	assert 'seed-for-tests' not in capsys.readouterr().out
	assert not list(tmp_path.glob('*.tmp'))


def test_xingchi_secret_can_run_alone_or_alongside_existing_accounts(monkeypatch):
	monkeypatch.setenv('XINGCHI_ACCOUNTS', json.dumps([{'api_user': '7', 'refresh_token': 'seed-for-tests'}]))
	monkeypatch.delenv('ANYROUTER_ACCOUNTS', raising=False)
	accounts = load_accounts_config()
	assert accounts is not None
	assert [a.provider for a in accounts] == ['xingchi']
	assert 'seed-for-tests' not in repr(accounts)
	monkeypatch.setenv(
		'ANYROUTER_ACCOUNTS', json.dumps([{'api_user': '123', 'cookies': {'new_api_refresh': 'anyrouter-seed'}}])
	)
	accounts = load_accounts_config()
	assert accounts is not None
	assert [a.provider for a in accounts] == ['anyrouter', 'xingchi']


@pytest.mark.parametrize(
	'value',
	['{}', '[null]', '[{}]', '[{"api_user":"7","refresh_token":null}]', '[{"api_user":"7","refresh_token":123}]'],
)
def test_invalid_xingchi_configuration_is_rejected(monkeypatch, value):
	monkeypatch.delenv('ANYROUTER_ACCOUNTS', raising=False)
	monkeypatch.setenv('XINGCHI_ACCOUNTS', value)
	assert load_accounts_config() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('reward', [0, 300])
async def test_main_reports_real_reward_without_fabricated_usage(account, monkeypatch, capsys, tmp_path, reward):
	monkeypatch.setattr(checkin, 'load_accounts_config', lambda: [account])
	monkeypatch.setattr(checkin, 'RUNTIME', tmp_path)
	monkeypatch.setattr(checkin.notify, 'send_telegram', lambda *args, **kwargs: None)

	async def result(*args):
		return (
			True,
			{'success': True, 'quota': 100, 'used_quota': 0},
			{'success': True, 'quota': 390, 'used_quota': 0, 'check_in_reward': reward},
		)

	monkeypatch.setattr(checkin, 'check_in_xingchi', result)
	with pytest.raises(SystemExit) as exc:
		await checkin.main()
	assert exc.value.code == 0
	output = capsys.readouterr().out
	assert ('签到获得: +$300.00' in output) is bool(reward)
	assert '余额变化: +$290.00' in output
	assert '累计消耗' not in output
	assert '无变化' not in output


@pytest.mark.asyncio
async def test_disabled_checkin_is_skipped(account, monkeypatch, tmp_path):
	def handler(request):
		if request.url.path.endswith('/refresh'):
			return api({'access_token': 'access', 'refresh_token': 'next'})
		if request.url.path.endswith('/me'):
			return api({'id': 7, 'balance': 100})
		return api({'enabled': False})

	mock_api(monkeypatch, handler)
	assert await xingchi.check_in_xingchi(account, account.name, tmp_path) == (None, None, None)
