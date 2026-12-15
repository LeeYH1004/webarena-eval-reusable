"""Episode preparation and native program_html scoring for Shopping transactions.

Production evaluations embed the trusted pre-episode snapshot in a generated
config. They never trust a browser-storage baseline. Console snapshots are an
explicit manual-review convenience, not training rewards.
"""
import copy
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

SOURCE = Path(__file__).with_suffix('.js').read_text()


def _episode_action_url(action_url, runtime_origin):
    """Bind Magento's canonical cart action to one admitted episode origin."""
    action = urlsplit(action_url)
    runtime = urlsplit(runtime_origin)
    # WebArena Shopping images have used several internal loopback ports
    # (notably 8082 and 8006).  The action is never requested at that origin:
    # only its native path/query are retained and rebound below.
    canonical = action.hostname in {'localhost', '127.0.0.1'}
    if action.netloc != runtime.netloc and not canonical:
        raise ValueError('Cart deletion escaped the isolated origin')
    return urlunsplit((runtime.scheme, runtime.netloc,
                       action.path, action.query, action.fragment))

def source_for_spec(spec):
    from .training.origins import bind_source
    bound_source = bind_source(SOURCE, spec)
    if not spec.get('allowed_skus'):
        return bound_source
    # Open-choice purchases accept every audited eligible SKU. Required purchase
    # options remain the buyer's choice; Magento validates them at checkout.
    source = bound_source.replace("  const same = (a,b) => canon(a) === canon(b);",
        "  const same = (a,b) => canon(a) === canon(b);\n"
        "  const target = lines => lines.length === 1 && Number(lines[0].quantity) === 1 && spec.allowed_skus.includes(lines[0].sku);")
    return source.replace('same(currentCart,spec.items)', 'target(currentCart)').replace('same(purchased.lines,spec.items)', 'target(purchased.lines)')


def evaluate_expression(spec, baseline=None):
    payload = json.dumps({'spec':spec,'baseline':baseline},ensure_ascii=True,separators=(',',':'))
    return '() => (async () => {\n'+source_for_spec(spec)+'\nconst input = '+payload+';\nreturn (await shoppingTransaction(input.spec,input.baseline)).status;\n})()'


def evaluation(spec, baseline=None):
    validate_spec(spec)
    return dict(eval_types=['program_html'],reference_answers=None,reference_url='',
                program_html=[dict(url='last',locator='lambda:'+evaluate_expression(spec,baseline),required_contents={'exact_match':'PASS'})],
                string_note='',url_note='EXACT',shopping_transaction=copy.deepcopy(spec),
                shopping_episode_baseline=copy.deepcopy(baseline))


def validate_spec(spec):
    if spec.get('allowed_skus'):
        if (spec.get('source_order') or spec.get('goal') not in ('cart','order') or
            not isinstance(spec['allowed_skus'],list) or
            any(not isinstance(s,str) or not s for s in spec['allowed_skus'])):
            raise ValueError('Open-choice purchases require audited SKUs and a cart/order goal')
    if spec.get('goal') not in ('cart','order','checkout_shipping','checkout_payment'):
        raise ValueError('Unknown shopping transaction goal')
    if not spec.get('task_id') or not spec.get('account_email') or not spec.get('items'):
        raise ValueError('Task identity, account and target items are required')
    for item in spec['items']+spec.get('initial_cart',[]):
        if not item.get('sku') or not isinstance(item.get('quantity'),(int,float)) or item['quantity'] <= 0:
            raise ValueError('Every item needs a SKU and positive quantity')
        if not isinstance(item.get('options'),dict):
            raise ValueError('Explicit option labels/values are required; use {} for no options')


def inspect(page, spec, baseline=None, action='check'):
    validate_spec(spec)
    return page.evaluate('(input) => {\n'+source_for_spec(spec)+'\nreturn shoppingTransaction(input.spec,input.baseline,input.action);\n}',
                         {'spec':spec,'baseline':baseline,'action':action})


def prepare_task(page, task, output_path):
    """Require the declared initial cart, then freeze a native evaluator config.

    Call after login and per-episode cart preparation, before exposing the task
    to the agent. The output must stay in an evaluator-owned directory. This
    function only reads the website; it never clears a user's cart or orders.
    """
    spec = task['eval']['shopping_transaction']
    if str(task['task_id']) != spec['task_id']:
        raise ValueError('Task and transaction identities disagree')
    result = inspect(page,spec,action='capture')
    return _save_prepared(task,result,output_path)


