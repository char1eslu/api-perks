#!/usr/bin/env python3
"""
API Perks 多站签到
"""

import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import os
import sys
from datetime import UTC, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlencode, urlsplit

if hasattr(sys.stdout, 'reconfigure'):
	sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, 'reconfigure'):
	sys.stderr.reconfigure(line_buffering=True)

import httpx
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from utils.agentrouter import check_in_agentrouter
from utils.browser import (
	LINUXDO_AUTHORIZE_URL,
	LINUXDO_OAUTH_API_SUFFIX,
	BrowserLoginResult,
	decode_browser_storage_state,
	has_session_cookie,
	is_logged_in,
	launch_login_context,
	load_browser_login_settings,
	login_with_email_form,
	login_with_linuxdo_oauth,
	navigate_login_page,
	prepare_browser_page,
	save_login_screenshot,
	verify_browser_login,
	wait_for_waf_ready,
)
from utils.config import AccountConfig, AppConfig, ProviderConfig, load_accounts_config
from utils.debug import debug_print, is_debug_enabled
from utils.manual_dispatch import latest_manual_run
from utils.notify import NotificationKit
from utils.omniai import check_in_omniai
from utils.proxy import get_proxy_server
from utils.xingchi import check_in_xingchi

load_dotenv(interpolate=False)
notify = NotificationKit()

BJT = timezone(timedelta(hours=8))
RUNTIME = Path('.runtime')
ANYROUTER_SESSION_DIR = Path('.anyrouter_sessions')


def read_state(path: Path) -> dict:
	if not path.exists():
		return {}
	state = json.loads(path.read_text(encoding='utf-8'))
	if not isinstance(state, dict):
		raise ValueError('Invalid check-in state')
	return state


def save_state(path: Path, state: dict) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	temporary = path.with_suffix('.tmp')
	try:
		with os.fdopen(
			os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8'
		) as stream:
			json.dump(state, stream, ensure_ascii=False)
		temporary.replace(path)
	finally:
		temporary.unlink(missing_ok=True)


def parse_cookies(cookies_data):
	"""解析 cookies 数据"""
	if isinstance(cookies_data, dict):
		return cookies_data

	if isinstance(cookies_data, str):
		cookies_dict = {}
		for cookie in cookies_data.split(';'):
			if '=' in cookie:
				key, value = cookie.strip().split('=', 1)
				cookies_dict[key] = value
		return cookies_dict
	return {}


async def get_waf_cookies_with_browser(
	account_name: str,
	login_url: str,
	required_cookies: list[str],
	*,
	use_proxy: bool = False,
):
	"""使用浏览器获取 WAF cookies"""
	print(f'[PROCESSING] {account_name}: Starting browser to get WAF cookies...')

	settings = load_browser_login_settings(account_name, 'session', persist_profile=False)
	context = await launch_login_context(settings, use_proxy=use_proxy)

	try:
		page = await context.new_page()
		await prepare_browser_page(page)
		print(f'[PROCESSING] {account_name}: Access login page to get initial cookies...')

		await page.goto(login_url, wait_until='domcontentloaded')
		await wait_for_waf_ready(page)

		cookies = await context.cookies()

		waf_cookies = {}
		for cookie in cookies:
			cookie_name = cookie.get('name')
			cookie_value = cookie.get('value')
			if cookie_name in required_cookies and cookie_value is not None:
				waf_cookies[cookie_name] = cookie_value

		print(f'[INFO] {account_name}: Got {len(waf_cookies)} WAF cookies')

		missing_cookies = [c for c in required_cookies if c not in waf_cookies]

		if missing_cookies:
			print(f'[FAILED] {account_name}: Missing WAF cookies: {missing_cookies}')
			return None

		print(f'[SUCCESS] {account_name}: Successfully got all WAF cookies')
		return waf_cookies

	except Exception as e:
		print(f'[FAILED] {account_name}: Error occurred while getting WAF cookies: {e}')
		return None
	finally:
		await context.close()


