"""Exact, visible Contact Us draft fields; submission uses the trusted guard."""
import copy
import json

def validate_spec(spec):
    if not isinstance(spec,dict) or not spec.get('task_id'):
        raise ValueError('Task identity required')
    fields=spec.get('fields')
    if not isinstance(fields,dict) or not fields or set(fields)-{'name','email','telephone','comment'}:
        raise ValueError('Explicit Contact Us fields required')
    if any(not isinstance(v,str) or not v.strip() for v in fields.values()):
        raise ValueError('Nonempty exact field values required')

def evaluation(spec):
    validate_spec(spec)
    code=r'''() => {
if(!['localhost','127.0.0.1'].includes(location.hostname)||location.port!=='8082'||location.pathname.replace(/\/$/,'')!=='/contact')return 'FAIL';
const spec=SPEC,form=document.querySelector('#contact-form');
const visible=e=>!!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden';
if(!visible(form))return 'FAIL';
return Object.entries(spec.fields).every(([id,value])=>{const e=form.querySelector('#'+id);return visible(e)&&e.value.replace(/\r\n/g,'\n').trim()===value;})?'PASS':'FAIL';
}'''.replace('SPEC',json.dumps(spec,ensure_ascii=True))
    from .training.origins import bind_source
    code=bind_source(code,spec)
    return dict(eval_types=['program_html'],reference_answers=None,reference_url='',program_html=[dict(url='last',locator='lambda:'+code,required_contents={'exact_match':'PASS'})],
                string_note='',url_note='EXACT',shopping_contact_draft=copy.deepcopy(spec))