def _save_prepared(task,result,output_path):
    spec=task['eval']['shopping_transaction']
    if result['status'] != 'BASELINE_CAPTURED':
        raise ValueError('Shopping preparation failed: '+json.dumps(result))
    prepared = copy.deepcopy(task)
    prepared['eval'] = evaluation(spec,result['baseline'])
    return _write_episode_task(prepared,output_path)


def _write_episode_task(task,output_path):
    path=Path(output_path);path.parent.mkdir(parents=True,exist_ok=True)
    # Private from the first write; never overwrite another episode's baseline.
    with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as stream:
        json.dump(task,stream,ensure_ascii=False,indent=2)
        stream.write('\n')
    return task


async def _open_start_pages_async(page,start_url):
    urls=start_url.split(' |AND| ')
    await page.goto(urls[0],wait_until='domcontentloaded')
    for url in urls[1:]:
        tab=await page.context.new_page();await tab.goto(url,wait_until='domcontentloaded')
    await page.bring_to_front()


async def prepare_task_async(page, task, output_path):
    """Async worker hook, called after setup and before the first observation."""
    spec=task['eval']['shopping_transaction'];validate_spec(spec)
    if str(task['task_id']) != spec['task_id']:
        raise ValueError('Task and transaction identities disagree')
    result=await page.evaluate('(input) => {\n'+source_for_spec(spec)+'\nreturn shoppingTransaction(input.spec,null,"capture");\n}',{'spec':spec})
    return _save_prepared(task,result,output_path)


async def evaluate_task_async(page, prepared_task):
    """Async finish hook. Missing/mismatched preparation is a configuration error."""
    from .shopping_evaluation_validation import require_exportable_shopping_task
    require_exportable_shopping_task(prepared_task)
    if not prepared_task['eval'].get('shopping_transaction'):
        raise ValueError('This finish hook handles Shopping transaction tasks only')
    locator=prepared_task['eval']['program_html'][0]['locator'].removeprefix('lambda:')
    return float(await page.evaluate(locator)=='PASS')


