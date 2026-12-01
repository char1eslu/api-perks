"""AgentRouter grants its daily check-in during normal account login."""

import httpx

from utils.config import AccountConfig, ProviderConfig


async def check_in_agentrouter(account: AccountConfig, provider: ProviderConfig):
	try:
		async with httpx.AsyncClient(base_url=provider.domain, timeout=25, follow_redirects=False) as client:
			response = await client.get('/api/status')
			response.raise_for_status()
			site = response.json()
			if site.get('success') is not True:
				raise ValueError('AgentRouter status unavailable')
			unit = site['data']['quota_per_unit']
			if type(unit) not in (int, float) or unit <= 0:
				raise ValueError('Invalid AgentRouter quota scale')

			response = await client.post(
				'/api/user/login', json={'username': account.email, 'password': account.password}
			)
			response.raise_for_status()
			payload = response.json()
			profile = payload.get('data')
			if (
				payload.get('success') is not True
				or not isinstance(profile, dict)
				or profile.get('checked_in') is not True
			):
				return False, None, {'success': False, 'error': 'AgentRouter login did not confirm check-in'}
			user_id = profile.get('id')
			if account.api_user and str(user_id) != str(account.api_user):
				return False, None, {'success': False, 'error': 'AgentRouter login returned a different account'}

			try:
				if not user_id:
					raise ValueError('Missing AgentRouter user ID')
				response = await client.get(provider.user_info_path, headers={provider.api_user_key: str(user_id)})
				response.raise_for_status()
				payload = response.json()
				if payload.get('success') is not True or str(payload['data']['id']) != str(user_id):
					raise ValueError('AgentRouter account could not be verified')
				quota = round(payload['data']['quota'] / unit, 2)
				used = round(payload['data']['used_quota'] / unit, 2)
				return True, None, {'success': True, 'quota': quota, 'used_quota': used}
			except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
				return (
					True,
					None,
					{'success': False, 'error': 'AgentRouter confirmed check-in, but balance is unavailable'},
				)
	except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
		return False, None, {'success': False, 'error': f'AgentRouter request failed ({type(exc).__name__})'}
