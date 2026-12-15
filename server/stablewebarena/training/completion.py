"""Non-destructive completion checks shared by episode APIs and rollout hosts.

The evaluator callback must use the same private baselines and guards as final
scoring. A failed check is NOT a terminal zero reward. Exceptions propagate to
infrastructure retry/discard. Gold and intermediate check results stay private.
"""
from dataclasses import dataclass
import math

from .evaluation import EnvironmentFailure


def completion_mode(task):
    evaluation = task.get('eval') or {}
    kinds = set(evaluation.get('eval_types', []))
    if kinds & {'string_match', 'structured_match'}:
        return 'answer_required'
    if not kinds or kinds - {'url_match', 'program_html'}:
        return 'deferred_evaluator'
    if 'program_html' in kinds:
        targets = evaluation.get('program_html', [])
        # Legacy preparatory JS may click/submit. Never replay that every step.
        if not targets or any(target.get('prep_actions') for target in targets):
            return 'deferred_evaluator'
        if any('fuzzy_match' in target.get('required_contents', {}) for target in targets):
            return 'deferred_semantic'
    if any(key in evaluation for key in (
        'stablewebarena_reddit_vote_set', 'shopping_transaction', 'shopping_account_state',
        'shopping_order_address', 'shopping_refund_draft', 'shopping_contact_draft',
        'report_draft_guard', 'page_builder_workflow',
    )):
        return 'guarded_state'
    if task.get('require_reset'):
        return 'persistent_state'
    return 'page_state'


@dataclass
class CompletionProbe:
    enabled: bool = True
    reward: float | None = None

    async def after_action(self, task, evaluate, *, action_valid=True):
        mode = completion_mode(task)
        result = {'mode': mode, 'checked': False, 'complete': False}
        if not self.enabled or not action_valid or mode.startswith(('answer_', 'deferred_')):
            return result
        if self.reward is not None:
            raise EnvironmentFailure('Task already completed; finalize before another action')
        try:
            reward = float(await evaluate())
        except EnvironmentFailure:
            raise
        except Exception as exc:
            raise EnvironmentFailure('Completion evaluator failed; retry the episode') from exc
        if not math.isfinite(reward) or not 0 <= reward <= 1:
            raise EnvironmentFailure('Completion evaluator returned invalid reward')
        result['checked'] = True
        # Partial credit is not full task completion.
        if reward == 1.0:
            self.reward = reward
            result.update(complete=True, reward=reward)
        return result

    async def finalize(self, evaluate):
        # Nothing can run between a successful probe and finalization. Retain
        # the exact checked state instead of re-running guards or navigation.
        return self.reward if self.reward is not None else await evaluate()


class CompletionAwareEpisode:
    async def _after_action_observation(self):
        result = await self._observation()
        completion = await self._completion.after_action(self._prepared, self._score)
        result.update(done=completion['complete'], completion=completion)
        if completion['complete']:
            result['reward'] = completion['reward']
        return result
