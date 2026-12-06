import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import ANY, AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

import checkin
from utils.config import AccountConfig, AppConfig, load_accounts_config

DUMMY_ACCESS_TOKEN = 'test-only'
TODAY = '2026-12-02'


@pytest.fixture
def browser(monkeypatch, tmp_path):
	monkeypatch.delenv('PROVIDERS', raising=False)
	page = MagicMock(goto=AsyncMock(), evaluate=AsyncMock())
	context = MagicMock(
		new_page=AsyncMock(return_value=page),
		add_cookies=AsyncMock(),
		cookies=AsyncMock(return_value=[]),
		close=AsyncMock(),
	)
	monkeypatch.setattr(checkin, 'ANYROUTER_SESSION_DIR', tmp_path / 'sessions')
	monkeypatch.setattr(checkin, 'launch_login_context', AsyncMock(return_value=context))
	monkeypatch.setattr(checkin, 'prepare_browser_page', AsyncMock())
	monkeypatch.setattr(checkin, 'wait_for_waf_ready', AsyncMock())
	return page, context


def api_response(data=None, *, status=200, success=True):
	return {'status': status, 'payload': {'success': success, 'data': data}}


@pytest.mark.asyncio
async def test_disabled_anyrouter_skips_without_using_personal_token_or_notifying(
	browser, monkeypatch, capsys, tmp_path
):
	page, context = browser
	page.evaluate.return_value = api_response({'checkin_enabled': False})
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'access_token': DUMMY_ACCESS_TOKEN}]))
	monkeypatch.setattr(checkin, 'RUNTIME', tmp_path)
	notify = MagicMock()
	monkeypatch.setattr(checkin.notify, 'send_telegram', notify)

	with pytest.raises(SystemExit) as exc:
		await checkin.main()

	assert exc.value.code == 0
	output = capsys.readouterr().out
	assert 'Success: 0/1' in output
	assert 'Skipped: 1/1' in output
	assert 'Failed: 0/1' in output
	notify.assert_not_called()
	page.evaluate.assert_awaited_once()
	assert page.evaluate.await_args.args[1]['path'] == '/api/status'
	assert page.evaluate.await_args.args[1]['token'] is None
	context.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('first_checkin_succeeds', [True, False])
@pytest.mark.parametrize('provider_name', ['anyrouter', 'lumina'])
async def test_renewal_reuses_encrypted_rotated_cookie_even_after_checkin_failure(
	browser, capsys, first_checkin_succeeds, provider_name
):
	page, context = browser
	seed = 'test-only-refresh-seed'
	account = AccountConfig(
		provider=provider_name,
		cookies={'new_api_refresh': seed, 'new_api_has_session': '1'},
		api_user='123',
		access_token='expired-short-token',
	)
	responses = [
		api_response({'checkin_enabled': True}),
		api_response({'access_token': 'renewed-token-one', 'user': {'id': 123}}),
		api_response({'id': 123, 'quota': 500000}),
		api_response({'checkin_date': TODAY, 'quota_awarded': 500000}, status=200 if first_checkin_succeeds else 500),
	]
	if first_checkin_succeeds:
		responses.append(api_response({'id': 123, 'quota': 1000000}))
	responses.extend(
		[
			api_response({'checkin_enabled': True}),
			api_response({'access_token': 'renewed-token-two', 'user': {'id': 123}}),
			api_response({'id': 123, 'quota': 1000000}),
			api_response({'checkin_date': TODAY, 'quota_awarded': 500000}),
			api_response({'id': 123, 'quota': 1500000}),
		]
	)
	page.evaluate.side_effect = responses
	context.cookies.side_effect = [
		[{'name': 'new_api_refresh', 'value': 'rotated-refresh-one'}],
		[{'name': 'new_api_refresh', 'value': 'rotated-refresh-two'}],
	]

	first, _, _ = await checkin.check_in_account(account, 0, AppConfig.load_from_env(), TODAY)
	assert first is first_checkin_succeeds
	files = list(checkin.ANYROUTER_SESSION_DIR.glob('*.enc'))
	assert len(files) == 1
	assert b'rotated-refresh-one' not in files[0].read_bytes()
	assert files[0].stat().st_mode & 0o777 == 0o600

	second, _, _ = await checkin.check_in_account(account, 0, AppConfig.load_from_env(), TODAY)
	assert second is True
	assert [call.args[0][0]['value'] for call in context.add_cookies.await_args_list] == [
		seed,
		'rotated-refresh-one',
	]
	assert all(call.args[0][0]['path'] == '/api/user/auth' for call in context.add_cookies.await_args_list)
	requests = [call.args[1] for call in page.evaluate.await_args_list]
	origin = AppConfig.load_from_env().providers[provider_name].domain
	assert all(arg['origin'] == origin for arg in requests)
	assert all(call.args[0][0]['domain'] == urlsplit(origin).hostname for call in context.add_cookies.await_args_list)
	assert sum(arg['path'] == '/api/user/auth/refresh' for arg in requests) == 2
	assert sum(arg['path'] == '/api/user/checkin' for arg in requests) == 2
	assert [arg['token'] for arg in requests if arg['path'] == '/api/user/checkin'] == [
		'renewed-token-one',
		'renewed-token-two',
	]
	page.expect_response.assert_not_called()
	assert not list(checkin.ANYROUTER_SESSION_DIR.glob('*.tmp'))
	output = capsys.readouterr().out
	assert all(secret not in output for secret in (seed, 'rotated-refresh-one', 'renewed-token-one'))


