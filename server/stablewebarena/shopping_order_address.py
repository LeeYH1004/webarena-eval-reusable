"""Private episode baselines for persisted Pending-order shipping changes."""
import copy
import json
import os
from pathlib import Path
SOURCE=Path(__file__).with_suffix('.js').read_text()

def source_for_spec(spec):
    from .training.origins import bind_source
    return bind_source(SOURCE, spec)

def validate_spec(spec):
    if not isinstance(spec,dict) or not spec.get('task_id') or not spec.get('account_email'):
        raise ValueError('Task identity and account required')
    selection=spec.get('selection',{})
    if selection.get('kind') not in ('latest_order','latest_pending','order_number','sku','latest_pending_with_sku'):
        raise ValueError('Unsupported order selection')
    if selection['kind'] not in ('latest_order','latest_pending') and not selection.get('value'):
        raise ValueError('Order selection value required')
    if spec.get('allow_uneditable_latest') and selection['kind']!='latest_order':
        raise ValueError('The uneditable-answer branch is only defined for the latest order')
    changes=spec.get('changes')
    if not isinstance(changes,dict) or not changes or set(changes)-{'street','city','region_id','postcode'}:
        raise ValueError('Only destination fields may be changed')
    if any(not isinstance(v,str) or not v.strip() for v in changes.values()):
        raise ValueError('Nonempty destination fields required')

def evaluation(spec,baseline=None):
    validate_spec(spec)
    payload=json.dumps(dict(spec=spec,baseline=baseline),ensure_ascii=True,separators=(',',':'))
    code='lambda:() => (async()=>{\n'+source_for_spec(spec)+'\nconst input='+payload+';return (await shoppingOrderAddress(input.spec,input.baseline)).status;})()'
    blocked=bool(baseline and baseline.get('mode')=='uneditable')
    return dict(eval_types=['program_html','string_match'] if blocked else ['program_html'],reference_answers={'exact_match':'N/A'} if blocked else None,reference_url='',program_html=[dict(url='last',locator=code,required_contents={'exact_match':'PASS'})],
        string_note='',url_note='EXACT',shopping_order_address=copy.deepcopy(spec),shopping_order_address_baseline=copy.deepcopy(baseline))

def inspect(page,spec,baseline=None,action='check'):
    validate_spec(spec)
    return page.evaluate('(x)=>{\n'+source_for_spec(spec)+'\nreturn shoppingOrderAddress(x.spec,x.baseline,x.action);}',dict(spec=spec,baseline=baseline,action=action))

def _save(task,result,output_path):
    spec=task['eval']['shopping_order_address']
    if str(task['task_id'])!=spec['task_id'] or result['status']!='BASELINE_CAPTURED':raise ValueError('Preparation failed: '+json.dumps(result))
    out=copy.deepcopy(task);out['eval']=evaluation(spec,result['baseline']);p=Path(output_path);p.parent.mkdir(parents=True,exist_ok=True)
    with os.fdopen(os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:json.dump(out,f,indent=2)
    return out

def prepare_task(page,task,output_path):
    return _save(task,inspect(page,task['eval']['shopping_order_address'],action='capture'),output_path)

async def prepare_task_async(page,task,output_path):
    spec=task['eval']['shopping_order_address'];validate_spec(spec)
    result=await page.evaluate('(spec)=>{\n'+source_for_spec(spec)+'\nreturn shoppingOrderAddress(spec,null,"capture");}',spec)
    return _save(task,result,output_path)

async def evaluate_task_async(page,task,answer=None):
    from .shopping_evaluation_validation import require_exportable_shopping_task
    require_exportable_shopping_task(task)
    if not task['eval'].get('shopping_order_address'):raise ValueError('Wrong evaluator kind')
    passed=await page.evaluate(task['eval']['program_html'][0]['locator'].removeprefix('lambda:'))=='PASS'
    if (task['eval'].get('shopping_order_address_baseline') or {}).get('mode')=='uneditable':
        if answer is None:raise ValueError('The final text answer is required for an uneditable latest order')
        text=str(answer)
        if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):text=text[1:-1]
        if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):text=text[1:-1]
        passed=passed and text.lower()=='n/a'
    return float(passed)

def console_source(task_id,config,digest):
    payload=json.dumps(dict(spec=config['shopping_order_address'],baseline=config.get('shopping_order_address_baseline')),ensure_ascii=True)
    code='// StableWebArena Pending order check; eval SHA256: '+digest+'\n(async()=>{\n'+SOURCE+'\nconst input='+payload+';\n'+r'''
async function checked(baseline) {
  const result=await shoppingOrderAddress(input.spec,baseline);
  if(result.status==='PASS'&&baseline?.mode==='uneditable') {
    const answer=prompt(input.spec.task_id+': paste your final text answer.');
    if(answer===null)return {...result,status:'NEEDS_ANSWER'};
    const clean=s=>((s.startsWith('"')&&s.endsWith('"'))||(s.startsWith("'")&&s.endsWith("'")))?s.slice(1,-1).toLowerCase():s.toLowerCase();
    return {...result,status:clean(clean(answer))==='n/a'?'PASS':'FAIL',answer,expected_answer:'N/A'};
  }
  return result;
}
if(input.baseline){const result=await checked(input.baseline);console.log(result);return result;}
const key='StableWebArena.orderAddress.'+input.spec.task_id+'.EVAL_DIGEST';
const action=prompt(input.spec.task_id+': enter prepare BEFORE the task, or check AFTER it.');
if(!['prepare','check'].includes(action))return {status:'CANCELLED'};
let baseline=null;
if(action==='prepare')localStorage.removeItem(key);
if(action==='check'){try{baseline=JSON.parse(localStorage.getItem(key));}catch(e){return {status:'NEEDS_SETUP'};}}
const result=action==='prepare'?await shoppingOrderAddress(input.spec,null,'capture'):await checked(baseline);
if(result.status==='BASELINE_CAPTURED')localStorage.setItem(key,JSON.stringify(result.baseline));
console.log(result);return result;
})()'''.replace('EVAL_DIGEST',digest)
    return code,'每轮操作前输入prepare并等待BASELINE_CAPTURED；完成后输入check。同源标签页共享本轮手动快照，失败的prepare会清除旧快照。latest-order母题会锁定开始时最新订单：Pending验证保存地址，非Pending另核对最终N/A回答。只读题无需prepare。训练须使用prepare_task的私有配置及最终回答。',digest
