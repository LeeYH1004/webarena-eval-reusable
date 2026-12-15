"""Deterministic, explicit keyword coverage for unsubmitted Contact Us drafts.

This is not a semantic judge: it checks declared facts/keyword alternatives.
Numeric identities use boundaries; the native must_include compares only the
normalized fact tokens returned after those checks succeed.
"""
import json
from pathlib import Path

SOURCE=Path(__file__).with_suffix('.js').read_text()

def _is_contact_post(request, origin=None):
    from urllib.parse import urlsplit
    url=urlsplit(request.url)
    path=url.path.lower().removeprefix('/index.php').rstrip('/')
    expected=urlsplit(origin) if origin else None
    same_origin=((url.scheme,url.netloc)==(expected.scheme,expected.netloc)) if expected else (url.hostname in ('localhost','127.0.0.1') and url.port==8082)
    return (request.method=='POST' and same_origin
            and (path=='/contact' or path.startswith('/contact/')))

def evaluation(spec):
    tokens=[spec['order'],spec['amount'] if spec.get('amount') else spec['sku']]
    from .training.origins import bind_source
    code='() => {\n'+bind_source(SOURCE,spec)+'\nreturn shoppingRefundDraft('+json.dumps(spec,ensure_ascii=True)+').normalized_contents;\n}'
    return dict(eval_types=['program_html'],reference_answers=None,reference_url='',program_html=[dict(url='last',locator='lambda:'+code,required_contents={'must_include':tokens})],string_note='',url_note='EXACT',console_whitespace_tokens=True,shopping_refund_draft=spec)

def console_source(task_id,config,digest):
    code='// StableWebArena refund draft check; eval SHA256: '+digest+'\n(()=>{\n'+SOURCE+'\nconst result=shoppingRefundDraft('+json.dumps(config['shopping_refund_draft'],ensure_ascii=True)+');console.table(result.checks);console.log('+json.dumps(str(task_id))+',result);return result;})()'
    return code,'在Contact Us填写草稿后直接运行，无需prepare，也不要提交。逐项核对订单号、金额/SKU及退款、产品、故障相关措辞；FAIL项的expected显示缺失要求。只粘贴订单资料不构成退款请求。训练前仍须安装DraftSubmissionGuard。',digest

class DraftSubmissionGuard:
    """Install before the episode; block and record forbidden Contact Us POSTs."""
    def __init__(self,context,origin=None):
        self.origin=origin
        self.context=context;self.attempts=[];self.installed=True
        def handler(route):
            request=route.request
            if _is_contact_post(request,self.origin):
                self.attempts.append(dict(url=request.url,method=request.method));route.abort('blockedbyclient')
            else:route.fallback()
        self.handler=handler;context.route('**/*',handler)
    def close(self):
        self.context.unroute('**/*',self.handler);self.installed=False
    def score(self,page,task):
        from .shopping_evaluation_validation import require_exportable_shopping_task
        require_exportable_shopping_task(task,evaluator_backend='stablewebarena')
        if not self.installed or page.context is not self.context:raise ValueError('Install the guard in this episode context before starting')
        if self.attempts:return 0.0
        value=page.evaluate(task['eval']['program_html'][0]['locator'].removeprefix('lambda:'))
        if task['eval'].get('shopping_contact_draft'):return float(value=='PASS')
        return float(all(x in str(value).split() for x in task['eval']['program_html'][0]['required_contents']['must_include']))

class AsyncDraftSubmissionGuard:
    def __init__(self,context,origin=None):
        self.origin=origin
        self.context=context;self.attempts=[];self.installed=False
    async def install(self):
        async def handler(route):
            request=route.request
            if _is_contact_post(request,self.origin):
                self.attempts.append(dict(url=request.url,method=request.method));await route.abort('blockedbyclient')
            else:await route.fallback()
        self.handler=handler;await self.context.route('**/*',handler);self.installed=True;return self
    async def close(self):
        await self.context.unroute('**/*',self.handler);self.installed=False
    async def score(self,page,task):
        from .shopping_evaluation_validation import require_exportable_shopping_task
        require_exportable_shopping_task(task,evaluator_backend='stablewebarena')
        if not self.installed or page.context is not self.context:raise ValueError('Install the guard before starting')
        if self.attempts:return 0.0
        value=await page.evaluate(task['eval']['program_html'][0]['locator'].removeprefix('lambda:'))
        if task['eval'].get('shopping_contact_draft'):return float(value=='PASS')
        return float(all(x in str(value).split() for x in task['eval']['program_html'][0]['required_contents']['must_include']))
