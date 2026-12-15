"""Trusted SQL preparation after a verified full original snapshot, before policy input."""
import copy
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from .evaluation import EnvironmentFailure

async def prepare_admin(task, ident, runtime, sql):
    expected=runtime['business_checksums']
    if not expected or any(not re.fullmatch(r'[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+',t) for t in expected):raise EnvironmentFailure('Invalid original snapshot checksums')
    rows=await sql('CHECKSUM TABLE '+','.join('.'.join('`'+s+'`' for s in t.split('.')) for t in expected)+' EXTENDED')
    actual={str(k):('NULL' if v is None else str(v)) for k,v in rows}
    if actual!=expected:raise EnvironmentFailure('Original Admin business snapshot mismatch')
    required=runtime['required_product_skus'].get(str(ident),[])
    if len(required)!=len({s.casefold() for s in required}) or any(not re.fullmatch(r'[A-Z0-9-]{1,64}',s) for s in required):raise EnvironmentFailure('Invalid required SKU allocation')
    if required:
        values=','.join("'"+s.lower()+"'" for s in required)
        if await sql('SELECT sku FROM catalog_product_entity WHERE LOWER(sku) IN ('+values+') LIMIT 1'):raise EnvironmentFailure('Required SKU already exists')
    fixture=runtime['fixtures'].get(str(ident))
    if fixture:
        await sql('START TRANSACTION')
        try:
            for x in fixture['changes']:
                if fixture['kind']=='review_status':
                    rows=await sql(f"SELECT status_id FROM review WHERE review_id={int(x['review_id'])} FOR UPDATE")
                    if [[int(v) for v in row] for row in rows]!=[[x['before']]]:raise EnvironmentFailure('Review fixture baseline mismatch')
                    await sql(f"UPDATE review SET status_id={int(x['after'])} WHERE review_id={int(x['review_id'])}")
                elif fixture['kind']=='order_state':
                    rows=await sql(f"SELECT state,status FROM sales_order WHERE entity_id={int(x['order_id'])} FOR UPDATE")
                    if [list(r) for r in rows]!=[[x['before_state'],x['status']]]:raise EnvironmentFailure('Order fixture baseline mismatch')
                    if x['after_state']!='new' or x['status']!='pending':raise EnvironmentFailure('Invalid fixture state')
                    await sql(f"UPDATE sales_order SET state='new' WHERE entity_id={int(x['order_id'])}")
                else:raise EnvironmentFailure('Unknown Admin fixture kind')
            await sql('COMMIT')
        except BaseException:
            await sql('ROLLBACK');raise
    out=copy.deepcopy(task)
    if '__EPISODE_SAVE_DATE__' in json.dumps(out['eval']):
        rows=await sql('SELECT rule_id FROM salesrule ORDER BY rule_id')
        if [int(x[0]) for x in rows]!=[1,2,3,4]:raise EnvironmentFailure('Original rule baseline mismatch')
        zones=await sql("SELECT value FROM core_config_data WHERE path='general/locale/timezone' AND scope='default'")
        if [list(x) for x in zones]!=[[runtime['timezone']]]:raise EnvironmentFailure('Magento timezone mismatch')
        day=datetime.now(ZoneInfo(runtime['timezone'])).strftime('%Y-%m-%d')
        for entry in out['eval']['program_html']:
            entry['locator']=entry['locator'].replace('__EPISODE_SAVE_DATE__',day)
        out['_private_preparation']={'save_date':day,'timezone':runtime['timezone']}
    return out
