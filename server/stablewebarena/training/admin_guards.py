"""Async guards owned by the runner; never accept policy-supplied trace events."""
import json
import re
import uuid
from urllib.parse import urlsplit
from .evaluation import EnvironmentFailure

class AsyncReportDraftGuard:
    def __init__(self, context, contract):
        self.context=context;self.contract=contract;self.attempts=[];self.installed=False
    async def install(self):
        self.binding='_swa_report_'+uuid.uuid4().hex
        await self.context.expose_binding(self.binding,lambda source,event:self.attempts.append(event))
        origin=self.contract['origin'];path=self.contract['report_path'].rstrip('/')
        script="""(() => {
          if(location.origin!==ORIGIN || !location.pathname.startsWith(PATH))return;
          const record=e=>{const b=e.target.closest?.('button,input[type=submit]');
            if(e.type==='submit'||(b&&/show report/i.test(b.innerText||b.value||b.title))){
              e.preventDefault();e.stopImmediatePropagation();window[BINDING]({kind:e.type,url:location.href});
            }};
          document.addEventListener('click',record,true);document.addEventListener('submit',record,true);
        })();""".replace('ORIGIN',json.dumps(origin)).replace('PATH',json.dumps(path)).replace('BINDING',json.dumps(self.binding))
        await self.context.add_init_script(script)
        async def handler(route):
            request=route.request;u=urlsplit(request.url)
            if f'{u.scheme}://{u.netloc}'==origin and u.path.startswith(path) and ('/filter/' in u.path or request.method=='POST' or u.query):
                self.attempts.append({'kind':'report_request','url':request.url});await route.abort('blockedbyclient')
            else:await route.fallback()
        self.handler=handler;await self.context.route('**/*',handler);self.installed=True
        return self
    async def check(self,page,contract):
        if not self.installed or page.context is not self.context or contract!=self.contract:raise EnvironmentFailure('Missing or mismatched report guard')
        return not self.attempts
    async def close(self):
        if self.installed:await self.context.unroute('**/*',self.handler);self.installed=False

class AsyncPageBuilderGuard:
    STEPS=('page_builder_block_saved','page_builder_closed','product_saved')
    def __init__(self,context,contract):
        self.context=context;self.contract=contract;self.events=[];self.active=True
    async def record(self,page,step):
        if not self.active or page.context is not self.context:raise EnvironmentFailure('Page Builder context mismatch')
        if step not in self.STEPS:raise EnvironmentFailure('Unknown trusted Page Builder event')
        u=urlsplit(page.url);m=re.search(r'/catalog/product/edit/id/(\d+)(?:/|$)',u.path)
        if f'{u.scheme}://{u.netloc}'!=self.contract['origin'] or not m or int(m[1])!=self.contract['product_id']:return False
        sku=page.locator('[name="product[sku]"]:visible')
        if await sku.input_value()!=self.contract['sku']:return False
        fullscreen=await page.locator('[title="Close Full Screen"]').is_visible()
        if step==self.STEPS[0]:
            if not fullscreen or await page.locator('.modal-slide._show textarea[name="html"]').is_visible():return False
            self.events=[step]
        elif step==self.STEPS[1]:
            if self.events!=[self.STEPS[0]] or fullscreen:return False
            self.events.append(step)
        else:
            if self.events!=list(self.STEPS[:2]) or not any('saved the product' in x.lower() for x in await page.locator('.message-success').all_text_contents()):return False
            self.events.append(step)
        return True
    async def check(self,page,contract):
        if not self.active or page.context is not self.context or contract!=self.contract:raise EnvironmentFailure('Missing or mismatched Page Builder guard')
        return self.events==list(self.STEPS)
    async def close(self):self.active=False
