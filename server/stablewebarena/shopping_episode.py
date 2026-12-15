"""Await trusted preparation before handing a Shopping episode to a policy.

This is runner-owned state, never a browser flag or part of the model prompt.
Create a fresh object after restoring/logging into each isolated episode.
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
from pathlib import Path
import uuid

from .shopping_evaluation_validation import require_exportable_shopping_task


BASELINE_KEYS = (
    'shopping_transaction', 'shopping_account_state', 'shopping_order_address',
)


class ShoppingPreparationError(RuntimeError):
    """Environment setup failed; discard the episode, not a policy reward."""


class ShoppingEpisodePreparation:
    """A one-episode barrier shared by reset, the rollout and the evaluator.

    wait_ready awaits the actual JS Promise and private config write. claim_for
    is the one-time handoff to the policy. For transactions, pass entry to run
    the existing cart/tab/checkout initializer; otherwise fixtures and start
    pages must already be ready. No method restores the website snapshot.
    """

    def __init__(self, page, task, output_path, *, isolated_site=False,
                 entry=None, timeout_s=120):
        if not isolated_site:
            raise ValueError('Preparation requires an isolated episode site/account')
        if (not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool)
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError('Preparation timeout must be finite and positive')
        keys = [key for key in BASELINE_KEYS if key in (task.get('eval') or {})]
        if task.get('sites') != ['shopping'] or len(keys) != 1:
            raise ValueError('Expected one Shopping baseline preparation method')
        if entry is not None and (keys[0] != 'shopping_transaction' or entry['task'] != task):
            raise ValueError('The transaction initializer entry must match this task')
        self.context = page.context
        self._page = page
        self._task = copy.deepcopy(task)
        self._entry = copy.deepcopy(entry)
        self._path = Path(output_path)
        self._key = keys[0]
        self._timeout_s = timeout_s
        self._lock = asyncio.Lock()
        self._prepared = None
        self._state = 'NEW'
        self._episode_id = uuid.uuid4().hex

    @property
    def state(self):
        return self._state

    async def _capture(self):
        if self._key == 'shopping_transaction':
            from .shopping_transactions import initialize_episode_async, prepare_task_async
            if self._entry is not None:
                return await initialize_episode_async(
                    self._page, self._entry, self._path, isolated_site=True)
        elif self._key == 'shopping_account_state':
            from .shopping_account_state import prepare_task_async
        else:
            from .shopping_order_address import prepare_task_async
        return await prepare_task_async(self._page, self._task, self._path)

    async def wait_ready(self):
        async with self._lock:
            if self._state == 'BASELINE_CAPTURED':
                return self._receipt()
            if self._state != 'NEW':
                raise ShoppingPreparationError('Cannot prepare episode in state ' + self._state)
            self._state = 'PREPARING'
            try:
                # The hook rejects every JS status except BASELINE_CAPTURED.
                # Include fixture setup and persistence in the same deadline.
                async with asyncio.timeout(self._timeout_s):
                    if self._path.exists():
                        raise FileExistsError('Use a new private path for every episode')
                    prepared = await self._capture()
                    require_exportable_shopping_task(prepared, evaluator_backend='stablewebarena')
                    if self._state != 'PREPARING':
                        raise ShoppingPreparationError('Episode was closed during preparation')
                    self._prepared = prepared
                    self._state = 'BASELINE_CAPTURED'
            except asyncio.CancelledError:
                self._state = 'CANCELLED'
                raise
            except Exception as error:
                self._state = 'FAILED'
                # Preserve only safe status/detail fields from browser-side
                # preparation results; never log account snapshots.
                diagnostic = type(error).__name__
                message = str(error)
                for prefix in ('Preparation failed: ', 'Shopping preparation failed: '):
                    if message.startswith(prefix):
                        try:
                            result = json.loads(message[len(prefix):])
                        except (TypeError, json.JSONDecodeError):
                            result = None
                        if isinstance(result, dict):
                            fields = [str(result.get(key, '')).strip()
                                      for key in ('status', 'detail') if result.get(key)]
                            if fields:
                                diagnostic += ': ' + ' | '.join(fields)
                        break
                if type(error).__name__ == 'TimeoutError' and message.strip():
                    diagnostic += ': ' + ' '.join(message.split())[:400]
                safe_runtime_prefixes = (
                    'Magento did not provide a valid form key',
                    'Native cart deletion failed',
                    'Cart reset failed',
                    'Cart reset exceeded the supported item count',
                    'Seed product URL does not match its declared SKU',
                )
                if isinstance(error, RuntimeError) and message.startswith(safe_runtime_prefixes):
                    diagnostic += ': ' + ' '.join(message.split())[:300]
                raise ShoppingPreparationError(
                    f'Shopping task {self._task["task_id"]} preparation failed '
                    f'({diagnostic}); discard/reset this episode'
                ) from error
            return self._receipt()

    def _receipt(self):
        return dict(status='BASELINE_CAPTURED', task_id=str(self._task['task_id']),
                    episode_id=self._episode_id)

    def claim_for(self, task, context):
        """Allow exactly one rollout, tied to this task and browser context."""
        if self._state != 'BASELINE_CAPTURED':
            raise ShoppingPreparationError('Policy handoff requires BASELINE_CAPTURED')
        if task != self._task or context is not self.context:
            raise ShoppingPreparationError('Prepared task or browser context does not match')
        self._state = 'ACTIVE'

    @property
    def prepared_task(self):
        """Private evaluator input; never expose this config to the policy."""
        if self._state not in ('BASELINE_CAPTURED', 'ACTIVE'):
            raise ShoppingPreparationError('No ready evaluator configuration')
        return copy.deepcopy(self._prepared)

    def close(self):
        self._state = 'CLOSED'
        self._prepared = None