@pytest.mark.asyncio
async def test_lumina_does_not_reuse_anyrouter_refresh_cache(browser):
	page, context = browser
	seed = 'test-refresh-seed'
	checkin.ANYROUTER_SESSION_DIR.mkdir()
	legacy = checkin.ANYROUTER_SESSION_DIR / f'{checkin.hashlib.sha256(seed.encode()).hexdigest()}.enc'
	legacy.write_bytes(b'anyrouter-only-cache')
	account = AccountConfig(provider='lumina', cookies={'new_api_refresh': seed}, api_user='123')
	page.evaluate.side_effect = [
		api_response({'checkin_enabled': True}),
		api_response({'access_token': 'renewed-token', 'user': {'id': 123}}),
		api_response({'id': 123, 'quota': 500000}),
		api_response({'checkin_date': TODAY}),
		api_response({'id': 123, 'quota': 1000000}),
	]
	context.cookies.return_value = [{'name': 'new_api_refresh', 'value': 'rotated-refresh'}]

	success, _, _ = await checkin.check_in_account(account, 0, AppConfig.load_from_env(), TODAY)

	assert success is True
	assert legacy.read_bytes() == b'anyrouter-only-cache'
	assert len(list(checkin.ANYROUTER_SESSION_DIR.glob('lumina-*.enc'))) == 1
	assert context.add_cookies.await_args.args[0][0]['value'] == seed