async def login_with_credentials(
	account_name: str,
	provider_config,
	provider_name: str,
	email: str,
	password: str,
) -> BrowserLoginResult | None:
	"""使用邮箱密码通过浏览器登录，返回 cookies 与拦截到的 api user id。"""
	print(f'[PROCESSING] {account_name}: Logging in with email/password...')

	login_url = f'{provider_config.domain}{provider_config.login_path}'
	settings = load_browser_login_settings(
		account_name,
		provider_name,
		persist_profile=provider_config.persist_profile,
	)
	timeout_ms = settings.wait_timeout_ms

	debug_print(
		f'[INFO] {account_name}: Browser profile={settings.profile_dir}, '
		f'persist={settings.persist_profile}, headless={settings.headless}, timeout={timeout_ms}ms'
	)

	print(
		f'[INFO] {account_name}: Provider proxy={"enabled" if provider_config.use_proxy else "disabled"} '
		f'({provider_name})'
	)

	try:
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
	except Exception as e:
		print(f'[FAILED] {account_name}: Browser launch failed: {e}')
		return None

	page = None
	try:
		page = await context.new_page()
		await prepare_browser_page(page)
		await navigate_login_page(
			page,
			login_url,
			timeout_ms,
			provider=provider_name,
			account_name=account_name,
		)

		if not await is_logged_in(page):
			if await has_session_cookie(page):
				print(f'[WARN] {account_name}: Stale session cookie on login page, forcing email login')
			await save_login_screenshot(page, provider_name, account_name, 'before-email-login')
			await login_with_email_form(
				page,
				email,
				password,
				timeout_ms,
				provider=provider_name,
				account_name=account_name,
			)
		else:
			print(f'[INFO] {account_name}: Browser profile already logged in')

		console_url = f'{provider_config.domain}/console'
		user_profile = await verify_browser_login(page, console_url, timeout_ms)
		if not user_profile:
			cookies = await context.cookies()
			cookie_names = [c.get('name') for c in cookies if c.get('name')]
			print(f'[FAILED] {account_name}: Login failed - /api/user/self not verified')
			debug_print(f'[INFO] {account_name}: Current URL: {page.url}')
			debug_print(f'[INFO] {account_name}: Got cookies: {cookie_names}')
			await save_login_screenshot(page, provider_name, account_name, 'not-authenticated')
			await context.close()
			return None

		cookies = await context.cookies()
		all_cookies: dict[str, str] = {}
		for cookie in cookies:
			name = cookie.get('name')
			value = cookie.get('value')
			if isinstance(name, str) and isinstance(value, str) and name and value:
				all_cookies[name] = value
		api_user = str(user_profile['id']) if user_profile.get('id') is not None else None

		success_msg = f'[SUCCESS] {account_name}: Login successful, got {len(all_cookies)} cookies'
		if is_debug_enabled() and api_user:
			success_msg += f', api_user={api_user}'
		print(success_msg)
		await context.close()
		return BrowserLoginResult(cookies=all_cookies, api_user=api_user)

	except Exception as e:
		print(f'[FAILED] {account_name}: Error during login: {e}')
		if page is not None:
			await save_login_screenshot(page, provider_name, account_name, 'login-error')
		await context.close()
		return None


async def login_with_linuxdo(
	account_name: str,
	provider_config,
	storage_state: dict,
	existing_cookies: dict,
) -> BrowserLoginResult | None:
	"""使用已有 Linux.do 登录态退出并重新授权 AgentRouter。"""
	print(f'[PROCESSING] {account_name}: Logging in through Linux.do OAuth...')
	settings = load_browser_login_settings(account_name, 'agentrouter', persist_profile=False)
	timeout_ms = settings.wait_timeout_ms

	try:
		context = await launch_login_context(
			settings,
			use_proxy=provider_config.use_proxy,
			storage_state=storage_state,
		)
	except Exception as e:
		print(f'[FAILED] {account_name}: Browser launch failed: {e}')
		return None

	page = None
	try:
		if existing_cookies:
			from urllib.parse import urlparse

			host = urlparse(provider_config.domain).hostname
			if host:
				await context.add_cookies(
					[
						{
							'name': name,
							'value': value,
							'domain': host,
							'path': '/',
							'secure': True,
						}
						for name, value in existing_cookies.items()
						if name and value
					]
				)

		page = await context.new_page()
		await prepare_browser_page(page)
		profile, checked_in = await login_with_linuxdo_oauth(
			page,
			f'{provider_config.domain}{provider_config.login_path}',
			timeout_ms,
		)
		verified_profile = await verify_browser_login(page, f'{provider_config.domain}/console', timeout_ms)
		if verified_profile:
			profile = verified_profile

		cookies = await context.cookies([provider_config.domain])
		agentrouter_cookies: dict[str, str] = {}
		for cookie in cookies:
			name = cookie.get('name')
			value = cookie.get('value')
			if isinstance(name, str) and isinstance(value, str) and name and value:
				agentrouter_cookies[name] = value
		api_user = str(profile['id']) if profile.get('id') is not None else None
		if not agentrouter_cookies or not api_user:
			raise ValueError('AgentRouter session was not created by Linux.do authorization')

		if checked_in is True:
			print(f'[SUCCESS] {account_name}: Linux.do re-login completed and check-in reward was granted')
		elif checked_in is False:
			print(f'[SUCCESS] {account_name}: Linux.do re-login completed; no new reward was reported')
		else:
			print(f'[SUCCESS] {account_name}: Linux.do re-login completed')

		await context.close()
		return BrowserLoginResult(cookies=agentrouter_cookies, api_user=api_user, checked_in=checked_in)
	except Exception as e:
		print(f'[FAILED] {account_name}: Linux.do OAuth login failed: {e}')
		if page is not None:
			await save_login_screenshot(page, 'agentrouter', account_name, 'linuxdo-oauth-error')
		await context.close()
		return None