async def initialize_episode_async(page, entry, output_path, *, isolated_site=False):
    """Prepare one C73/C75/C84 task, including its read-only scaffolds.

    Read-only exercises only open their start pages and save their unchanged
    native config. Transaction exercises additionally need an isolated site,
    their declared cart fixture and a trusted pre-action order snapshot.
    """
    task=entry['task']
    if Path(output_path).exists():
        raise FileExistsError('Use a new private output path for every episode')
    spec=task['eval'].get('shopping_transaction')
    if not spec:
        from .shopping_evaluation_validation import require_exportable_shopping_task
        require_exportable_shopping_task(task)
        if entry.get('seed') or entry.get('initial_checkout_step'):
            raise ValueError('Read-only scaffolds must not request cart or checkout mutations')
        await _open_start_pages_async(page,task['start_url'])
        return _write_episode_task(copy.deepcopy(task),output_path)
    if not isolated_site:
        raise ValueError('An explicitly isolated site/account is required')
    validate_spec(spec)
    if str(task['task_id'])!=spec['task_id']:
        raise ValueError('Task and transaction identities disagree')
    seed_lines=[{k:p[k] for k in ('sku','quantity','options')} for p in entry['seed']]
    canonical=lambda items:sorted(json.dumps(i,sort_keys=True) for i in items)
    if canonical(seed_lines)!=canonical(spec.get('initial_cart',[])):
        raise ValueError('Seed products and the declared initial cart disagree')
    if entry.get('initial_checkout_step') not in (None,'shipping','payment'):
        raise ValueError('Unknown initial checkout step')
    async def ready_form_key():
        # Full page cache can initially render the deleted-cookie marker into
        # hidden inputs. Wait for Magento's provider and accept only a live key.
        provider_ready = False
        try:
            await page.wait_for_function("typeof window.require === 'function'", timeout=15000)
            await page.evaluate('''() => new Promise((resolve,reject) => {
                require(['Magento_PageCache/js/form-key-provider'], init => {
                    try { init(); resolve(true); } catch (error) { reject(error); }
                }, reject);
            })''')
            provider_ready = True
        except Exception:
            # Some reverse-proxy deployments omit this optional module; a
            # valid server-issued cookie/input remains usable below.
            pass
        field = page.locator('input[name="form_key"]').first
        cookie_state = field_state = 'missing'
        for _ in range(50):
            cookies = await page.context.cookies(origin)
            cookie = next((item.get('value') for item in cookies
                           if item.get('name') == 'form_key' and item.get('value')), None)
            value = None
            if await field.count():
                value = await field.input_value()
            def state(candidate):
                if not candidate:
                    return 'missing'
                clean = candidate.strip()
                if clean.lower() in ('deleted', 'null', 'undefined'):
                    return clean.lower()
                return 'present:length=' + str(len(clean))
            cookie_state, field_state = state(cookie), state(value)
            for candidate in (cookie, value):
                if candidate and candidate.strip().lower() not in ('deleted', 'null', 'undefined') and len(candidate.strip()) >= 8:
                    return candidate.strip()
            await page.wait_for_timeout(200)
        raise RuntimeError('Magento did not provide a valid form key after provider initialization; provider_ready=' + str(provider_ready) + '; cookie_state=' + cookie_state + '; field_state=' + field_state)
    # Use the current ATE-routed actor origin. The task config's canonical
    # localhost:8082 URL is not intercepted by this evaluation's ATE route;
    # navigating there would prepare a different site and yield a stale key.
    current = urlsplit(page.url)
    if current.hostname not in {'localhost', '127.0.0.1'} or current.port not in {8006, 8082}:
        raise ValueError('Shopping transaction preparation is outside the isolated actor origin')
    origin = urlunsplit((current.scheme, current.netloc, '', '', ''))
    await page.goto(origin + '/checkout/cart/',wait_until='domcontentloaded')
    for _ in range(100):
        before = await page.locator('tbody.cart.item').count()
        if not before:break
        # Trusted fixture preparation submits the same native form as Delete.
        # Do not race Magento's asynchronously installed data-post click handler.
        # Cookies and CSRF stay in this isolated browser context.
        request = json.loads(await page.locator('a.action-delete').first.get_attribute('data-post'))
        # Magento may retain its canonical localhost:8082 base URL while the
        # isolated episode is reached through a per-sandbox reverse-proxy port.
        # Keep the native path/query, but submit it through this episode's
        # admitted origin.  No arbitrary absolute origin is accepted above.
        action_url = _episode_action_url(request['action'], origin)
        form_key = await ready_form_key()
        response = await page.context.request.post(action_url,form={**request['data'],'form_key':form_key})
        if not response.ok:raise RuntimeError('Native cart deletion failed')
        await page.goto(origin + '/checkout/cart/',wait_until='domcontentloaded')
        if await page.locator('tbody.cart.item').count() >= before:
            errors = await page.evaluate('html => [...new DOMParser().parseFromString(html, \"text/html\").querySelectorAll(\".message-error\")].map(e=>e.textContent)', await response.text())
            raise RuntimeError('Native cart deletion did not remove an item: ' + ' '.join(errors))
    else:raise RuntimeError('Cart reset exceeded the supported item count')
    if not await page.locator('.cart-empty').count():raise RuntimeError('Cart reset failed')
    for product in entry['seed']:
        await page.goto(product['url'],wait_until='domcontentloaded')
        actual_sku = await page.locator('.product.attribute.sku .value').inner_text()
        if actual_sku.strip() != product['sku']:
            raise ValueError('Seed product URL does not match its declared SKU')
        form_key = await ready_form_key()
        for option in product.get('form_options',[]):
            locator=page.locator('[name="options['+str(option['id'])+']"]')
            if option['type'] in ('radio','checkbox'):
                await page.locator('[name="options['+str(option['id'])+']"][value="'+str(option['value'])+'"]').check()
            elif option['type'] in ('drop_down','multiple'):await locator.select_option(str(option['value']))
            else:await locator.fill(str(option['value']))
        await page.locator('#qty').fill(str(product['quantity']))
        await page.locator('input[name="form_key"]').first.evaluate('(el, value) => { el.value = value; el.setAttribute("value", value); }', form_key)
        await page.locator('#product-addtocart-button').click()
        await page.wait_for_selector('.message-success',timeout=30000)
    await _open_start_pages_async(page,origin + '/checkout/' if entry.get('initial_checkout_step')=='payment' else task['start_url'])
    if entry.get('initial_checkout_step') in ('shipping','payment'):
        await page.wait_for_selector('#checkout-step-shipping',state='visible',timeout=60000)
    if entry.get('initial_checkout_step')=='payment':
        await page.locator('#checkout-shipping-method-load input[type=radio]').first.check()
        await page.locator('button[data-role="opc-continue"]').click()
        await page.wait_for_selector('#checkout-step-payment',state='visible',timeout=60000)
    return await prepare_task_async(page,task,output_path)


def add_products(page, products):
    """Fixture helper: add explicitly supplied products through the visible UI.

    Use on a dedicated snapshot/account, before prepare_task. The caller owns
    isolation and cart reset. This is not an evaluator and does not place orders.
    """
    for product in products:
        page.goto(product['url'],wait_until='domcontentloaded')
        for option in product.get('form_options',[]):
            locator=page.locator('[name="options['+str(option['id'])+']"]')
            if option['type'] in ('radio','checkbox'):
                page.locator('[name="options['+str(option['id'])+']"][value="'+str(option['value'])+'"]').check()
            elif option['type'] in ('drop_down','multiple'):
                locator.select_option(str(option['value']))
            else:
                locator.fill(str(option['value']))
        page.locator('#qty').fill(str(product['quantity']))
        page.locator('#product-addtocart-button').click()
        page.wait_for_selector('.message-success',timeout=30000)


