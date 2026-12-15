/* Read-only transaction evidence and deterministic comparisons for Magento. */
async function shoppingTransaction(spec, baseline, action = 'check') {
  const fail = (status, detail) => ({status, detail});
  const origin = location.origin;
  if (!['localhost', '127.0.0.1'].includes(location.hostname) || location.port !== '8082')
    return fail('INVALID_ORIGIN', 'Open the benchmark Shopping website.');
  const norm = s => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
  const text = (root, selector) => norm(root.querySelector(selector)?.textContent);
  const options = root => Object.fromEntries([...root.querySelectorAll('.item-options dt')].map(dt =>
    [norm(dt.textContent).replace(/:$/, ''), norm(dt.nextElementSibling?.textContent)]));
  const canon = lines => JSON.stringify(lines.map(i => ({sku:i.sku, quantity:Number(i.quantity),
    options:Object.fromEntries(Object.entries(i.options || {}).sort(([a],[b])=>a.localeCompare(b)))}))
    .sort((a,b)=>JSON.stringify(a).localeCompare(JSON.stringify(b))));
  const same = (a,b) => canon(a) === canon(b);
  const get = async path => {
    const url = new URL(path, origin);
    if (!['localhost','127.0.0.1'].includes(url.hostname) || url.port !== '8082') throw Error('Unexpected URL origin');
    url.host = location.host;
    const controller = new AbortController(), timer = setTimeout(()=>controller.abort(), 30000);
    try {
      const response = await fetch(url.href, {credentials:'same-origin', cache:'no-store', signal:controller.signal});
      if (!response.ok) throw Error('HTTP ' + response.status);
      if (new URL(response.url).origin !== origin) throw Error('Redirected outside the benchmark');
      const doc = new DOMParser().parseFromString(await response.text(),'text/html');
      if (doc.querySelector('#login-form')) throw Error('Login required');
      return doc;
    } finally { clearTimeout(timer); }
  };
  const addresses = root => {
    const out = {};
    for (const [key, selector] of [['billing','.box-billing-address, .box-order-billing-address'],['shipping','.box-shipping-address, .box-order-shipping-address']]) {
      const box = root.querySelector(selector);
      const address = box?.querySelector('address') || box?.querySelector('.box-content');
      if (!address) throw Error('Missing '+key+' address');
      // Ignore phone display and action links, not any address components.
      const clone = address.cloneNode(true);
      clone.querySelectorAll('a').forEach(a=>a.remove());
      out[key] = norm(clone.textContent).replace(/\s*T:\s*.*$/, '').replace(/\s*Change Shipping Address\s*$/, '').trim();
    }
    return out;
  };
  const history = async () => {
    const orders = [], seen = new Set();
    for (let p=1; p<=100; p++) {
      const doc = await get('/sales/order/history/?limit=50&p='+p);
      if (text(doc,'h1') !== 'My Orders') throw Error('Missing authenticated order history');
      const rows = [...doc.querySelectorAll('#my-orders-table tbody tr')];
      if (!rows.length && p === 1 && /no orders/i.test(doc.body.textContent)) return orders;
      if (!rows.length) throw Error('Unexpected empty history page');
      for (const row of rows) {
        const id = text(row,'.col.id'), href = row.querySelector('a.action.view')?.getAttribute('href');
        if (!/^\d{9}$/.test(id) || !href || seen.has(id)) throw Error('Invalid or duplicate order');
        seen.add(id);orders.push({id,url:href,status:text(row,'.col.status'),date:text(row,'.col.date')});
      }
      if (!doc.querySelector('.pages .action.next')) return orders;
    }
    throw Error('Order history exceeds the supported bound');
  };
  const cart = async () => {
    const doc = await get('/checkout/cart/');
    if (text(doc,'h1') !== 'Shopping Cart') throw Error('Missing cart page');
    if (doc.querySelector('.cart-empty')) return [];
    const rows = [...doc.querySelectorAll('tbody.cart.item')];
    if (!rows.length) throw Error('Cart did not contain items or an empty-cart marker');
    return rows.map(row => {
      const input = row.querySelector('input[data-role="cart-item-qty"]');
      const sku = input?.getAttribute('data-cart-item-id'), quantity = Number(input?.getAttribute('value'));
      if (!sku || !(quantity > 0)) throw Error('Invalid cart line');
      return {sku,quantity,options:options(row)};
    });
  };
  const order = async record => {
    const doc = await get(record.url);
    if (text(doc,'h1') !== 'Order # '+record.id) throw Error('Order identity mismatch');
    const lines = [...doc.querySelectorAll('#my-orders-table tbody tr')].filter(r=>r.querySelector('.product-item-name')).map(row=>{
      const sku=text(row,'.col.sku'), qty=text(row,'.col.qty').match(/Ordered\s*(\d+(?:\.\d+)?)/);
      if (!sku || !qty || !(Number(qty[1])>0)) throw Error('Invalid order line');
      return {sku,quantity:Number(qty[1]),options:options(row)};
    });
    if (!lines.length) throw Error('No order lines');
    return {id:record.id,lines,status:text(doc,'.order-status'),addresses:addresses(doc)};
  };
  try {
    const account = await get('/customer/account/');
    const emails = text(account,'.box-information .box-content').toLowerCase().match(/[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}/g) || [];
    if (!emails.includes(spec.account_email.toLowerCase()))
      return fail('WRONG_ACCOUNT','The signed-in account does not match the task.');
    const rows = await history(), currentCart = await cart();
    if (action === 'capture') {
      const expectedCart = spec.initial_cart || [];
      if (!same(currentCart,expectedCart)) return {status:'INVALID_INITIAL_CART',actual:currentCart,expected:expectedCart};
      const source = spec.source_order ? rows.find(r=>r.id===spec.source_order) : null;
      if (spec.source_order && (!source || source.status !== 'Canceled')) return fail('INVALID_SOURCE_ORDER','The required Canceled order is absent.');
      if (source) {
        const detail = await order(source);
        for (const wanted of spec.items) if (!detail.lines.some(line=>same([line],[wanted])))
          return fail('INVALID_SOURCE_ITEM','Purchased SKU, quantity or options differ from the task.');
      }
      return {status:'BASELINE_CAPTURED',baseline:{version:1,task_id:spec.task_id,account_email:spec.account_email,
        order_ids:rows.map(r=>r.id).sort(),cart:currentCart,addresses:addresses(account),captured_at:new Date().toISOString()}};
    }
    if (!baseline || baseline.version !== 1 || baseline.task_id !== spec.task_id || baseline.account_email !== spec.account_email)
      return fail('NEEDS_SETUP','Capture an episode baseline before attempting the task.');
    if (!same(baseline.cart,spec.initial_cart || [])) return fail('INVALID_BASELINE','Initial cart does not match this exercise.');
    if (!Array.isArray(baseline.order_ids) || new Set(baseline.order_ids).size !== baseline.order_ids.length)
      return fail('INVALID_BASELINE','Invalid baseline order IDs.');
    const present = new Set(rows.map(r=>r.id));
    if (baseline.order_ids.some(id=>!present.has(id))) return fail('FAIL','An original order is missing.');
    const original = new Set(baseline.order_ids), added = rows.filter(r=>!original.has(r.id));
    if (spec.goal === 'cart') {
      return {status:added.length === 0 && same(currentCart,spec.items) ? 'PASS':'FAIL',
        new_orders:added.map(r=>r.id),actual:currentCart,expected:spec.items};
    }
    if (spec.goal === 'checkout_shipping' || spec.goal === 'checkout_payment') {
      const visible = e => !!e && e.getClientRects().length>0 && getComputedStyle(e).visibility !== 'hidden';
      const step = spec.goal === 'checkout_shipping' ? '#checkout-step-shipping' : '#checkout-step-payment';
      const expectedHash = spec.goal === 'checkout_shipping' ? '#shipping' : '#payment';
      const valid = location.pathname.replace(/\/$/,'') === '/checkout' && location.hash === expectedHash &&
        visible(document.querySelector(step)) && added.length === 0 && same(currentCart,spec.items);
      return {status:valid?'PASS':'FAIL',step:location.hash,actual:currentCart,expected:spec.items};
    }
    if (spec.goal !== 'order') return fail('INVALID_CONFIG','Unknown transaction goal.');
    if (added.length !== 1) return {status:'FAIL',detail:'Exactly one new order is required.',new_orders:added.map(r=>r.id)};
    const purchased = await order(added[0]);
    const correct = ['Pending','Processing','Complete'].includes(purchased.status) && currentCart.length === 0 &&
      same(purchased.lines,spec.items) && ['billing','shipping'].every(k=>purchased.addresses[k] === baseline.addresses[k]);
    return {status:correct?'PASS':'FAIL',order:purchased,expected:spec.items,remaining_cart:currentCart,
      expected_addresses:baseline.addresses};
  } catch (error) { return fail('ERROR',String(error)); }
}
