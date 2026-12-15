"""Reddit vote preparation barrier and private policy-action trace."""
from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit
import uuid

from .reddit_vote_state import inspect_async, prepare_task_async


REDDIT_MUTATION_KEYS = (
    'stablewebarena_reddit_submission',
    'stablewebarena_reddit_submission_edit',
    'stablewebarena_reddit_comment',
)


class RedditPreparationError(RuntimeError):
    """Discard/reset an episode whose private baseline could not be attested."""


class RedditSnapshotEpisodePreparation:
    """Private handoff barrier for non-vote Reddit mutation tasks.

    The browser slot has already attested a complete immutable snapshot restore.
    This barrier records the exact mutation contract and start state before the
    policy can observe or act. Final entity/content checks remain in program_html.
    """
    def __init__(self, page, task, output_path, *, isolated_site=False):
        if not isolated_site:
            raise ValueError('Reddit mutation preparation requires an isolated restored site')
        evaluation = task.get('eval') or {}
        present = [key for key in REDDIT_MUTATION_KEYS if key in evaluation]
        if task.get('sites') != ['reddit'] or not task.get('require_reset'):
            raise ValueError('Expected one state-changing Reddit task')
        self.context = page.context
        self._page = page
        self._task = copy.deepcopy(task)
        self._path = Path(output_path)
        self._baseline_path = self._path.with_name(self._path.stem + '_reddit_baseline.json')
        self._state = 'NEW'
        self._prepared = None
        self._keys = present
        self._episode_id = uuid.uuid4().hex

    @property
    def state(self):
        return self._state

    @staticmethod
    def _inspection_url(value, last_url):
        if value == "func:reddit_get_post_url('__last_url__')":
            parsed = urlsplit(last_url)
            parts = parsed.path.split('/')
            if len(parts) >= 4 and parts[1] == 'f' and parts[2] and parts[3]:
                return urlunsplit((parsed.scheme, parsed.netloc, f'/f/{parts[2]}/{parts[3]}/', '', ''))
            return last_url
        if value.startswith('func:'):
            raise RedditPreparationError('Unsupported Reddit baseline URL helper: ' + value)
        return value

    async def _capture_program_state(self):
        outcomes = []
        for index, target in enumerate(self._task['eval'].get('program_html', [])):
            inspection_page = self._page
            if target['url'] != 'last':
                inspection_page = await self.context.new_page()
            try:
                if inspection_page is not self._page:
                    url = self._inspection_url(target['url'], self._page.url)
                    await inspection_page.goto(url, wait_until='load')
                locator = target.get('locator', '')
                if not locator.strip():
                    actual = await inspection_page.content()
                elif locator.startswith('lambda:'):
                    actual = await inspection_page.evaluate(locator.removeprefix('lambda:'))
                elif locator.startswith(('document.', '[...document.')):
                    actual = await inspection_page.evaluate('() => ' + locator)
                else:
                    raise RedditPreparationError('Unsupported Reddit baseline locator')
                rules = target.get('required_contents') or {}
                satisfied = ('exact_match' in rules and str(actual).lower() == str(rules['exact_match']).lower())
                outcomes.append({'index': index, 'actual': actual, 'satisfied': satisfied})
            finally:
                if inspection_page is not self._page:
                    await inspection_page.close()
        if outcomes and all(item['satisfied'] for item in outcomes):
            raise RedditPreparationError('Reddit task is already satisfied in the restored snapshot')
        return outcomes

    async def wait_ready(self):
        if self._state == 'BASELINE_CAPTURED':
            return self._receipt()
        if self._state != 'NEW':
            raise RedditPreparationError('Cannot prepare episode in state ' + self._state)
        if self._path.exists() or self._baseline_path.exists():
            raise FileExistsError('Use a new private path for every episode')
        self._state = 'PREPARING'
        try:
            program_state = await self._capture_program_state()
            baseline = {
                'task_id': str(self._task['task_id']),
                'captured_before_policy': True,
                'snapshot_restore_attested': True,
                'page_url': self._page.url,
                'contracts': {key: copy.deepcopy(self._task['eval'][key]) for key in self._keys},
                'program_html': copy.deepcopy(self._task['eval'].get('program_html', [])),
                'program_state': program_state,
            }
            for path, value in ((self._baseline_path, baseline), (self._path, self._task)):
                data = json.dumps(value, ensure_ascii=True, indent=2) + '\n'
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as handle:
                    handle.write(data)
            self._prepared = copy.deepcopy(self._task)
            self._state = 'BASELINE_CAPTURED'
        except Exception as error:
            self._state = 'FAILED'
            raise RedditPreparationError('Reddit snapshot baseline capture failed; discard/reset this episode') from error
        return self._receipt()

    def _receipt(self):
        return {'status': 'BASELINE_CAPTURED', 'task_id': str(self._task['task_id']),
                'episode_id': self._episode_id}

    def claim_for(self, task, context):
        if self._state != 'BASELINE_CAPTURED':
            raise RedditPreparationError('Policy handoff requires BASELINE_CAPTURED')
        if task != self._task or context is not self.context:
            raise RedditPreparationError('Prepared task or browser context does not match')
        self._state = 'ACTIVE'

    async def record_step(self, page):
        if self._state != 'ACTIVE' or page.context is not self.context:
            raise RedditPreparationError('Mutation baseline belongs to another episode')

    @property
    def prepared_task(self):
        if self._state not in ('BASELINE_CAPTURED', 'ACTIVE'):
            raise RedditPreparationError('No ready evaluator configuration')
        return copy.deepcopy(self._prepared)

    def close(self):
        self._state = 'CLOSED'
        self._prepared = None


