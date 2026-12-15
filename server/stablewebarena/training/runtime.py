"""Framework-independent Shopping episode lifecycle for Slime and verl."""
from __future__ import annotations
import asyncio
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import uuid
from .evaluation import EnvironmentFailure, evaluate
from .completion import CompletionProbe, CompletionAwareEpisode
from .origins import bind_task, bind_url
from stablewebarena.shopping_episode import BASELINE_KEYS, ShoppingEpisodePreparation
from stablewebarena.shopping_transactions import _open_start_pages_async, _write_episode_task
from stablewebarena.shopping_refund_drafts import AsyncDraftSubmissionGuard
from stablewebarena.reddit_episode import (
    REDDIT_MUTATION_KEYS,
    RedditSnapshotEpisodePreparation,
    RedditVoteEpisodePreparation,
)
from .reddit_origins import bind_reddit_task


class Catalog:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.manifest = json.loads((self.directory / 'training_manifest.json').read_text())
        self.by_workload = {e['workload_id']: k for k, e in self.manifest['tasks'].items()}

    def load(self, identity, *, capabilities=()):
        key = self.by_workload.get(identity, identity)
        entry = copy.deepcopy(self.manifest['tasks'][key])
        if entry['blocked_reasons']: raise EnvironmentFailure('Blocked task: ' + ', '.join(entry['blocked_reasons']))
        missing = set(entry['required_capabilities']) - set(capabilities)
        if missing: raise EnvironmentFailure('Missing runtime capabilities: ' + ', '.join(sorted(missing)))
        path = (self.directory / entry['config_file']).resolve()
        if not path.is_relative_to(self.directory): raise EnvironmentFailure('Task path escapes the catalog')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry['sha256']: raise EnvironmentFailure('Task integrity check failed')
        return entry, json.loads(data)