def initialize_cart(page, products, *, isolated_site=False):
    """Explicit snapshot-only fixture mutation; never silently clear shared carts."""
    if not isolated_site:
        raise ValueError('Cart fixtures require an explicitly isolated site/account')
    page.goto('http://localhost:8082/checkout/cart/',wait_until='load')
    for _ in range(100):
        if not page.locator('tbody.cart.item').count():
            break
        with page.expect_navigation(wait_until='load'):
            page.locator('a.action-delete').first.click()
    else:
        raise RuntimeError('Cart reset exceeded the supported item count')
    if not page.locator('.cart-empty').count():
        raise RuntimeError('Cart reset did not reach an empty state')
    add_products(page,products)


def checkout_to_payment(page):
    """Fixture/test helper: advance with saved addresses; never place an order."""
    page.goto('http://localhost:8082/checkout/',wait_until='load')
    page.wait_for_selector('#checkout-step-shipping',state='visible',timeout=60000)
    method=page.locator('input[type=radio][name=ko_unique_1]')
    if not method.count():
        method=page.locator('#checkout-shipping-method-load input[type=radio]')
    method.first.check()
    page.locator('button[data-role="opc-continue"]').click()
    page.wait_for_selector('#checkout-step-payment',state='visible',timeout=60000)


def console_source(task_id, config, digest):
    """Manual two-pass check: capture before the task, then check afterwards."""
    spec=config['shopping_transaction']
    baseline=config.get('shopping_episode_baseline')
    body=source_for_spec(spec)+'\nconst spec='+json.dumps(spec,ensure_ascii=True)+';\n'
    if baseline is not None:
        body+='return await shoppingTransaction(spec,'+json.dumps(baseline,ensure_ascii=True)+');\n'
        notes='本配置已包含准备阶段的订单快照；运行会只读核对购物车和新订单。'
    else:
        body+=r'''
// Manual-review state is shared by same-origin tabs, never used by training.
const key = 'StableWebArena.transaction.v2.'+spec.task_id+'.'+MANUAL_EVAL_DIGEST;
let previous;
try { previous = localStorage.getItem(key); }
catch (error) { return {status:'STORAGE_UNAVAILABLE',detail:String(error)}; }
const mode = prompt('Task '+spec.task_id+': type prepare BEFORE the task, or check AFTER it.',previous?'check':'prepare');
if (mode === null) return {status:'CANCELED'};
if (mode.trim().toLowerCase() === 'prepare') {
  try { localStorage.removeItem(key); }
  catch (error) { return {status:'STORAGE_UNAVAILABLE',detail:String(error)}; }
  const result = await shoppingTransaction(spec,null,'capture');
  if (result.status === 'BASELINE_CAPTURED') {
    try { localStorage.setItem(key,JSON.stringify(result.baseline)); }
    catch (error) { return {status:'STORAGE_UNAVAILABLE',detail:String(error)}; }
  }
  return result;
}
if (mode.trim().toLowerCase() !== 'check') return {status:'INVALID_MODE',detail:'Use prepare or check.'};
if (!previous) return {status:'NEEDS_SETUP',detail:'Run prepare before starting this task in a tab with the same website origin.'};
try { return await shoppingTransaction(spec,JSON.parse(previous)); }
catch (error) { return {status:'INVALID_BASELINE',detail:String(error)}; }
'''
        body='const MANUAL_EVAL_DIGEST='+json.dumps(digest)+';\n'+body
        notes='手动复核：先登录并准备题目指定的初始购物车；开始前运行并输入 prepare，完成后在同一浏览器、同一网站来源的任一任务标签页输入 check。多标签页共用本次手动快照；每次新尝试都重新 prepare。准备失败会清除本题旧快照。prepare 只读，不替你清空/加购/下单。'
    code='// StableWebArena transaction Console; eval SHA256: '+digest+'\n(async () => {\nconst result = await (async () => {\n'+body+'\n})();\nconsole.log('+json.dumps(str(task_id))+', result);\nreturn result;\n})()'
    notes+='\nPASS检查持久化的新订单、完整SKU/数量/选项和保存地址；不会把旧订单或仅加购当成完成下单。浏览器快照仅供人工复核；训练须用prepare_task生成的独立评测配置，不信任浏览器存储。'
    return code,notes,digest
