"""Async private scoring. Infrastructure failures are not zero rewards."""
import importlib
import re
from urllib.parse import urlsplit, urlunsplit


class EnvironmentFailure(RuntimeError):
    """Discard/retry this episode; do not train on a fabricated reward."""


def reddit_get_post_url(url):
    """Canonicalize a Reddit discussion/comment URL for trusted inspection."""
    parsed = urlsplit(url)
    parts = parsed.path.split('/')
    if len(parts) < 4 or parts[1] != 'f' or not parts[2] or not parts[3]:
        return url
    return urlunsplit((parsed.scheme, parsed.netloc, f'/f/{parts[2]}/{parts[3]}/', '', ''))


def resolve_program_url(value, last_url):
    if value == "func:reddit_get_post_url('__last_url__')":
        return reddit_get_post_url(last_url)
    if value.startswith('func:'):
        raise EnvironmentFailure('Unsupported Python URL helper: ' + value)
    return value


def clean(text):
    text = str(text)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'": text = text[1:-1]
    return text.lower()


def includes(reference, prediction, exclude=False):
    from nltk import word_tokenize
    reference, prediction = clean(reference), clean(prediction)
    if len(word_tokenize(reference)) == 1:
        tokens = word_tokenize(prediction)
        if not exclude:
            tokens += [part for token in list(tokens) if '/' in token for part in token.split('/')]
        found = reference in tokens
    else:
        found = reference in prediction
    return not found if exclude else found


async def compare(actual, rules, *, text=False, semantic_judge=None, intent='', note=''):
    if actual is None: return False
    prediction = clean(actual) if text else str(actual)
    for kind, reference in rules.items():
        if kind == 'exact_match': passed = clean(prediction) == clean(reference)
        elif kind == 'must_include': passed = all(any(includes(v, prediction) for v in ref.split(' |OR| ')) for ref in reference)
        elif kind == 'must_exclude': passed = all(includes(ref, prediction, exclude=True) for ref in reference)
        elif kind == 'one_of': passed = any(clean(ref) in prediction for ref in reference)
        elif kind == 'fuzzy_match':
            if reference == 'N/A' and clean(prediction) == 'n/a': passed = True
            elif semantic_judge:
                passed = await semantic_judge(intent=intent, prediction=prediction, reference=reference, note=note)
                if type(passed) is not bool: raise EnvironmentFailure('Semantic judge must return a boolean')
            else: raise EnvironmentFailure('Semantic judge required; gold was not rewritten')
        else:
            raise EnvironmentFailure('Unsupported comparison rule: ' + kind)
        if not passed: return False
    return True


async def evaluate(page, task, *, answer='', guard=None, semantic_judge=None, vote_trace=None):
    if task.get('sites') == ['shopping']:
        from stablewebarena.shopping_evaluation_validation import require_exportable_shopping_task
        require_exportable_shopping_task(task, evaluator_backend='stablewebarena')
    config = task['eval']
    if config.get('shopping_refund_draft') or config.get('shopping_contact_draft'):
        if not guard or not guard.installed or guard.context is not page.context:
            raise EnvironmentFailure('Draft submission guard missing or belongs to another episode')
        if guard.attempts: return 0.0
    state_kinds = {
        'shopping_transaction': ('shoppingTransaction', 'shopping_episode_baseline'),
        'shopping_account_state': ('shoppingAccountState', 'shopping_account_baseline'),
        'shopping_order_address': ('shoppingOrderAddress', 'shopping_order_address_baseline'),
    }
    state_checked = False
    for key, (function, baseline_key) in state_kinds.items():
        if key not in config: continue
        module = importlib.import_module('stablewebarena.' + ('shopping_transactions' if key == 'shopping_transaction' else key))
        spec = config[key]
        source = module.source_for_spec(spec)
        result = await page.evaluate('(x)=>{\n' + source + '\nreturn ' + function + '(x.spec,x.baseline);}',
                                     {'spec': spec, 'baseline': config[baseline_key]})
        status = result.get('status')
        if status in ('FAIL', 'INVALID_ORIGIN', 'WRONG_ACCOUNT'): return 0.0
        if status != 'PASS': raise EnvironmentFailure('State evaluator unavailable: ' + str(status))
        state_checked = True
    if 'stablewebarena_reddit_vote_set' in config:
        from stablewebarena.reddit_vote_state import inspect_async
        if vote_trace is None:
            raise EnvironmentFailure('Reddit vote request trace missing')
        result = await inspect_async(
            page, config['stablewebarena_reddit_vote_set'],
            config.get('stablewebarena_reddit_vote_baseline'), action='check', trace=vote_trace)
        status = result.get('status')
        if status == 'FAIL': return 0.0
        if status != 'PASS': raise EnvironmentFailure('Reddit vote evaluator unavailable: ' + str(status))
        state_checked = True
    if 'string_match' in config['eval_types']:
        if not await compare(answer, config['reference_answers'], text=True, semantic_judge=semantic_judge,
                             intent=task['intent'], note=config.get('string_note', '')): return 0.0
    if 'url_match' in config['eval_types']:
        clean_url = lambda url: url.replace('localhost', '127.0.0.1').removesuffix('/')
        predicted = clean_url(page.url)
        expected = [clean_url(url) for url in config['reference_url'].split(' |OR| ')]
        if config.get('url_note') == 'GOLD in PRED': passed = any(url in predicted for url in expected)
        else: passed = predicted in expected
        if not passed: return 0.0
    if 'program_html' in config['eval_types'] and not state_checked:
        for target in config['program_html']:
            inspection_page = page
            if target['url'] != 'last':
                inspection_url = resolve_program_url(target['url'], page.url)
                inspection_page = await page.context.new_page()
            try:
                if inspection_page is not page: await inspection_page.goto(inspection_url, wait_until='load')
                for action in target.get('prep_actions', []): await inspection_page.evaluate('() => ' + action)
                locator = target['locator']
                if not locator.strip(): actual = await inspection_page.content()
                elif locator.startswith('lambda:'): actual = await inspection_page.evaluate(locator.removeprefix('lambda:'))
                elif locator.startswith(('document.', '[...document.')):
                    actual = await inspection_page.evaluate('() => ' + locator)
                else: raise EnvironmentFailure('Unsupported locator')
                if not await compare(actual, target['required_contents'], semantic_judge=semantic_judge, intent=task['intent']): return 0.0
            finally:
                if inspection_page is not page: await inspection_page.close()
    return 1.0