def user_balance(profile: dict) -> dict:
	quota = round(profile.get('quota', 0) / 500000, 2)
	used = round(profile.get('used_quota', 0) / 500000, 2)
	return {
		'success': True,
		'quota': quota,
		'used_quota': used,
		'display': f':money: Current balance: ${quota}, Used: ${used}',
	}


def get_user_info(client, headers, user_info_url: str):
	"""获取用户信息"""
	try:
		response = client.get(user_info_url, headers=headers, timeout=30)

		if response.status_code == 200:
			data = response.json()
			if data.get('success'):
				return user_balance(data.get('data', {}))
		return {'success': False, 'error': f'Failed to get user info: HTTP {response.status_code}'}
	except Exception as e:
		return {'success': False, 'error': f'Failed to get user info: {str(e)[:50]}...'}


async def prepare_cookies(account_name: str, provider_config, user_cookies: dict) -> dict | None:
	"""准备请求所需的 cookies（可能包含 WAF cookies）"""
	waf_cookies = {}

	if provider_config.needs_waf_cookies():
		login_url = f'{provider_config.domain}{provider_config.login_path}'
		waf_cookies = await get_waf_cookies_with_browser(
			account_name,
			login_url,
			provider_config.waf_cookie_names,
			use_proxy=provider_config.use_proxy,
		)
		if not waf_cookies:
			print(f'[FAILED] {account_name}: Unable to get WAF cookies')
			return None
	else:
		print(f'[INFO] {account_name}: Bypass WAF not required, using user cookies directly')

	return {**waf_cookies, **user_cookies}


def execute_check_in(client, account_name: str, provider_config, headers: dict):
	"""执行签到请求"""
	print(f'[NETWORK] {account_name}: Executing check-in')

	checkin_headers = headers.copy()
	checkin_headers.update({'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest'})

	sign_in_url = f'{provider_config.domain}{provider_config.sign_in_path}'
	response = client.post(sign_in_url, headers=checkin_headers, timeout=30)

	print(f'[RESPONSE] {account_name}: Response status code {response.status_code}')

	if response.status_code == 200:
		try:
			result = response.json()
			if result.get('ret') == 1 or result.get('code') == 0 or result.get('success'):
				print(f'[SUCCESS] {account_name}: Check-in successful!')
				return True
			else:
				error_msg = result.get('msg', result.get('message', 'Unknown error'))
				already_checked_keywords = ['已经签到', '已签到', '重复签到', 'already checked', 'already signed']
				if any(keyword in error_msg.lower() for keyword in already_checked_keywords):
					print(f'[SUCCESS] {account_name}: Already checked in today')
					return True
				print(f'[FAILED] {account_name}: Check-in failed - {error_msg}')
				return False
		except json.JSONDecodeError:
			if 'success' in response.text.lower():
				print(f'[SUCCESS] {account_name}: Check-in successful!')
				return True
			else:
				print(f'[FAILED] {account_name}: Check-in failed - Invalid response format')
				return False
	else:
		print(f'[FAILED] {account_name}: Check-in failed - HTTP {response.status_code}')
		return False


def format_check_in_notification(detail: dict) -> str:
	"""格式化签到通知消息"""
	usage_before = f'  |  累计消耗: ${detail["before_used"]:.2f}' if detail.get('tracks_usage', True) else ''
	usage_after = f'  |  累计消耗: ${detail["after_used"]:.2f}' if detail.get('tracks_usage', True) else ''
	lines = [
		f'[CHECK-IN] {detail["name"]}',
		'  ━━━━━━━━━━━━━━━━━━━━',
		'  签到前',
		f'     余额: ${detail["before_quota"]:.2f}{usage_before}',
		'  签到后',
		f'     余额: ${detail["after_quota"]:.2f}{usage_after}',
	]

	has_reward = detail['check_in_reward'] != 0
	has_usage = detail['usage_increase'] != 0

	if has_reward or has_usage or detail['balance_change'] != 0:
		lines.append('  ━━━━━━━━━━━━━━━━━━━━')

		if not has_reward and has_usage:
			lines.append('  今日已签到（期间有使用）')
		elif not has_reward:
			lines.append('  今日已签到')

		if has_reward:
			lines.append(f'  签到获得: +${detail["check_in_reward"]:.2f}')

		if has_usage:
			lines.append(f'  期间消耗: ${detail["usage_increase"]:.2f}')

		if detail['balance_change'] != 0:
			change_symbol = '+' if detail['balance_change'] > 0 else ''
			lines.append(f'  余额变化: {change_symbol}${detail["balance_change"]:.2f}')
	else:
		lines.extend(['  ━━━━━━━━━━━━━━━━━━━━', '  今日已签到，无变化'])

	return '\n'.join(lines)