class ShoppingEpisode(CompletionAwareEpisode):
    """One independent rollout. Never reuse an instance for a second episode.

    observer(page) and executor(page, action) are async host callbacks. The
    executor may return another Page from the same context after a tab switch.
    The host's model receives only reset/step's public observation, never this
    object, task config, setup fixtures, baseline or evaluator output details.
    """
    PLATFORM = 'shopping'
    RUNTIME_CAPABILITIES = ()

    def __init__(self, catalog, identity, backend, *, private_dir, observer, executor,
                 semantic_judge=None, setup_timeout_s=180, action_timeout_s=60, evaluation_timeout_s=180, check_task_completion=True):
        capabilities = list(self.RUNTIME_CAPABILITIES) + (['semantic_judge'] if semantic_judge else [])
        self.entry, self._template = catalog.load(identity, capabilities=capabilities)
        if self.entry['platform'] != self.PLATFORM: raise EnvironmentFailure('Episode runtime does not support this task platform')
        self.backend, self.observer, self.executor = backend, observer, executor
        self.semantic_judge = semantic_judge
        self.setup_timeout_s, self.action_timeout_s, self.evaluation_timeout_s = setup_timeout_s, action_timeout_s, evaluation_timeout_s
        for value in (setup_timeout_s, action_timeout_s, evaluation_timeout_s):
            if not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value) or value <= 0:
                raise ValueError('Episode timeouts must be finite and positive')
        self.episode_id = uuid.uuid4().hex
        self.private_dir = Path(private_dir) / self.episode_id
        self.private_dir.mkdir(parents=True, mode=0o700)
        os.chmod(self.private_dir, 0o700)
        self._manager = self._lease = self._guard = self._gate = self._prepared = self._task = None
        self._state = 'NEW'
        self._completion = CompletionProbe(enabled=check_task_completion)
        self._operation = asyncio.Lock()

    @property
    def state(self): return self._state

    async def _observation(self):
        return dict(task_id=self.entry['display_task_id'], workload_id=self.entry['workload_id'],
                    episode_id=self.episode_id, intent=self._template['intent'],
                    observation=await self.observer(self._page))

    async def reset(self):
        async with self._operation:
            if self._state != 'NEW': raise EnvironmentFailure('Episode reset may run exactly once')
            self._state = 'PREPARING'
            try:
                self._manager = self.backend.acquire()
                self._lease = await self._manager.__aenter__()
                async with asyncio.timeout(self.setup_timeout_s):
                    self._page = self._lease.page
                    self._task = bind_task(self._template, self._lease.origin)
                    setup = self.entry['setup']
                    if setup.get('viewport_size'): await self._page.set_viewport_size(setup['viewport_size'])
                    if setup['submission_guard_required']:
                        self._guard = await AsyncDraftSubmissionGuard(self._lease.context, self._lease.origin).install()
                    output = self.private_dir / 'prepared_task.json'
                    transaction = self._task['eval'].get('shopping_transaction')
                    if not transaction:
                        await _open_start_pages_async(self._page, self._task['start_url'])
                        if setup['expand_review_form']:
                            form = self._page.locator('#review-form')
                            if not await form.is_visible():
                                await self._page.locator('a[href="#reviews"]').first.click()
                            await form.wait_for(state='visible', timeout=30000)
                            # Magento can prefill the authenticated nickname.
                            if await form.locator('#summary_field').input_value() or await form.locator('#review_field').input_value():
                                raise EnvironmentFailure('Review title/body must start blank')
                        if setup.get('initial_menu_state') == 'collapsed':
                            await self._page.mouse.move(0, 0)
                    if any(key in self._task['eval'] for key in BASELINE_KEYS):
                        initializer = None
                        if transaction:
                            seed = copy.deepcopy(setup['seed_products'])
                            for product in seed: product['url'] = bind_url(product['url'], self._lease.origin)
                            initializer = dict(task=self._task, seed=seed, initial_checkout_step=setup['initial_checkout_step'])
                        self._gate = ShoppingEpisodePreparation(self._page, self._task, output,
                            isolated_site=True, entry=initializer, timeout_s=self.setup_timeout_s)
                        receipt = await self._gate.wait_ready()
                        if receipt['status'] != 'BASELINE_CAPTURED': raise EnvironmentFailure('Baseline is not ready')
                        self._prepared = self._gate.prepared_task
                        self._gate.claim_for(self._task, self._lease.context)
                    else:
                        self._prepared = _write_episode_task(self._task, output)
                    if self._state != 'PREPARING' or self._lease is None:
                        raise EnvironmentFailure('Episode was closed during preparation')
                    self._state = 'ACTIVE'
                    # This is intentionally the FIRST policy observation.
                    return await self._observation()
            except BaseException:
                self._state = 'FAILED'
                await self.close()
                raise

    async def step(self, action):
        async with self._operation:
            if self._state != 'ACTIVE': raise EnvironmentFailure('Actions require completed preparation')
            if self._completion.reward is not None: raise EnvironmentFailure('Task completed; call finish')
            try:
                async with asyncio.timeout(self.action_timeout_s):
                    selected_page = await self.executor(self._page, action)
                    if selected_page is not None:
                        if selected_page.context is not self._lease.context: raise EnvironmentFailure('Cross-episode tab switch')
                        self._page = selected_page
                    return await self._after_action_observation()
            except BaseException:
                self._state = 'FAILED'
                await self.close()
                raise

    async def _score(self, answer=''):
        return await evaluate(self._page, self._prepared, answer=answer,
                              guard=getattr(self, '_guard', None), semantic_judge=self.semantic_judge,
                              vote_trace=self._gate.trace if getattr(self, '_vote_task', False) else None)

    async def finish(self, answer=''):
        async with self._operation:
            if self._state != 'ACTIVE': raise EnvironmentFailure('Scoring requires an active prepared episode')
            self._state = 'SCORING'
            try:
                async with asyncio.timeout(self.evaluation_timeout_s):
                    reward = await self._completion.finalize(lambda: self._score(answer))
                self._state = 'FINISHED'
                return dict(status='PASS' if reward else 'FAIL', reward=reward, episode_id=self.episode_id,
                            task_id=self.entry['display_task_id'], workload_id=self.entry['workload_id'])
            except BaseException:
                self._state = 'FAILED'
                raise
            finally:
                await self.close()

    async def close(self):
        """Idempotent cleanup; private baselines remain under the runner's 0700 dir."""
        try:
            if self._guard and self._guard.installed: await self._guard.close()
        finally:
            if self._gate: self._gate.close()
            try:
                if self._lease:
                    self._lease = None
                    await self._manager.__aexit__(None, None, None)
            finally:
                self._prepared = None
                if self._state not in ('FINISHED', 'FAILED'): self._state = 'CLOSED'

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): await self.close()


