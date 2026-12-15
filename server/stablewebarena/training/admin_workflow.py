"""Trusted UI observer for Page Builder click workflows.

resolve_target(page, action) is the host executor's own action-to-Locator parser.
Return None for non-clicks. Never read event names from a model action/answer.
"""
class PageBuilderClickObserver:
    def __init__(self,resolve_target):self.resolve_target=resolve_target
    async def before(self,page,action):
        target=await self.resolve_target(page,action)
        if target is None:return None
        # Read the actual intended click target before dispatching the action.
        value=await target.evaluate('''el => {
          if(el.closest('[title="Close Full Screen"]'))return 'page_builder_closed';
          const b=el.closest('button,a');if(!b)return null;
          const text=(b.innerText||b.title||'').trim();
          if(b.closest('.modal-slide._show') && /^Save$/.test(text) && document.querySelector('.modal-slide._show textarea[name="html"]'))return 'page_builder_block_saved';
          if(b.id==='save-button')return 'product_saved';
          return null;
        }''')
        return value
    async def after(self,page,token):
        if token=='page_builder_block_saved':
            await page.locator('.modal-slide._show textarea[name="html"]').wait_for(state='hidden')
            await page.locator('[title="Close Full Screen"]').wait_for(state='visible')
        elif token=='page_builder_closed':
            await page.locator('[title="Close Full Screen"]').wait_for(state='hidden')
        elif token=='product_saved':
            await page.locator('.message-success').filter(has_text='saved the product').wait_for(state='visible',timeout=90000)
        return token
