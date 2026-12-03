import json
from datetime import UTC, datetime
from unittest.mock import Mock

import httpx
import pytest

import checkin


@pytest.mark.asyncio
@pytest.mark.parametrize(
	'scenario,expected_status,expected_claims',
	[
		('available', 'SUCCESS', 1),
		('already_claimed', 'SUCCESS', 0),
		('concurrent_claim', 'SUCCESS', 1),
		('unconfirmed_claim', 'FAIL', 1),
		('stale_status', 'FAIL', 0),
		('date_changed', 'FAIL', 1),
		('paused', 'FAIL', 0),
		('balance_unavailable', 'SUCCESS', 1),
		('login_failed', 'FAIL', 0),
	],
)
async def test_omniai_only_records_a_confirmed_beijing_day(
	monkeypatch, tmp_path, capsys, scenario, expected_status, expected_claims
):
	credentials = {'email': 'omniai@example.test', 'password': 'fixture'}
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'provider': 'omniai', 'name': 'OmniAI', **credentials}]))
	monkeypatch.delenv('XINGCHI_ACCOUNTS', raising=False)
	monkeypatch.setattr(checkin, 'datetime', Mock(now=lambda tz: datetime(2026, 12, 2, 16, 8, tzinfo=UTC)))
	monkeypatch.setattr(checkin, 'RUNTIME', tmp_path)
	monkeypatch.setattr(checkin.notify, 'telegram_bot_token', None)
	claims = 0

	def api(data, status=200):
		return httpx.Response(status, json={'code': 0 if status == 200 else status, 'data': data})

	def handle(request):
		nonlocal claims
		assert request.url.host == 'sub.omniai.cc'
		path = request.url.path
		if path == '/api/v1/auth/login':
			assert request.method == 'POST'
			assert json.loads(request.content) == credentials
			return api({}, 401) if scenario == 'login_failed' else api({'access_token': 'fixture-bearer'})
		assert scenario != 'login_failed'
		assert request.headers['Authorization'] == 'Bearer fixture-bearer'
		if path == '/api/checkin/status':
			assert request.method == 'GET'
			period = '2026-12-03'
			if scenario == 'stale_status':
				period = '2026-12-02'
			elif scenario == 'date_changed' and claims:
				period = '2026-12-04'
			checked = scenario in ('already_claimed', 'stale_status') or (
				bool(claims) and scenario != 'unconfirmed_claim'
			)
			enabled = scenario != 'paused'
			return api(
				{
					'period_key': period,
					'checked_in': checked,
					'can_checkin': enabled and not checked,
					'enabled': enabled,
				}
			)
		if path == '/api/v1/auth/me':
			if scenario == 'balance_unavailable' and claims:
				return api({}, 503)
			return api({'balance': 100 if not claims else 109})
		assert path == '/api/checkin' and request.method == 'POST'
		claims += 1
		return api({}, 409) if scenario == 'concurrent_claim' else api({'amount': '10.00'})

	client = httpx.AsyncClient
	monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs))
	with pytest.raises(SystemExit) as result:
		await checkin.main()
	assert result.value.code == int(expected_status == 'FAIL')
	assert claims == expected_claims
	state = checkin.read_state(tmp_path / 'daily.json')
	assert state['date'] == '2026-12-03'
	row = next(iter(state['accounts'].values()))
	assert row['status'] == expected_status
	assert ('签到获得: +$10.00' in row['report']) == (scenario in ('available', 'balance_unavailable'))
	assert '累计消耗' not in row['report']
	output = capsys.readouterr().out
	assert credentials['password'] not in output and 'fixture-bearer' not in output
