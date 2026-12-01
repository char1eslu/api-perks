"""Recognize the owner's successful manual workflow runs on a public repository."""

from datetime import UTC, datetime, timedelta

import httpx


def latest_manual_run(repository: str, previous_id: int, now: datetime) -> int:
	owner = repository.split('/', 1)[0].casefold()
	try:
		response = httpx.get(
			f'https://api.github.com/repos/{repository}/actions/workflows/checkin.yml/runs',
			params={'event': 'workflow_dispatch', 'branch': 'main', 'status': 'success', 'per_page': 10},
			headers={'Accept': 'application/vnd.github+json'},
			timeout=8,
		)
		response.raise_for_status()
		return max(
			(
				run['id']
				for run in response.json()['workflow_runs']
				if run['id'] > previous_id
				and run['event'] == 'workflow_dispatch'
				and run['head_branch'] == 'main'
				and run['conclusion'] == 'success'
				and run['head_repository']['full_name'].casefold() == repository.casefold()
				and run['actor']['login'].casefold() == owner
				and run['triggering_actor']['login'].casefold() == owner
				and now.astimezone(UTC) - timedelta(hours=1) < datetime.fromisoformat(run['created_at']) <= now
			),
			default=previous_id,
		)
	except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError) as exc:
		print(f'[WARN] Cannot read manual requests from GitHub ({type(exc).__name__})')
		return previous_id