@pytest.mark.asyncio
@pytest.mark.parametrize('record_date', [TODAY, '2026-12-01'])
async def test_lumina_already_checked_in_requires_the_beijing_day(browser, record_date):
	page, context = browser
	account = AccountConfig(provider='lumina', cookies={'session': 'test-only-session'}, api_user='123')
	page.evaluate.side_effect = [
		api_response({'checkin_enabled': True}),
		api_response({'id': 123, 'quota': 500000}),
		{'status': 200, 'payload': {'success': False, 'message': '今日已签到'}},
		api_response({'stats': {'checked_in_today': True, 'records': [{'checkin_date': record_date}]}}),
		api_response({'id': 123, 'quota': 500000}),
	]

	success, _, _ = await checkin.check_in_account(account, 0, AppConfig.load_from_env(), TODAY)

	assert success is (record_date == TODAY)
	context.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
	'error', ['revoked', 'wrong_account', 'missing_token', 'no_rotation', 'timeout', 'write_failure']
)
async def test_failed_renewal_never_checks_in_or_retries(browser, monkeypatch, error):
	page, context = browser
	account = AccountConfig(cookies={'new_api_refresh': 'test-refresh-seed'}, api_user='123')
	refresh_response = api_response({'access_token': 'renewed-token', 'user': {'id': 123}})
	if error == 'revoked':
		refresh_response = {'status': 401, 'payload': {'success': False, 'code': 'AUTH_SESSION_REVOKED'}}
	elif error == 'wrong_account':
		refresh_response = api_response({'access_token': 'renewed-token', 'user': {'id': 321}})
	elif error == 'missing_token':
		refresh_response = api_response({'user': {'id': 123}})
	elif error == 'timeout':
		refresh_response = TimeoutError()
	elif error == 'write_failure':

		def cannot_replace(self, target):
			raise PermissionError('test-only write failure')

		monkeypatch.setattr(Path, 'replace', cannot_replace)
	page.evaluate.side_effect = [api_response({'checkin_enabled': True}), refresh_response]
	context.cookies.return_value = [
		{'name': 'new_api_refresh', 'value': 'test-refresh-seed' if error == 'no_rotation' else 'rotated-token'}
	]

	success, _, result = await checkin.check_in_account(account, 0, AppConfig.load_from_env(), TODAY)

	assert success is False
	assert result['success'] is False
	assert [call.args[1]['path'] for call in page.evaluate.await_args_list] == [
		'/api/status',
		'/api/user/auth/refresh',
	]
	assert not list(checkin.ANYROUTER_SESSION_DIR.glob('*'))
	context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_corrupt_renewal_cache_does_not_replay_initial_cookie(browser):
	page, context = browser
	account = AccountConfig(cookies={'new_api_refresh': 'test-refresh-seed'}, api_user='123')
	checkin.ANYROUTER_SESSION_DIR.mkdir()
	cache_file = checkin.ANYROUTER_SESSION_DIR / f'{checkin.hashlib.sha256(b"test-refresh-seed").hexdigest()}.enc'
	cache_file.write_bytes(b'tampered-ciphertext')

	success, _, result = await checkin.check_in_account(account, 0, AppConfig.load_from_env(), TODAY)

	assert success is False
	assert 'encrypted session cache is invalid' in result['error']
	page.evaluate.assert_not_awaited()
	context.new_page.assert_not_awaited()
	assert cache_file.read_bytes() == b'tampered-ciphertext'


@pytest.mark.asyncio
async def test_open_checkin_uses_scoped_token_on_the_new_endpoint(browser, monkeypatch, capsys):
	page, context = browser
	token = DUMMY_ACCESS_TOKEN
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'access_token': token}]))
	accounts = load_accounts_config()
	assert accounts is not None
	page.evaluate.side_effect = [
		api_response({'checkin_enabled': True, 'turnstile_check': False}),
		api_response({'id': 123, 'quota': 500000}),
		api_response({'checkin_date': TODAY, 'quota_awarded': 500000}),
		api_response({'id': 123, 'quota': 1000000}),
	]

	success, before, after = await checkin.check_in_account(accounts[0], 0, AppConfig.load_from_env(), TODAY)

	assert success is True
	assert before['quota'] == 1
	assert after['quota'] == 2
	requests = [call.args[1] for call in page.evaluate.await_args_list]
	assert [(arg['method'], arg['path'], arg['token']) for arg in requests] == [
		('GET', '/api/status', None),
		('GET', '/api/user/self', token),
		('POST', '/api/user/checkin', token),
		('GET', '/api/user/self', token),
	]
	assert token not in capsys.readouterr().out
	context.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('signed_externally', [False, True])
