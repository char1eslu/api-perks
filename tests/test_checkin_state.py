from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import checkin
import utils.agentrouter as agentrouter
from utils.config import AccountConfig, AppConfig
from utils.manual_dispatch import latest_manual_run


@pytest.mark.asyncio
async def test_retries_only_pending_accounts_and_preserves_success_during_manual_test(tmp_path, monkeypatch):
	accounts = [AccountConfig(None, api_user='1'), AccountConfig(None, api_user='2')]
	monkeypatch.setattr(checkin, 'RUNTIME', tmp_path)
	monkeypatch.setattr(checkin, 'load_accounts_config', lambda: accounts)
	monkeypatch.setattr(checkin.notify, 'telegram_bot_token', None)
	worker = AsyncMock(side_effect=[(True, None, None), (False, None, None), (True, None, None)])
	monkeypatch.setattr(checkin, 'check_in_account', worker)
	for expected_code in [1, 0, 0]:
		with pytest.raises(SystemExit) as result:
			await checkin.main()
		assert result.value.code == expected_code
	assert [call.args[0].api_user for call in worker.await_args_list] == ['1', '2', '2']
	worker.side_effect = [(False, None, None), (True, None, None)]
	with pytest.raises(SystemExit) as result:
		await checkin.main(force=True)
	assert result.value.code == 1
	assert {row['status'] for row in checkin.read_state(tmp_path / 'daily.json')['accounts'].values()} == {'SUCCESS'}


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmed,balance_ok', [(False, False), (True, False), (True, True)])
async def test_agentrouter_requires_confirmation_and_keeps_it_if_balance_fails(monkeypatch, confirmed, balance_ok):
	account = AccountConfig(None, provider='agentrouter', email='example@example.test', password='fixture')
	provider = AppConfig.load_from_env().providers['agentrouter']
	calls = []

	def handle(request):
		calls.append(request.url.path)
		if request.url.path == '/api/status':
			return httpx.Response(200, json={'success': True, 'data': {'quota_per_unit': 2}})
		if request.url.path == '/api/user/login':
			return httpx.Response(200, json={'success': True, 'data': {'id': 8, 'checked_in': confirmed}})
		assert request.headers['New-API-User'] == '8'
		profile = {'id': 8, 'quota': 100, 'used_quota': 20}
		return httpx.Response(200 if balance_ok else 503, json={'success': True, 'data': profile})

	client = httpx.AsyncClient
	monkeypatch.setattr(
		agentrouter.httpx, 'AsyncClient', lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs)
	)
	success, _, after = await agentrouter.check_in_agentrouter(account, provider)
	assert success is confirmed
	assert calls.count('/api/user/login') == 1
	assert ('/api/user/self' in calls) is confirmed
	assert after['success'] is balance_ok
	if balance_ok:
		assert (after['quota'], after['used_quota']) == (50, 10)


def test_manual_dispatch_accepts_only_fresh_owner_runs_from_main(monkeypatch):
	repo = 'owner/api-perks'
	run = {
		'id': 101,
		'event': 'workflow_dispatch',
		'head_branch': 'main',
		'actor': {'login': 'Owner'},
		'triggering_actor': {'login': 'Owner'},
		'head_repository': {'full_name': repo},
		'conclusion': 'success',
		'created_at': '2026-12-01T12:00:00Z',
	}
	runs = [
		{**run, 'id': 102, 'actor': {'login': 'another-user'}},
		{**run, 'id': 103, 'head_repository': {'full_name': 'fork/api-perks'}},
		{**run, 'id': 104, 'head_branch': 'test'},
		{**run, 'id': 105, 'created_at': '2026-11-30T22:00:00Z'},
		{**run, 'id': 106, 'triggering_actor': {'login': 'another-user'}},
		run,
	]
	response = httpx.Response(200, json={'workflow_runs': runs}, request=httpx.Request('GET', 'https://api.github.com'))
	monkeypatch.setattr(httpx, 'get', Mock(return_value=response))
	now = datetime(2026, 12, 1, 12, 10, tzinfo=UTC)
	assert latest_manual_run(repo, 100, now) == 101
	assert latest_manual_run(repo, 101, now) == 101
