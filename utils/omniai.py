"""OmniAI email login and daily check-in."""

from math import isfinite

import httpx

from utils.config import AccountConfig


def _data(response: httpx.Response) -> dict:
	response.raise_for_status()
	payload = response.json()
	data = payload.get('data') if isinstance(payload, dict) else None
	if not isinstance(data, dict) or payload.get('code') != 0:
		raise ValueError('Invalid OmniAI response')
	return data


def _amount(value: object) -> float:
	if isinstance(value, bool) or not isinstance(value, (int, float, str)):
		raise ValueError('Invalid credit amount')
	amount = float(value)
	if not isfinite(amount):
		raise ValueError('Invalid credit amount')
	return amount


async def check_in_omniai(
	account: AccountConfig, account_name: str, today: str
) -> tuple[bool, dict | None, dict | None]:
	before: dict | None = None

	def failure(message: str) -> tuple[bool, dict | None, dict]:
		print(f'[FAILED] {account_name}: {message}')
		return False, before, {'success': False, 'error': message}

	try:
		async with httpx.AsyncClient(base_url='https://sub.omniai.cc', timeout=30, follow_redirects=False) as client:

			async def read_balance() -> dict | None:
				try:
					profile = _data(await client.get('/api/v1/auth/me'))
					return {'success': True, 'quota': _amount(profile.get('balance')), 'used_quota': 0}
				except (httpx.HTTPError, ValueError, OverflowError):
					print(f'[WARN] {account_name}: OmniAI balance unavailable')
					return None

			login = _data(
				await client.post('/api/v1/auth/login', json={'email': account.email, 'password': account.password})
			)
			token = login.get('access_token')
			if not isinstance(token, str) or not token:
				return failure('OmniAI login did not return an access token')
			client.headers['Authorization'] = f'Bearer {token}'

			status = _data(await client.get('/api/checkin/status'))
			if status.get('period_key') != today or not isinstance(status.get('checked_in'), bool):
				return failure('OmniAI did not return a check-in status for today (Asia/Shanghai)')
			if status['checked_in']:
				print(f'[SUCCESS] {account_name}: Already checked in today (Asia/Shanghai)')
				before = await read_balance()
				return True, before, before
			if status.get('enabled') is not True or status.get('can_checkin') is not True:
				return failure('OmniAI check-in is currently unavailable')

			before = await read_balance()
			response = await client.post('/api/checkin')
			reward = 0.0 if response.status_code == 409 else _amount(_data(response).get('amount'))
			# A concurrent claim or a response near midnight must be confirmed for this date.
			confirmed = _data(await client.get('/api/checkin/status'))
			if confirmed.get('period_key') != today or confirmed.get('checked_in') is not True:
				return failure('OmniAI did not confirm the check-in for today (Asia/Shanghai)')
			if response.status_code == 409:
				print(f'[SUCCESS] {account_name}: Already checked in today (Asia/Shanghai)')
			else:
				print(f'[SUCCESS] {account_name}: Check-in confirmed (Asia/Shanghai). Reward: +${reward:.2f}')
			after = await read_balance() or {'success': True}
			return True, before, {**after, 'check_in_reward': reward}
	except httpx.HTTPStatusError as exc:
		return failure(f'OmniAI request failed (HTTP {exc.response.status_code})')
	except (httpx.HTTPError, ValueError, OverflowError) as exc:
		return failure(f'OmniAI request failed ({type(exc).__name__})')