class RedditVoteEpisodePreparation:
    def __init__(self, page, task, output_path, *, isolated_site=False, timeout_s=120):
        if not isolated_site:
            raise ValueError('Reddit vote preparation requires an isolated restored site')
        if (not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool)
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError('Preparation timeout must be finite and positive')
        if task.get('sites') != ['reddit'] or 'stablewebarena_reddit_vote_set' not in (task.get('eval') or {}):
            raise ValueError('Expected one Reddit vote-state task')
        self.context = page.context
        self._page = page
        self._task = copy.deepcopy(task)
        self._path = Path(output_path)
        self._trace_path = self._path.with_name(self._path.stem + '_vote_trace.json')
        self._timeout_s = timeout_s
        self._lock = asyncio.Lock()
        self._prepared = None
        self._state = 'NEW'
        self._episode_id = uuid.uuid4().hex
        self._trace = []
        self._snapshots = []
        self._listener_installed = False

    @property
    def state(self):
        return self._state

    def _request_listener(self, request):
        if self._state != 'ACTIVE' or request.method.upper() != 'POST':
            return
        match = re.fullmatch(r'/sv/(\d+)(?:\.json)?', urlsplit(request.url).path)
        if not match:
            return
        post_data = request.post_data or ''
        fields = parse_qs(post_data, keep_blank_values=True)
        raw = (fields.get('choice') or [None])[0]
        if raw is None:
            multipart = re.search(r'name="choice"\r?\n\r?\n(-?\d+)', post_data)
            raw = multipart.group(1) if multipart else None
        try:
            choice = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            choice = None
        self._trace.append(dict(kind='submission_vote', id=match.group(1), choice=choice,
                                sequence=len(self._trace) + 1))

    async def wait_ready(self):
        async with self._lock:
            if self._state == 'BASELINE_CAPTURED':
                return self._receipt()
            if self._state != 'NEW':
                raise RedditPreparationError('Cannot prepare episode in state ' + self._state)
            self._state = 'PREPARING'
            try:
                async with asyncio.timeout(self._timeout_s):
                    if self._path.exists() or self._trace_path.exists():
                        raise FileExistsError('Use a new private path for every episode')
                    self._prepared = await prepare_task_async(self._page, self._task, self._path)
                    if self._state != 'PREPARING':
                        raise RedditPreparationError('Episode was closed during preparation')
                    self._state = 'BASELINE_CAPTURED'
            except asyncio.CancelledError:
                self._state = 'CANCELLED'
                raise
            except Exception as error:
                self._state = 'FAILED'
                raise RedditPreparationError(
                    f'Reddit task {self._task["task_id"]} preparation failed '
                    f'({type(error).__name__}); discard/reset this episode') from error
            return self._receipt()

    def _receipt(self):
        return dict(status='BASELINE_CAPTURED', task_id=str(self._task['task_id']),
                    episode_id=self._episode_id)

    def claim_for(self, task, context):
        if self._state != 'BASELINE_CAPTURED':
            raise RedditPreparationError('Policy handoff requires BASELINE_CAPTURED')
        if task != self._task or context is not self.context:
            raise RedditPreparationError('Prepared task or browser context does not match')
        self._state = 'ACTIVE'
        self.context.on('request', self._request_listener)
        self._listener_installed = True

    async def record_step(self, page):
        if self._state != 'ACTIVE' or page.context is not self.context:
            raise RedditPreparationError('Vote trace belongs to another episode or inactive policy')
        spec = self._prepared['eval']['stablewebarena_reddit_vote_set']
        observed = await inspect_async(page, spec, action='observe')
        if observed.get('status') != 'OBSERVED':
            raise RedditPreparationError('Unable to inspect Reddit vote state after policy action')
        self._snapshots.append(dict(step=len(self._snapshots) + 1, states=observed['states']))
        self._write_trace()

    def _write_trace(self):
        payload = dict(task_id=str(self._task['task_id']), requests=self._trace, snapshots=self._snapshots)
        data = json.dumps(payload, ensure_ascii=False, indent=2)
        if self._trace_path.exists():
            self._trace_path.write_text(data)
            os.chmod(self._trace_path, 0o600)
        else:
            with os.fdopen(os.open(self._trace_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as handle:
                handle.write(data)

    @property
    def prepared_task(self):
        if self._state not in ('BASELINE_CAPTURED', 'ACTIVE'):
            raise RedditPreparationError('No ready evaluator configuration')
        return copy.deepcopy(self._prepared)

    @property
    def trace(self):
        if self._state != 'ACTIVE':
            raise RedditPreparationError('Vote trace is available only to the active evaluator')
        return copy.deepcopy(self._trace)

    def close(self):
        if self._listener_installed:
            self.context.remove_listener('request', self._request_listener)
            self._listener_installed = False
        if self._trace or self._snapshots:
            self._write_trace()
        self._state = 'CLOSED'
        self._prepared = None