async def test_repeat_after_midnight_requires_a_record_for_the_beijing_day(
	browser, monkeypatch, tmp_path, signed_externally
):
	page, _ = browser
	clock = MagicMock(wraps=datetime)
	clock.now.side_effect = [
		datetime(2026, 12, 1, 16, 8, tzinfo=UTC),
		datetime(2026, 12, 2, 6, 38, tzinfo=UTC),
		datetime(2026, 12, 2, 7, 8, tzinfo=UTC),
	]
	monkeypatch.setattr(checkin, 'datetime', clock)
	monkeypatch.setattr(checkin, 'RUNTIME', tmp_path)
	monkeypatch.setattr(checkin.notify, 'telegram_bot_token', None)
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'access_token': DUMMY_ACCESS_TOKEN}]))
	monkeypatch.delenv('XINGCHI_ACCOUNTS', raising=False)
	monkeypatch.delenv('API_PERKS_GITHUB_REPO', raising=False)
	status = api_response({'checkin_enabled': True})
	profile = api_response({'id': 123, 'quota': 500000})
	credited_profile = api_response({'id': 123, 'quota': 1000000})
	duplicate = {'status': 200, 'payload': {'success': False, 'message': 'Already checked in today'}}
	old_record = {'checkin_date': '2026-12-01', 'quota_awarded': 500000}
	current_record = {'checkin_date': TODAY, 'quota_awarded': 500000}
	old_history = api_response({'stats': {'checked_in_today': True, 'records': [old_record]}})
	current_history = api_response({'stats': {'checked_in_today': True, 'records': [current_record, old_record]}})
	second_attempt = [duplicate, current_history] if signed_externally else [api_response(current_record)]
	page.evaluate.side_effect = [
		status,
		profile,
		duplicate,
		old_history,
		status,
		credited_profile if signed_externally else profile,
		*second_attempt,
		credited_profile,
	]
	state_path = tmp_path / 'daily.json'

	with pytest.raises(SystemExit) as result:
		await checkin.main(poll=True)
	assert result.value.code == 1
	state = checkin.read_state(state_path)
	assert state['date'] == TODAY
	assert [row['status'] for row in state['accounts'].values()] == ['FAIL']

	for _ in range(2):
		with pytest.raises(SystemExit) as result:
			await checkin.main(poll=True)
		assert result.value.code == 0
	(row,) = checkin.read_state(state_path)['accounts'].values()
	assert row['status'] == 'SUCCESS'
	assert ('签到获得: +$1.00' in row['report']) is not signed_externally
	assert sum(call.args[1]['method'] == 'POST' for call in page.evaluate.await_args_list) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('cookies', [{'session': 'test-only-session'}, 'session=test-only-session'])
async def test_existing_session_uses_new_checkin_without_linuxdo(browser, monkeypatch, capsys, cookies):
	page, context = browser
	monkeypatch.delenv('LINUXDO_STORAGE_STATE', raising=False)
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'cookies': cookies, 'api_user': '123'}]))
	accounts = load_accounts_config()
	assert accounts is not None
	page.evaluate.side_effect = [
		api_response({'checkin_enabled': True, 'turnstile_check': False}),
		api_response({'id': 123, 'quota': 500000}),
		api_response({'checkin_date': TODAY, 'quota_awarded': 500000}),
		api_response({'id': 123, 'quota': 1000000}),
	]

	success, before, after = await checkin.check_in_account(accounts[0], 0, AppConfig.load_from_env(), TODAY)

	assert success is True
	assert before['quota'] == 1
	assert after['quota'] == 2
	context.add_cookies.assert_awaited_once_with(
		[{'name': 'session', 'value': 'test-only-session', 'url': 'https://anyrouter.top'}]
	)
	requests = [call.args[1] for call in page.evaluate.await_args_list]
	assert [(arg['method'], arg['path'], arg['token'], arg['apiUser']) for arg in requests] == [
		('GET', '/api/status', None, '123'),
		('GET', '/api/user/self', '', '123'),
		('POST', '/api/user/checkin', '', '123'),
		('GET', '/api/user/self', '', '123'),
	]
	assert all(arg['apiUserKey'] == 'new-api-user' for arg in requests)
	page.expect_response.assert_not_called()
	assert 'test-only-session' not in capsys.readouterr().out
	context.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
	'profile_response',
	[
		{'status': 401, 'payload': {'success': False, 'code': 'AUTH_UNAUTHORIZED'}},
		api_response({'id': 321}),
	],
)
@pytest.mark.parametrize('use_session', [False, True])
async def test_unverified_account_does_not_attempt_checkin(browser, profile_response, use_session):
	page, _ = browser
	account = AccountConfig(
		cookies={'session': 'test-only-session'} if use_session else None,
		api_user='123',
		access_token=None if use_session else DUMMY_ACCESS_TOKEN,
	)
	page.evaluate.side_effect = [api_response({'checkin_enabled': True}), profile_response]

	success, _, result = await checkin.check_in_account(account, 0, AppConfig.load_from_env(), TODAY)

	assert success is False
	assert result['success'] is False
	if profile_response['status'] == 401:
		assert 'code=AUTH_UNAUTHORIZED' in result['error']
	assert all(call.args[1]['method'] == 'GET' for call in page.evaluate.await_args_list)


