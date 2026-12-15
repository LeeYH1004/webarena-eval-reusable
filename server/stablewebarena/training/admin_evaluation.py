"""Async Admin evaluation. Exceptions discard the episode; they are never rewards."""
import copy
import json
import re
from urllib.parse import urlsplit
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from .admin_answers import score_answer
from .evaluation import EnvironmentFailure, compare
from .origins import validate_origin

READY_JS = Path(__file__).with_name('admin_ready.js').read_text()

def bind_admin(task, origin):
    origin = validate_origin(origin)
    out = copy.deepcopy(task)
    out.pop('console_check', None)
    bind = lambda s: s.replace('http://localhost:8083',origin).replace('http://127.0.0.1:8083',origin)
    out['start_url'] = bind(out['start_url'])
    u = urlsplit(origin)
    host = '['+u.hostname+']' if ':' in u.hostname else u.hostname
    port = '' if u.port is None or (u.scheme,u.port) in [('http',80),('https',443)] else str(u.port)
    for check in out['eval'].get('program_html',[]):
        check['url'] = bind(check['url']);source = bind(check['locator'])
        source = re.sub(r"(['\"])(?:localhost|127\.0\.0\.1)\1",lambda _:json.dumps(host),source)
        source = re.sub(r"(\bport\s*(?:===|!==|==|!=)\s*)(['\"])8083\2",lambda m:m[1]+json.dumps(port),source)
        source = re.sub(r"(\bprotocol\s*(?:===|!==|==|!=)\s*)(['\"])http:\2",lambda m:m[1]+json.dumps(u.scheme+':'),source)
        check['locator'] = source
    for key in ('report_draft_guard','page_builder_workflow'):
        if out['eval'].get(key):out['eval'][key]['origin'] = origin
    return out

async def wait_ready(page, fixed_url=None, *, allow_missing=False):
    try:
        handle = await page.wait_for_function(READY_JS,arg={'fixed':fixed_url},timeout=60000)
    except (TimeoutError, PlaywrightTimeoutError):
        # A policy-selected last page that never becomes evaluator-ready is a
        # failed action, not broken infrastructure. Fixed evaluator-owned
        # inspection pages still surface the timeout so the episode retries.
        if allow_missing:return False
        raise
    try: result = await handle.json_value()
    finally: await handle.dispose()
    # A policy-selected missing page cannot satisfy a last-page postcondition.
    # A missing evaluator-owned target (or a server/auth failure) is different.
    if allow_missing and result.get('error') in {'HTTP_404','PAGE_ERROR'}:return False
    if result.get('error'):raise EnvironmentFailure('Admin evaluator page unavailable: '+result['error'])
    return True

async def evaluate_admin(page, task, *, answer='', semantic_judge=None, report_guard=None, page_builder_guard=None):
    prepared = task.get('_private_preparation')
    if prepared and datetime.now(ZoneInfo(prepared['timezone'])).strftime('%Y-%m-%d')!=prepared['save_date']:
        raise EnvironmentFailure('Episode crossed save-date boundary; restore and retry')
    ev = task['eval']
    kinds = ev.get('eval_types',[])
    if not kinds or set(kinds)-{'structured_match','string_match','program_html'}: raise EnvironmentFailure('Unsupported Admin evaluator')
    for key,guard in [('report_draft_guard',report_guard),('page_builder_workflow',page_builder_guard)]:
        if ev.get(key):
            if guard is None:raise EnvironmentFailure('Missing trusted '+key)
            if not await guard.check(page,ev[key]):return 0.0
    if 'structured_match' in kinds and score_answer(answer,ev['reference_answers'])!=1.0:return 0.0
    if 'string_match' in kinds:
        if not await compare(answer,ev['reference_answers'],text=True,semantic_judge=semantic_judge,intent=task['intent'],note=ev.get('string_note','')):return 0.0
    if 'program_html' in kinds:
        for target in ev['program_html']:
            if target.get('prep_actions') or not target['locator'].startswith('lambda:'):raise EnvironmentFailure('Unsupported Admin locator')
            if set(target['required_contents'])!={'exact_match'}:raise EnvironmentFailure('Unsupported Admin HTML comparison')
            fixed = target['url']!='last'
            inspection = await page.context.new_page() if fixed else page
            try:
                if fixed:
                    response = await inspection.goto(target['url'],wait_until='load')
                    if response is not None and response.status>=400:raise EnvironmentFailure('Admin evaluator HTTP '+str(response.status))
                if not await wait_ready(inspection,target['url'] if fixed else None,allow_missing=not fixed):return 0.0
                actual = await inspection.evaluate(target['locator'][7:])
                if str(actual)!=str(target['required_contents']['exact_match']):return 0.0
            finally:
                if fixed:await inspection.close()
    return 1.0
