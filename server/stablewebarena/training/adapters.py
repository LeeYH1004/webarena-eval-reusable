"""Small Slime/verl bridges; host code owns model tokens and action parsing.

Run this inside Slime's custom generation function or verl's AgentLoopBase.run.
Never reconstruct a Shopping reward after releasing its live browser lease.
"""
from .evaluation import EnvironmentFailure


async def rollout(episode, policy, *, max_steps=50):
    """policy(public_observation) -> {'action': ...} or {'answer': text}.

    A budget limit is not an environment failure: score the actual final state.
    Exceptions propagate so the host can discard/retry, not assign reward zero.
    """
    if max_steps < 1: raise ValueError('max_steps must be positive')
    async with episode:
        observation = await episode.reset()
        for _ in range(max_steps):
            decision = await policy(observation)
            if not isinstance(decision, dict) or set(decision) not in ({'action'}, {'answer'}):
                raise ValueError('Policy adapter must return exactly action or answer')
            if 'answer' in decision: return await episode.finish(str(decision['answer']))
            observation = await episode.step(decision['action'])
        return await episode.finish('')


def slime_reward(result):
    if result.get('status') not in ('PASS', 'FAIL'): raise EnvironmentFailure('No valid episode reward')
    return float(result['reward'])


def verl_reward(result):
    return {'score': slime_reward(result), 'stablewebarena_status': result['status']}