@pytest.mark.asyncio
async def test_challenge_page_is_a_failure_instead_of_a_skip(browser):
	page, _ = browser
	page.evaluate.return_value = {'status': 200, 'payload': None}
	success, _, result = await checkin.check_in_account(
		AccountConfig(cookies=None, access_token=DUMMY_ACCESS_TOKEN), 0, AppConfig.load_from_env(), TODAY
	)
	assert success is False
	assert '/api/status' in result['error']


@pytest.mark.asyncio
@pytest.mark.parametrize(
	('user_id', 'checked_in', 'checkin_enabled', 'success'),
	[
		(123, True, False, True),
		(123, None, False, False),
		(321, True, False, False),
		(123, None, True, True),
		(123, False, True, True),
		(321, None, True, False),
	],
)
async def test_linuxdo_login_requires_verified_account_and_reward(
	browser, monkeypatch, capsys, user_id, checked_in, checkin_enabled, success
):
	page, context = browser
	linuxdo_cookie = {'domain': 'connect.linux.do', 'name': 'session', 'value': 'fake-linuxdo-cookie'}
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'api_user': '123'}]))
	monkeypatch.setenv(
		'LINUXDO_STORAGE_STATE',
		json.dumps(
			{'cookies': [linuxdo_cookie, {'domain': 'anyrouter.top', 'name': 'session', 'value': 'old-cookie'}]}
		),
	)
	accounts = load_accounts_config()
	assert accounts is not None
	page.evaluate.side_effect = [
		api_response({'checkin_enabled': checkin_enabled, 'linuxdo_oauth': True, 'linuxdo_client_id': 'example'}),
		api_response({'flow_token': 'fake-oauth-flow'}),
		api_response({'id': 123, 'quota': 500000}),
		api_response({'checkin_date': TODAY, 'quota_awarded': 500000}),
		api_response({'id': 123, 'quota': 1000000}),
	]
	login = {'access_token': 'fake-login-token', 'user': {'id': user_id}}
	if checked_in is not None:
		login['checked_in'] = checked_in
	callback = SimpleNamespace(status=200, json=AsyncMock(return_value={'success': True, 'data': login}))
	page.expect_response.return_value.__aenter__.return_value = SimpleNamespace(
		value=AsyncMock(return_value=callback)()
	)

	result, _, details = await checkin.check_in_account(accounts[0], 0, AppConfig.load_from_env(), TODAY)

	assert result is success
	assert details['success'] is success
	cast(AsyncMock, checkin.launch_login_context).assert_awaited_once_with(
		ANY, use_proxy=False, storage_state={'cookies': [linuxdo_cookie], 'origins': []}
	)
	authorize_url = urlsplit(page.goto.await_args.args[0])
	assert authorize_url.hostname == 'connect.linux.do'
	assert parse_qs(authorize_url.query)['state'] == ['fake-oauth-flow']
	requests = [call.args[1] for call in page.evaluate.await_args_list]
	assert requests[1]['data'] == {'provider': 'linuxdo', 'intent': 'login'}
	expected_paths = ['/api/status', '/api/oauth/state']
	if user_id == 123:
		expected_paths.append('/api/user/self')
		if checkin_enabled:
			expected_paths.extend(['/api/user/checkin', '/api/user/self'])
			assert requests[3]['method'] == 'POST'
		assert requests[-1]['token'] == 'fake-login-token'
		output = capsys.readouterr().out
		assert 'login verified via /api/user/self' in output
		assert 'fake-login-token' not in output
		if not success:
			assert 'no check-in confirmation' in details['error']
	assert [arg['path'] for arg in requests] == expected_paths
	context.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('token', [None, DUMMY_ACCESS_TOKEN])
async def test_interactive_checkin_does_not_attempt_login_or_post(browser, monkeypatch, token):
	page, context = browser
	page.evaluate.return_value = api_response({'checkin_enabled': True, 'turnstile_check': True})
	account = AccountConfig(cookies=None, api_user='123', access_token=token)
	monkeypatch.setenv(
		'LINUXDO_STORAGE_STATE',
		json.dumps({'cookies': [{'domain': 'linux.do', 'name': 'session', 'value': 'test-only'}]}),
	)
	success, _, result = await checkin.check_in_account(account, 0, AppConfig.load_from_env(), TODAY)
	assert success is False
	assert 'interactive verification' in result['error']
	page.evaluate.assert_awaited_once()
	page.expect_response.assert_not_called()
	context.close.assert_awaited_once()