async def check_in_newapi(
	account: AccountConfig, account_name: str, provider: ProviderConfig, today: str
) -> tuple[bool | None, dict | None, dict | None]:
	origin = provider.domain.rstrip('/')
	context = None
	before = None
	token = (account.access_token or '').strip()
	session_cookies = parse_cookies(account.cookies)
	refresh_seed = session_cookies.get('new_api_refresh')
	refresh_value = refresh_seed
	session_cipher = None
	session_path = None
	login = None
	storage_state = None

	def failure(message: str) -> tuple[bool, dict | None, dict]:
		print(f'[FAILED] {account_name}: {message}')
		return False, before, {'success': False, 'error': message}

	try:
		if refresh_seed is not None:
			if not isinstance(refresh_seed, str) or not refresh_seed.strip() or not account.api_user:
				return failure('New API automatic renewal requires new_api_refresh and api_user')
			key = hashlib.sha256(b'AnyRouter refresh cache\0' + refresh_seed.encode()).digest()
			session_cipher = Fernet(base64.urlsafe_b64encode(key))
			cache_name = hashlib.sha256(refresh_seed.encode()).hexdigest()
			if account.provider != 'anyrouter':
				cache_name = f'{account.provider}-{cache_name}'
			session_path = ANYROUTER_SESSION_DIR / f'{cache_name}.enc'
			if session_path.exists():
				try:
					refresh_value = session_cipher.decrypt(session_path.read_bytes()).decode()
				except (InvalidToken, UnicodeError):
					return failure('New API encrypted session cache is invalid; export a new refresh Cookie')
		elif token:
			session_cookies = {}
		if not token and not session_cookies:
			if not account.api_user:
				return failure('New API Linux.do login requires api_user to verify the account')
			try:
				state = decode_browser_storage_state(os.getenv('LINUXDO_STORAGE_STATE', ''))
			except ValueError as exc:
				return failure(str(exc))
			cookies = [
				cookie
				for cookie in state['cookies']
				if cookie['domain'] in ('linux.do', '.linux.do') or cookie['domain'].endswith('.linux.do')
			]
			if not cookies:
				return failure('LINUXDO_STORAGE_STATE contains no Linux.do cookies')
			# Restoring a New API session would skip the login that is being checked.
			storage_state = {'cookies': cookies, 'origins': []}

		settings = load_browser_login_settings(account_name, account.provider, persist_profile=False)
		context = await launch_login_context(settings, use_proxy=provider.use_proxy, storage_state=storage_state)
		bootstrap_cookies = {
			name: value
			for name, value in session_cookies.items()
			if refresh_seed is None or name not in ('new_api_refresh', 'new_api_has_session')
		}
		if bootstrap_cookies:
			await context.add_cookies(
				[{'name': name, 'value': value, 'url': origin} for name, value in bootstrap_cookies.items()]
			)
			print(f'[AUTH] {account_name}: Using existing session cookies with the new check-in endpoint')
		page = await context.new_page()
		await prepare_browser_page(page)
		await page.goto(
			f'{origin}{provider.login_path}', wait_until='domcontentloaded', timeout=settings.wait_timeout_ms
		)
		await wait_for_waf_ready(page, settings.wait_timeout_ms)

		async def request(
			path: str, method: str = 'GET', token: str | None = None, data: dict | None = None
		) -> tuple[int, dict]:
			result = await page.evaluate(
				"""async ({origin, path, method, token, data, apiUser, apiUserKey}) => {
					const url = new URL(path, origin);
					if (location.origin !== origin || url.origin !== origin) throw new Error('Unexpected origin');
					const headers = {'Accept': 'application/json'};
					if (token) headers.Authorization = `Bearer ${token}`;
					if (apiUser) headers[apiUserKey] = String(apiUser);
					if (data) headers['Content-Type'] = 'application/json';
					const response = await fetch(url, {
						method, headers, redirect: 'error', credentials: 'same-origin',
						body: data ? JSON.stringify(data) : undefined,
						signal: AbortSignal.timeout(30000)
					});
					const payload = await response.json().catch(() => null);
					return {status: response.status, payload};
				}""",
				{
					'origin': origin,
					'path': path,
					'method': method,
					'token': token,
					'data': data,
					'apiUser': account.api_user if session_cookies else None,
					'apiUserKey': provider.api_user_key,
				},
			)
			payload = result['payload']
			return result['status'], payload if isinstance(payload, dict) else {}

		status, payload = await request('/api/status')
		options = payload.get('data')
		if status != 200 or payload.get('success') is not True or not isinstance(options, dict):
			return failure(f'Could not read New API check-in status from /api/status (HTTP {status})')
		if options.get('checkin_enabled') is True and options.get('turnstile_check') is True:
			return failure('New API check-in requires interactive verification')
		if token or session_cookies:
			if options.get('checkin_enabled') is False:
				print(f'[SKIP] {account_name}: New API disabled check-in (checkin_enabled=false)')
				return None, None, None
			if options.get('checkin_enabled') is not True:
				return failure('New API /api/status did not specify checkin_enabled')
			if refresh_seed is not None:
				# The SPA must not rotate this Cookie outside the controlled refresh request.
				await page.goto(f'{origin}/api/status', wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
				await context.add_cookies(
					[
						{
							'name': 'new_api_refresh',
							'value': refresh_value,
							'domain': urlsplit(origin).hostname,
							'path': '/api/user/auth',
							'secure': True,
							'httpOnly': True,
							'sameSite': 'Strict',
						}
					]
				)
				status, payload = await request('/api/user/auth/refresh', 'POST')
				refreshed = payload.get('data')
				if status != 200 or payload.get('success') is not True or not isinstance(refreshed, dict):
					code = payload.get('code')
					detail = f', code={code}' if isinstance(code, str) and code else ''
					return failure(
						f'New API session renewal failed (HTTP {status}{detail}); export a new refresh Cookie'
					)
				renewed_token = refreshed.get('access_token')
				user = refreshed.get('user')
				if not isinstance(renewed_token, str) or not renewed_token or not isinstance(user, dict):
					return failure('New API renewal did not return a login session')
				token = renewed_token
				if str(user.get('id')) != str(account.api_user):
					return failure('New API renewed session does not match the configured api_user')
				cookies = await context.cookies([f'{origin}/api/user/auth/refresh'])
				rotated = next((cookie['value'] for cookie in cookies if cookie['name'] == 'new_api_refresh'), None)
				if not isinstance(rotated, str) or not rotated or rotated == refresh_value:
					return failure('New API renewal did not rotate the refresh Cookie')
				assert session_cipher is not None and session_path is not None
				session_path.parent.mkdir(parents=True, exist_ok=True)
				temporary = session_path.with_suffix('.tmp')
				try:
					with temporary.open('wb') as session_file:
						os.chmod(temporary, 0o600)
						session_file.write(session_cipher.encrypt(rotated.encode()))
					temporary.replace(session_path)
				finally:
					temporary.unlink(missing_ok=True)
				print(f'[AUTH] {account_name}: Session renewed; rotated refresh Cookie saved encrypted')
		else:
			client_id = options.get('linuxdo_client_id')
			if options.get('linuxdo_oauth') is not True or not isinstance(client_id, str) or not client_id:
				return failure('New API Linux.do OAuth is not enabled')

			status, payload = await request('/api/oauth/state', 'POST', data={'provider': 'linuxdo', 'intent': 'login'})
			flow = payload.get('data')
			if status != 200 or payload.get('success') is not True or not isinstance(flow, dict):
				return failure(f'New API could not start Linux.do OAuth (HTTP {status})')
			flow_token = flow.get('flow_token')
			if not isinstance(flow_token, str) or not flow_token:
				return failure('New API returned no OAuth flow token')

			query = urlencode({'response_type': 'code', 'client_id': client_id, 'state': flow_token})
			print(f'[PROCESSING] {account_name}: Starting New API Linux.do OAuth')
			authorization_response = None
			try:
				async with page.expect_response(
					lambda response: response.url.startswith(f'{origin}{LINUXDO_OAUTH_API_SUFFIX}?'),
					timeout=settings.wait_timeout_ms,
				) as callback:
					authorization_response = await page.goto(
						f'{LINUXDO_AUTHORIZE_URL}?{query}',
						wait_until='domcontentloaded',
						timeout=settings.wait_timeout_ms,
					)
				response = await callback.value
			except PlaywrightTimeoutError:
				host = urlsplit(page.url).hostname or ''
				if host == 'linux.do' or host.endswith('.linux.do'):
					auth_http_status = authorization_response.status if authorization_response else 'unknown'
					challenge = bool(
						authorization_response
						and await authorization_response.header_value('cf-mitigated') == 'challenge'
					)
					login_form = await page.locator('input[type="password"]:visible').count() > 0
					consent_button = await page.get_by_role('button', name='授权', exact=True).first.is_visible()
					return failure(
						f'Linux.do did not return to New API (HTTP {auth_http_status}, '
						f'Cloudflare challenge={challenge}, login form={login_form}, consent button={consent_button})'
					)
				return failure('New API did not receive the Linux.do OAuth callback')

			if response.status != 200:
				return failure(f'New API rejected the Linux.do OAuth callback (HTTP {response.status})')
			payload = await response.json()
			login = payload.get('data')
			if payload.get('success') is not True or not isinstance(login, dict):
				return failure('New API rejected the Linux.do OAuth callback')
			access_token = login.get('access_token')
			user = login.get('user')
			if not isinstance(access_token, str) or not access_token or not isinstance(user, dict):
				return failure('New API Linux.do OAuth did not return a login session')
			if str(user.get('id')) != str(account.api_user):
				return failure('New API Linux.do login does not match the configured api_user')
			token = access_token

		status, payload = await request(provider.user_info_path, token=token)
		profile = payload.get('data')
		if (
			status != 200
			or payload.get('success') is not True
			or not isinstance(profile, dict)
			or not profile.get('id')
		):
			code = payload.get('code')
			detail = f', code={code}' if isinstance(code, str) and code else ''
			return failure(f'New API could not verify the account via /api/user/self (HTTP {status}{detail})')
		if account.api_user and str(profile['id']) != str(account.api_user):
			return failure('New API account does not match the configured api_user')
		if login is not None:
			print(f'[INFO] {account_name}: New API Linux.do login verified via /api/user/self')
			if options.get('checkin_enabled') is not True:
				if login.get('checked_in') is not True:
					return failure('New API Linux.do login returned no check-in confirmation')
				print(f'[SUCCESS] {account_name}: New API confirmed check-in in the Linux.do OAuth callback')
				return True, None, user_balance(profile)

		before = user_balance(profile)

		assert provider.sign_in_path is not None
		status, payload = await request(provider.sign_in_path, 'POST', token)
		message = str(payload.get('message') or '').lower()
		already_checked = any(
			word in message for word in ('already checked in', '已签到', '已经签到', '已簽到', '已經簽到')
		)
		if status != 200 or (payload.get('success') is not True and not already_checked):
			return failure(f'New API check-in did not succeed (HTTP {status})')
		result = payload.get('data')
		claimed_today = not already_checked and isinstance(result, dict) and result.get('checkin_date') == today
		if not claimed_today:
			# The site's "today" can still refer to yesterday in Beijing.
			status, payload = await request(provider.sign_in_path, token=token)
			data = payload.get('data')
			stats = data.get('stats') if isinstance(data, dict) else None
			records = stats.get('records') if isinstance(stats, dict) else None
			if status != 200 or payload.get('success') is not True or not isinstance(records, list):
				return failure(f'Could not verify New API check-in history (HTTP {status})')
			if not any(isinstance(record, dict) and record.get('checkin_date') == today for record in records):
				return failure(f'New API has no check-in record for {today}; will retry')
		message = f'Check-in successful for {today}' if claimed_today else f'Check-in record confirmed for {today}'
		print(f'[SUCCESS] {account_name}: {message}')

		try:
			status, payload = await request(provider.user_info_path, token=token)
			profile = payload.get('data')
			if status == 200 and payload.get('success') is True and isinstance(profile, dict):
				after = user_balance(profile)
				after['check_in_reward'] = (
					after['quota'] + after['used_quota'] - before['quota'] - before['used_quota']
					if claimed_today
					else 0
				)
				return True, before, after
		except Exception as exc:
			print(f'[WARN] {account_name}: Post-check-in balance unavailable ({type(exc).__name__})')
		return True, before, None
	except Exception as exc:
		return failure(f'New API browser request failed ({type(exc).__name__})')
	finally:
		if context is not None:
			try:
				await context.close()
			except Exception as exc:
				print(f'[WARN] {account_name}: Browser close failed ({type(exc).__name__})')


async def check_in_account(account: AccountConfig, account_index: int, app_config: AppConfig, today: str):
	"""为单个账号执行签到操作"""
	account_name = account.get_display_name(account_index)
	print(f'\n[PROCESSING] Starting to process {account_name}')
	if account.provider == 'xingchi':
		return await check_in_xingchi(account, account_name, ANYROUTER_SESSION_DIR)
	if account.provider == 'omniai':
		return await check_in_omniai(account, account_name, today)

	provider_config = app_config.get_provider(account.provider)
	if not provider_config:
		print(f'[FAILED] {account_name}: Provider "{account.provider}" not found in configuration')
		return False, None, None

	print(f'[INFO] {account_name}: Using provider "{account.provider}" ({provider_config.domain})')
	if account.provider == 'agentrouter' and account.has_login_credentials() and not account.uses_linuxdo_oauth():
		return await check_in_agentrouter(account, provider_config)

	if (
		account.provider == 'lumina'
		or (account.provider == 'anyrouter' and provider_config.domain.rstrip('/') == 'https://anyrouter.top')
	) and provider_config.needs_manual_check_in():
		return await check_in_newapi(account, account_name, provider_config, today)

	# 显式认证方式优先
	all_cookies = None
	resolved_api_user: str | None = None
	auth_method = None
	check_in_completed = False
	if account.uses_linuxdo_oauth():
		storage_state_value = os.getenv('LINUXDO_STORAGE_STATE', '')
		try:
			storage_state = decode_browser_storage_state(storage_state_value)
		except ValueError as e:
			print(f'[FAILED] {account_name}: {e}')
			return False, None, None

		login_result = await login_with_linuxdo(
			account_name,
			provider_config,
			storage_state,
			parse_cookies(account.cookies),
		)
		if not login_result:
			return False, None, None
		if login_result.checked_in is not True:
			return False, None, {'success': False, 'error': 'AgentRouter OAuth did not confirm check-in'}
		all_cookies = login_result.cookies
		resolved_api_user = login_result.api_user
		auth_method = 'Linux.do OAuth'
		check_in_completed = True
	elif account.has_login_credentials():
		print(f'[INFO] {account_name}: Attempting email/password login (priority)...')
		assert account.email is not None and account.password is not None
		login_result = await login_with_credentials(
			account_name,
			provider_config,
			account.provider,
			account.email,
			account.password,
		)
		if login_result:
			all_cookies = login_result.cookies
			resolved_api_user = login_result.api_user
			auth_method = 'email/password'
			check_in_completed = account.provider == 'agentrouter'
		else:
			print(f'[FAILED] {account_name}: Email/password login failed, will not use stale session cookies')
			return False, None, None
	else:
		user_cookies = parse_cookies(account.cookies)
		if not user_cookies:
			print(f'[FAILED] {account_name}: Invalid configuration format')
			return False, None, None
		all_cookies = await prepare_cookies(account_name, provider_config, user_cookies)
		auth_method = 'session cookies'

	if not all_cookies:
		return False, None, None

	print(f'[AUTH] {account_name}: Using auth method -> {auth_method}')

	return run_check_in_requests(
		all_cookies,
		account,
		account_name,
		provider_config,
		api_user_override=resolved_api_user,
		use_proxy=provider_config.use_proxy,
		check_in_completed=check_in_completed,
	)


def run_check_in_requests(
	all_cookies: dict,
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	api_user_override: str | None = None,
	use_proxy: bool = False,
	check_in_completed: bool = False,
) -> tuple[bool, dict | None, dict | None]:
	"""执行 HTTP 签到请求（同步，避免在 async 上下文中使用阻塞 httpx）。"""
	try:
		client_kwargs: dict = {'http2': True, 'timeout': 30.0}
		proxy_url = get_proxy_server(use_proxy=use_proxy)
		if proxy_url:
			client_kwargs['proxy'] = proxy_url
			if is_debug_enabled():
				print(f'[INFO] {account_name}: HTTP client proxy enabled: {proxy_url}')
			else:
				print(f'[INFO] {account_name}: HTTP client proxy enabled')
		elif use_proxy:
			print(f'[WARN] {account_name}: Provider requires proxy but CHECKIN_PROXY_URL is not set')

		with httpx.Client(**client_kwargs) as client:
			client.cookies.update(all_cookies)

			headers = {
				'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
				'Accept': 'application/json, text/plain, */*',
				'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
				'Accept-Encoding': 'gzip, deflate, br, zstd',
				'Referer': provider_config.domain,
				'Origin': provider_config.domain,
				'Connection': 'keep-alive',
				'Sec-Fetch-Dest': 'empty',
				'Sec-Fetch-Mode': 'cors',
				'Sec-Fetch-Site': 'same-origin',
			}

			api_user = api_user_override or account.api_user
			if api_user:
				headers[provider_config.api_user_key] = api_user

			user_info_url = f'{provider_config.domain}{provider_config.user_info_path}'
			user_info_before = get_user_info(client, headers, user_info_url)
			if user_info_before and user_info_before.get('success'):
				print(user_info_before['display'])
			elif user_info_before:
				print(user_info_before.get('error', 'Unknown error'))

			if check_in_completed:
				return True, None, user_info_before

			if provider_config.needs_manual_check_in():
				success = execute_check_in(client, account_name, provider_config, headers)
				user_info_after = get_user_info(client, headers, user_info_url)
				return success, user_info_before, user_info_after

			user_info_after = get_user_info(client, headers, user_info_url)
			if provider_config.name == 'agentrouter':
				print(
					f'[FAILED] {account_name}: Session cookies cannot trigger AgentRouter login-based check-in; '
					'use auth_type=linuxdo_oauth or email/password'
				)
				return False, user_info_before, user_info_after
			if user_info_after and user_info_after.get('success'):
				print(f'[INFO] {account_name}: Check-in completed automatically (triggered by user info request)')
				return True, user_info_before, user_info_after
			error = user_info_after.get('error', 'Unknown error') if user_info_after else 'Unknown error'
			print(f'[FAILED] {account_name}: Auto check-in failed - {error}')
			return False, user_info_before, user_info_after

	except Exception as e:
		print(f'[FAILED] {account_name}: Error occurred during check-in process - {str(e)[:50]}...')
		return False, None, None


def account_report(account: AccountConfig, index: int, status: str, before: dict | None, after: dict | None) -> str:
	name = account.get_display_name(index)
	line = f'[{status}] {name}'
	if not after or not after.get('success'):
		return f'{line} · {after["error"]}' if after and after.get('error') else line
	tracks_usage = account.provider not in ('xingchi', 'omniai')
	reward = after.get('check_in_reward', 0)
	reward_text = f' · 签到获得: +${reward:.2f}' if reward else ''
	if 'quota' not in after:
		return f'{line}{reward_text}'
	quota, used = after['quota'], after['used_quota']
	if status != 'SUCCESS' or not before or not before.get('success'):
		usage = f'  |  累计消耗: ${used:.2f}' if tracks_usage else ''
		return f'{line} · 余额: ${quota:.2f}{usage}{reward_text}'
	return format_check_in_notification(
		{
			'name': name,
			'tracks_usage': tracks_usage,
			'before_quota': before['quota'],
			'before_used': before['used_quota'],
			'after_quota': quota,
			'after_used': used,
			'check_in_reward': reward,
			'usage_increase': used - before['used_quota'],
			'balance_change': quota - before['quota'],
		}
	)


async def main(*, poll: bool = False, force: bool = False):
	now = datetime.now(UTC)
	state_path = RUNTIME / 'daily.json'
	state = read_state(state_path)
	run_id = 0
	if poll:
		last_run_id = state.get('manual_run', 0)
		if repository := os.getenv('API_PERKS_GITHUB_REPO'):
			run_id = await asyncio.to_thread(latest_manual_run, repository, last_run_id, now)
		force = run_id > last_run_id
		if not force:
			run_id = 0
		# This keeps retries at :08/:38 even when the timer is also looking for manual requests.
		slot = (int(now.timestamp()) - 8 * 60) // (30 * 60)
		if not force and state.get('slot') == slot:
			sys.exit(0)
		state['slot'] = slot
	if run_id:
		state['manual_run'] = run_id

	stamp = now.astimezone(BJT)
	today = stamp.date().isoformat()
	if state.get('date') != today:
		state.update(date=today, accounts={}, notified='')
	daily = state['accounts']
	accounts = load_accounts_config()
	if not accounts:
		print('[FAILED] Unable to load account configuration')
		sys.exit(1)
	save_state(state_path, state)
	app_config = AppConfig.load_from_env()
	rows = []
	for index, account in enumerate(accounts):
		identity = account.api_user or account.email or account.get_display_name(index)
		key = hashlib.sha256(f'{account.provider}:{identity}'.encode()).hexdigest()
		previous = daily.get(key)
		if not force and previous and previous['status'] in ('SUCCESS', 'SKIP'):
			rows.append(previous)
			continue
		try:
			success, before, after = await check_in_account(account, index, app_config, today)
			status = 'SUCCESS' if success else 'SKIP' if success is None else 'FAIL'
			row = {'status': status, 'report': account_report(account, index, status, before, after)}
		except Exception as exc:
			row = {'status': 'FAIL', 'report': f'[FAIL] {account.get_display_name(index)} ({type(exc).__name__})'}
		rows.append(row)
		if not previous or previous['status'] != 'SUCCESS':
			daily[key] = row
			save_state(state_path, state)

	failed = sum(row['status'] == 'FAIL' for row in rows)
	skipped = sum(row['status'] == 'SKIP' for row in rows)
	total = len(rows)
	summary = f'Success: {total - failed - skipped}/{total}\nSkipped: {skipped}/{total}\nFailed: {failed}/{total}'
	report = '\n\n'.join([*(row['report'] for row in rows), summary])
	source = f'GitHub 手动测试 #{run_id}' if run_id else '手动测试' if force else '签到'
	print(f'API Perks {source} · {stamp:%Y-%m-%d %H:%M:%S} 北京时间\n{report}')
	fingerprint = hashlib.sha256(report.encode()).hexdigest()
	if (
		notify.telegram_bot_token
		and notify.telegram_chat_id
		and (force or (skipped != total and state['notified'] != fingerprint))
	):
		try:
			message = f'{stamp:%Y-%m-%d %H:%M:%S} 北京时间\n\n{report}'
			notify.send_telegram(f'API Perks {source}', escape(message))
			if not force:
				state['notified'] = fingerprint
				save_state(state_path, state)
			print('[Telegram] Message push successful')
		except Exception as exc:
			print(f'[Telegram] Message push failed ({type(exc).__name__})')
			sys.exit(1)
	sys.exit(int(failed > 0))


def run_main():
	parser = argparse.ArgumentParser(description='API Perks daily check-in')
	mode = parser.add_mutually_exclusive_group()
	mode.add_argument('--poll', action='store_true', help='Process scheduled slots and manual requests')
	mode.add_argument('--force', action='store_true', help='Test all configured accounts again')
	args = parser.parse_args()
	os.umask(0o077)
	try:
		RUNTIME.mkdir(exist_ok=True)
		with (RUNTIME / 'checkin.lock').open('a') as lock:
			try:
				fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
			except BlockingIOError:
				print('API Perks is already running')
				sys.exit(0 if args.poll else 1)
			asyncio.run(main(poll=args.poll, force=args.force))
	except (KeyboardInterrupt, OSError, ValueError) as exc:
		print(f'[FAILED] API Perks stopped ({type(exc).__name__})')
		sys.exit(1)


if __name__ == '__main__':
	run_main()