class RedditEpisode(CompletionAwareEpisode):
    """Independent Reddit rollout with private setup before policy handoff."""
    PLATFORM = 'reddit'

    def __init__(self, catalog, identity, backend, *, private_dir, observer, executor,
                 semantic_judge=None, setup_timeout_s=180, action_timeout_s=60,
                 evaluation_timeout_s=180, check_task_completion=True):
        capabilities = [
            'reddit_runtime_v1', 'reddit_vote_delta_v1',
            'reddit_snapshot_postcondition_v1',
            'reddit_submission_postcondition_v1', 'reddit_comment_postcondition_v1',
            'reddit_func_url_v1',
        ] + (['semantic_judge'] if semantic_judge else [])
        self.entry, self._template = catalog.load(identity, capabilities=capabilities)
        if self.entry['platform'] != self.PLATFORM:
            raise EnvironmentFailure('Reddit runtime does not support this task platform')
        evaluation = self._template.get('eval', {})
        self._vote_task = 'stablewebarena_reddit_vote_set' in evaluation
        self._mutation_task = bool(self._template.get('require_reset')) and not self._vote_task
        self.backend, self.observer, self.executor = backend, observer, executor
        self.semantic_judge = semantic_judge
        self.setup_timeout_s, self.action_timeout_s = setup_timeout_s, action_timeout_s
        self.evaluation_timeout_s = evaluation_timeout_s
        for value in (setup_timeout_s, action_timeout_s, evaluation_timeout_s):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError('Episode timeouts must be finite and positive')
        self.episode_id = uuid.uuid4().hex
        self.private_dir = Path(private_dir) / self.episode_id
        self.private_dir.mkdir(parents=True, mode=0o700)
        os.chmod(self.private_dir, 0o700)
        self._manager = self._lease = self._gate = self._prepared = self._task = None
        self._state = 'NEW'
        self._completion = CompletionProbe(enabled=check_task_completion)
        self._operation = asyncio.Lock()

    @property
    def state(self): return self._state

    async def _observation(self):
        return dict(task_id=self.entry['display_task_id'], workload_id=self.entry['workload_id'],
                    episode_id=self.episode_id, intent=self._template['intent'],
                    observation=await self.observer(self._page))

    async def reset(self):
        async with self._operation:
            if self._state != 'NEW': raise EnvironmentFailure('Episode reset may run exactly once')
            self._state = 'PREPARING'
            try:
                self._manager = self.backend.acquire()
                self._lease = await self._manager.__aenter__()
                async with asyncio.timeout(self.setup_timeout_s):
                    self._page = self._lease.page
                    self._task = bind_reddit_task(self._template, self._lease.origin)
                    output = self.private_dir / 'prepared_task.json'
                    if self._vote_task:
                        self._gate = RedditVoteEpisodePreparation(
                            self._page, self._task, output, isolated_site=True,
                            timeout_s=self.setup_timeout_s)
                        receipt = await self._gate.wait_ready()
                        if receipt['status'] != 'BASELINE_CAPTURED':
                            raise EnvironmentFailure('Reddit vote baseline is not ready')
                        self._prepared = self._gate.prepared_task
                        # Setup may visit target pages to seed a requested downvote.
                        await _open_start_pages_async(self._page, self._task['start_url'])
                        self._gate.claim_for(self._task, self._lease.context)
                    elif self._mutation_task:
                        await _open_start_pages_async(self._page, self._task['start_url'])
                        self._gate = RedditSnapshotEpisodePreparation(
                            self._page, self._task, output, isolated_site=True)
                        receipt = await self._gate.wait_ready()
                        if receipt['status'] != 'BASELINE_CAPTURED':
                            raise EnvironmentFailure('Reddit mutation baseline is not ready')
                        self._prepared = self._gate.prepared_task
                        self._gate.claim_for(self._task, self._lease.context)
                    else:
                        await _open_start_pages_async(self._page, self._task['start_url'])
                        self._prepared = _write_episode_task(self._task, output)
                    if self._state != 'PREPARING' or self._lease is None:
                        raise EnvironmentFailure('Episode was closed during preparation')
                    self._state = 'ACTIVE'
                    return await self._observation()
            except BaseException:
                self._state = 'FAILED'
                await self.close()
                raise

    async def step(self, action):
        async with self._operation:
            if self._state != 'ACTIVE': raise EnvironmentFailure('Actions require completed preparation')
            if self._completion.reward is not None: raise EnvironmentFailure('Task completed; call finish')
            try:
                async with asyncio.timeout(self.action_timeout_s):
                    selected_page = await self.executor(self._page, action)
                    if selected_page is not None:
                        if selected_page.context is not self._lease.context:
                            raise EnvironmentFailure('Cross-episode tab switch')
                        self._page = selected_page
                    if self._gate:
                        await self._gate.record_step(self._page)
                    return await self._after_action_observation()
            except BaseException:
                self._state = 'FAILED'
                await self.close()
                raise

    async def _score(self, answer=''):
        return await evaluate(self._page, self._prepared, answer=answer,
                              guard=getattr(self, '_guard', None), semantic_judge=self.semantic_judge,
                              vote_trace=self._gate.trace if getattr(self, '_vote_task', False) else None)

    async def finish(self, answer=''):
        async with self._operation:
            if self._state != 'ACTIVE': raise EnvironmentFailure('Scoring requires an active prepared episode')
            self._state = 'SCORING'
            try:
                async with asyncio.timeout(self.evaluation_timeout_s):
                    reward = await self._completion.finalize(lambda: self._score(answer))
                self._state = 'FINISHED'
                return dict(status='PASS' if reward else 'FAIL', reward=reward,
                            episode_id=self.episode_id, task_id=self.entry['display_task_id'],
                            workload_id=self.entry['workload_id'])
            except BaseException:
                self._state = 'FAILED'
                raise
            finally:
                await self.close()

    async def close(self):
        try:
            if self._gate: self._gate.close()
        finally:
            try:
                if self._lease:
                    self._lease = None
                    await self._manager.__aexit__(None, None, None)
            finally:
                self._prepared = None
                if self._state not in ('FINISHED', 'FAILED'): self._state = 'CLOSED'

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): await self.close()
