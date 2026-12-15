"""Private baseline, deterministic scoring and review Console for Reddit votes."""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path

SOURCE = Path(__file__).with_suffix('.js').read_text()


def validate_spec(spec):
    if not isinstance(spec, dict) or spec.get('version') != 1 or not str(spec.get('task_id', '')):
        raise ValueError('Reddit vote spec requires version 1 and a task identity')
    targets = spec.get('targets')
    if not isinstance(targets, list):
        raise ValueError('Reddit vote targets must be a list')
    ids = []
    for target in targets:
        if not isinstance(target, dict) or not str(target.get('id', '')).isdigit():
            raise ValueError('Every Reddit vote target requires a numeric submission ID')
        if target.get('initial_choice') not in (-1, 0, 1) or target.get('final_choice') not in (-1, 0, 1):
            raise ValueError('Reddit vote choices must be -1, 0 or 1')
        path = target.get('path', '')
        if path and (not isinstance(path, str) or not path.startswith('/f/')):
            raise ValueError('Reddit target path must be a relative forum path')
        ids.append(str(target['id']))
    if len(ids) != len(set(ids)):
        raise ValueError('Duplicate Reddit vote target ID')
    if spec.get('require_target_set_exact') and not spec.get('target_author'):
        raise ValueError('Exact discovered target sets require target_author')
    ranking = spec.get('ranking_baseline')
    if ranking is not None:
        if not isinstance(ranking, dict) or not str(ranking.get('url', '')).startswith('/f/'):
            raise ValueError('Ranking baseline requires a relative forum URL')
        if [str(value) for value in ranking.get('expected_top_ids', [])] != ids:
            raise ValueError('Ranking IDs must equal the ordered vote target IDs')
    if not targets and not spec.get('require_no_vote_changes'):
        raise ValueError('An empty target set must explicitly forbid vote changes')


def evaluation(spec, baseline=None):
    validate_spec(spec)
    payload = json.dumps(dict(spec=spec, baseline=baseline), ensure_ascii=True, separators=(',', ':'))
    locator = ('lambda:() => (async () => {\n' + SOURCE + '\nconst input=' + payload +
               ';return (await redditVoteState(input.spec,input.baseline,"check",[])).status;\n})()')
    return dict(
        eval_types=['program_html'], reference_answers=None, reference_url='',
        program_html=[dict(url='last', locator=locator, required_contents={'exact_match': 'PASS'})],
        string_note='', url_note='EXACT',
        stablewebarena_reddit_vote_set=copy.deepcopy(spec),
        stablewebarena_reddit_vote_baseline=copy.deepcopy(baseline),
    )


async def inspect_async(page, spec, baseline=None, action='check', trace=None):
    validate_spec(spec)
    return await page.evaluate(
        '(input)=>{\n' + SOURCE + '\nreturn redditVoteState(input.spec,input.baseline,input.action,input.trace);}',
        dict(spec=spec, baseline=baseline, action=action, trace=trace or []),
    )


async def seed_initial_choices_async(page, spec):
    """Create and normalize starting states before baseline capture.

    The benchmark image contains some stale aggregate vote counters.  Postmill
    recomputes the counter on the first vote, which otherwise makes a valid
    neutral-to-upvote action look like a score jump unrelated to the choice.
    Every target therefore makes one round trip through another choice and
    returns to the declared initial choice before the evaluator captures its
    private baseline.  This happens before the policy handoff and trace listener.
    """
    validate_spec(spec)
    for target in spec['targets']:
        desired = int(target['initial_choice'])
        path = target.get('path') or f"/f/{spec.get('target_forum', '')}/{target['id']}"
        await page.goto(new_url(page.url, path), wait_until='load')
        selector = (f'article.submission form[data-vote-route-value="submission_vote"]'
                    f'[data-vote-id-value="{target["id"]}"]')
        form = page.locator(selector)
        if await form.count() != 1:
            raise RuntimeError('Unable to seed Reddit vote target ' + str(target['id']))
        current = int(await form.get_attribute('data-vote-choice-value'))
        async def click(direction, expected):
            button = form.locator('button.vote__up' if direction == 1 else 'button.vote__down')
            await button.click()
            await page.wait_for_function(
                '(x)=>Number(document.querySelector(x.selector)?.dataset.voteChoiceValue)===x.choice',
                arg=dict(selector=selector, choice=expected),
            )
        if current != desired:
            if desired == 0:
                # A supposedly fresh neutral target is already dirty. Leave it
                # untouched so capture reports INITIAL_CHOICE_MISMATCH rather
                # than silently repairing evidence from a reused episode.
                continue
            else:
                await click(desired, desired)
        else:
            alternate = -1 if desired == 1 else 1
            await click(alternate, alternate)
            if desired == 0:
                await click(alternate, 0)  # selected direction -> neutral
            else:
                await click(desired, desired)


def new_url(current, path):
    from urllib.parse import urlsplit
    parsed = urlsplit(current)
    return f'{parsed.scheme}://{parsed.netloc}{path}'


def _save(task, result, output_path):
    spec = task['eval']['stablewebarena_reddit_vote_set']
    if str(task['task_id']) != str(spec['task_id']) or result.get('status') != 'BASELINE_CAPTURED':
        raise ValueError('Reddit vote preparation failed: ' + json.dumps(result, ensure_ascii=True))
    out = copy.deepcopy(task)
    out['eval']['stablewebarena_reddit_vote_baseline'] = copy.deepcopy(result['baseline'])
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as handle:
        json.dump(out, handle, ensure_ascii=False, indent=2)
    return out


async def prepare_task_async(page, task, output_path):
    spec = task['eval']['stablewebarena_reddit_vote_set']
    validate_spec(spec)
    await seed_initial_choices_async(page, spec)
    result = await inspect_async(page, spec, action='capture')
    return _save(task, result, output_path)


def console_source(task_id, config, digest):
    spec = config['stablewebarena_reddit_vote_set']
    validate_spec(spec)
    code = '// StableWebArena Reddit vote Console; eval SHA256: ' + digest + '\n(async()=>{\n' + SOURCE + '\n'
    code += 'const spec=' + json.dumps(spec, ensure_ascii=True) + ';\n'
    code += r'''
const key='StableWebArena.reddit.vote.'+spec.task_id+'.EVAL_DIGEST';
const action=prompt(spec.task_id+': enter prepare BEFORE the task, or check AFTER it.');
if(!['prepare','check'].includes(action))return {status:'CANCELLED'};
let baseline=null;
if(action==='prepare')localStorage.removeItem(key);
if(action==='check') {
  try { baseline=JSON.parse(localStorage.getItem(key)); }
  catch(error) { return {status:'NEEDS_SETUP',reason:String(error)}; }
  if(!baseline)return {status:'NEEDS_SETUP'};
}
const result=await redditVoteState(spec,baseline,action==='prepare'?'capture':'check',[]);
if(result.status==='BASELINE_CAPTURED')localStorage.setItem(key,JSON.stringify(result.baseline));
console.log(spec.task_id+': '+result.status,result);
return result;
})()'''.replace('EVAL_DIGEST', digest)
    instruction = ('操作前运行并输入 prepare，确认 BASELINE_CAPTURED；完成后再次运行并输入 check。'
                   '它同时核对当前账号投票方向和帖子总分相对基线的精确变化。Console 只供人工复核；'
                   '训练使用 evaluator-only 私有基线和 /sv/<id> 请求轨迹。')
    return code, instruction, digest


def submission_id_from_url(url):
    match = re.search(r'/f/[^/]+/(\d+)(?:/|$)', str(url))
    return match.group(1) if match else None
