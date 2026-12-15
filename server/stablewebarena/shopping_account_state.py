"""Trusted per-episode preparation for wishlist, address and submitted reviews."""
import copy
import json
import os
from pathlib import Path
SOURCE=Path(__file__).with_suffix('.js').read_text()

def source_for_spec(spec):
    from .training.origins import bind_source
    return bind_source(SOURCE, spec)

def validate_spec(spec):
    if not spec.get('task_id') or not spec.get('account_email') or spec.get('kind') not in ('wishlist','address','review'):
        raise ValueError('Account-state task identity, account and supported kind are required')
    if spec['kind']=='wishlist' and (not spec.get('allowed_skus') or any(not isinstance(s,str) or not s for s in spec['allowed_skus'])):
        raise ValueError('Wishlist requires verified eligible SKUs')
    if spec['kind']=='address':
        if not spec.get('targets') or set(spec['targets'])-{'billing','shipping'}:raise ValueError('Invalid address roles')
        for value in spec['targets'].values():
            if set(value)!={'street','city','region','postcode','country_id'} or any(not isinstance(v,str) or not v for v in value.values()):raise ValueError('Complete address fields required')
    if spec['kind']=='review':
        r=spec.get('review',{})
        if not spec.get('sku') or r.get('stars') not in range(1,6) or any(not r.get(k) for k in ('nickname','title','detail')):raise ValueError('Exact review fields and valid stars required')

def evaluation(spec,baseline=None):
    validate_spec(spec)
    payload=json.dumps(dict(spec=spec,baseline=baseline),ensure_ascii=True,separators=(',',':'))
    locator='lambda:() => (async () => {\n'+source_for_spec(spec)+'\nconst input='+payload+';return (await shoppingAccountState(input.spec,input.baseline)).status;\n})()'
    return dict(eval_types=['program_html'],reference_answers=None,reference_url='',program_html=[dict(url='last',locator=locator,required_contents={'exact_match':'PASS'})],
        string_note='',url_note='EXACT',shopping_account_state=copy.deepcopy(spec),shopping_account_baseline=copy.deepcopy(baseline))

def inspect(page,spec,baseline=None,action='check'):
    validate_spec(spec)
    return page.evaluate('(input)=>{\n'+source_for_spec(spec)+'\nreturn shoppingAccountState(input.spec,input.baseline,input.action);}',dict(spec=spec,baseline=baseline,action=action))

def _save(task,result,output_path):
    spec=task['eval']['shopping_account_state']
    if str(task['task_id'])!=spec['task_id'] or result['status']!='BASELINE_CAPTURED':raise ValueError('Preparation failed: '+json.dumps(result))
    out=copy.deepcopy(task);out['eval']=evaluation(spec,result['baseline']);p=Path(output_path);p.parent.mkdir(parents=True,exist_ok=True)
    with os.fdopen(os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:
        json.dump(out,f,ensure_ascii=False,indent=2)
    return out

def prepare_task(page,task,output_path):
    return _save(task,inspect(page,task['eval']['shopping_account_state'],action='capture'),output_path)

async def prepare_task_async(page,task,output_path):
    spec=task['eval']['shopping_account_state'];validate_spec(spec)
    result=await page.evaluate('(spec)=>{\n'+source_for_spec(spec)+'\nreturn shoppingAccountState(spec,null,"capture");}',spec)
    return _save(task,result,output_path)

async def evaluate_task_async(page,task):
    from .shopping_evaluation_validation import require_exportable_shopping_task
    require_exportable_shopping_task(task)
    if not task['eval'].get('shopping_account_state'):raise ValueError('Wrong evaluator kind')
    return float(await page.evaluate(task['eval']['program_html'][0]['locator'].removeprefix('lambda:'))=='PASS')

def console_source(task_id,config,digest):
    spec=config['shopping_account_state']
    if config.get('shopping_account_baseline') is not None:
        payload=json.dumps(dict(spec=spec,baseline=config['shopping_account_baseline']),ensure_ascii=True)
        code='// StableWebArena prepared account check; eval SHA256: '+digest+'\n(async()=>{\n'+SOURCE+'\nconst input='+payload+';const result=await shoppingAccountState(input.spec,input.baseline);console.log(result);return result;})()'
        return code,'本配置已有准备阶段的私有快照；直接运行，只读核对当前账户保存结果。',digest
    code='// StableWebArena AccountState Console; eval SHA256: '+digest+'\n(async()=>{\n'+SOURCE+'\nconst spec='+json.dumps(spec,ensure_ascii=True)+';\n'+r'''
const key='StableWebArena.account.'+spec.task_id+'.EVAL_DIGEST';
const action=prompt(spec.task_id+': enter prepare BEFORE the task, or check AFTER it.');
if(!['prepare','check'].includes(action))return {status:'CANCELLED'};
let baseline=null;
if(action==='prepare')localStorage.removeItem(key);
if(action==='check') {try {baseline=JSON.parse(localStorage.getItem(key));} catch(e) {return {status:'NEEDS_SETUP'};}}
const result=await shoppingAccountState(spec,baseline,action==='prepare'?'capture':'check');
if(result.status==='BASELINE_CAPTURED')localStorage.setItem(key,JSON.stringify(result.baseline));
console.log(spec.task_id+': '+result.status,result);return result;
})()'''.replace('EVAL_DIGEST',digest)
    return code,'每轮操作前输入prepare并等待BASELINE_CAPTURED，完成后输入check；同源标签页共享本轮快照，失败的prepare清除旧快照。评论题核对本轮保存的新评论，Pending审核状态不要求公开显示。需要AccountState模块；prepare不会清空/预加载购物车或心愿单。训练必须使用私有快照。',digest
