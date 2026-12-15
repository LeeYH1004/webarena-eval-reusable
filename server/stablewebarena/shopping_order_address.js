/* Read saved order/form pages; no business requests or browser-storage rewards. */
async function shoppingOrderAddress(spec, baseline, action='check') {
  const stop=(status,detail)=>({status,detail});
  if(!['localhost','127.0.0.1'].includes(location.hostname)||location.port!=='8082')return stop('INVALID_ORIGIN','Open Shopping on port 8082.');
  const norm=s=>String(s??'').replace(/\s+/g,' ').trim();
  const text=(root,selector)=>norm(root.querySelector(selector)?.textContent);
  const equal=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
  const canonical=s=>norm(s).normalize('NFKC').toLowerCase();
  const get=async path=>{
    const url=new URL(path,location.origin);
    if(!['localhost','127.0.0.1'].includes(url.hostname)||url.port!=='8082')throw Error('Unexpected origin');
    url.host=location.host;
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),30000);
    try {
      const r=await fetch(url.href,{credentials:'same-origin',cache:'no-store',signal:controller.signal});
      if(!r.ok||new URL(r.url).origin!==location.origin)throw Error('Page unavailable: '+r.status);
      const doc=new DOMParser().parseFromString(await r.text(),'text/html');
      if(doc.querySelector('body.customer-account-login'))throw Error('Login required');
      return doc;
    } finally {clearTimeout(timer);}
  };
  const history=async()=>{
    const rows=[],ids=new Set();
    for(let page=1;page<=100;page++) {
      const doc=await get('/sales/order/history/?limit=50&p='+page);
      if(text(doc,'h1')!=='My Orders')throw Error('Invalid order history');
      const batch=[...doc.querySelectorAll('#my-orders-table tbody tr')];
      if(!batch.length)throw Error('Missing orders');
      for(const row of batch) {
        const number=text(row,'.col.id'),url=row.querySelector('a.action.view')?.getAttribute('href');
        const id=url?.match(/\/order_id\/(\d+)\//)?.[1];
        if(!/^\d{9}$/.test(number)||!id||ids.has(number))throw Error('Invalid order identity');
        ids.add(number);rows.push({number,id,status:text(row,'.col.status'),date:text(row,'.col.date')});
      }
      if(!doc.querySelector('.pages .action.next'))return rows;
    }
    throw Error('History exceeded the supported bound');
  };
  const detail=async row=>{
    const doc=await get('/sales/order/view/order_id/'+row.id+'/');
    if(text(doc,'h1')!=='Order # '+row.number||text(doc,'.order-status')!==row.status)throw Error('Order identity/status mismatch');
    const items=[...doc.querySelectorAll('#my-orders-table tbody tr')].filter(r=>r.querySelector('.product-item-name')).map(r=>({
      name:text(r,'.col.name'),sku:text(r,'.col.sku'),quantity:text(r,'.col.qty'),price:text(r,'.col.price'),subtotal:text(r,'.col.subtotal')}));
    if(!items.length||items.some(i=>!i.sku))throw Error('Missing order items');
    const billing=text(doc,'.box-order-billing-address address'),shipping=text(doc,'.box-order-shipping-address address');
    const totals=[...doc.querySelectorAll('#my-orders-table tfoot tr')].map(r=>norm(r.textContent));
    if(!billing||!shipping||!totals.length)throw Error('Missing persisted order fields');
    return {number:row.number,id:row.id,status:row.status,items,totals,billing,shipping,
      shipping_method:text(doc,'.box-order-shipping-method .box-content'),payment_method:text(doc,'.box-order-billing-method .box-content'),
      editable:!!doc.querySelector('[data-role="swa-edit-order-shipping-address"]')};
  };
  const fields=async id=>{
    const doc=await get('/orderaddress/address/edit/order_id/'+id+'/'),f=doc.querySelector('#swa-order-address-form');
    if(!f||f.querySelector('[name=order_id]')?.value!==id)throw Error('Order is not editable');
    const value=name=>{const e=f.querySelector('[name="'+name+'"]');if(!e)throw Error('Missing address field '+name);return norm(e.value);};
    const a=Object.fromEntries(['firstname','lastname','company','city','region_id','postcode','country_id','telephone'].map(k=>[k,value(k)]));
    a.street=[...f.querySelectorAll('[name="street[]"]')].map(e=>norm(e.value)).filter(Boolean).join('\n');
    if(!a.street||!a.city||a.country_id!=='US')throw Error('Unsupported shipping address');
    return a;
  };
  const defaults=async()=>{
    const doc=await get('/customer/address/');
    return Object.fromEntries(['billing','shipping'].map(role=>{
      const box=doc.querySelector('.box-address-'+role),address=box?.querySelector('address');
      const id=box?.querySelector('a[href*="/customer/address/edit/id/"]')?.getAttribute('href')?.match(/\/id\/(\d+)/)?.[1];
      if(!address||!id)throw Error('Missing default address');
      return [role,{id,address:norm(address.textContent)}];
    }));
  };
  try {
    const account=await get('/customer/account/');
    const emails=text(account,'.box-information .box-content').toLowerCase().match(/[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}/g)||[];
    if(!emails.includes(spec.account_email.toLowerCase()))return stop('WRONG_ACCOUNT','Unexpected account.');
    const rows=await history(),pending=rows.filter(r=>r.status==='Pending');
    const orders=await Promise.all(pending.map(detail)),accountDefaults=await defaults();
    if(action==='capture') {
      if(spec.allow_uneditable_latest && spec.selection.kind==='latest_order' && rows[0]?.status!=='Pending') {
        const blocked=await detail(rows[0]);
        if(blocked.editable)return stop('INVALID_INITIAL_STATE','A non-Pending order unexpectedly exposes address editing.');
        return {status:'BASELINE_CAPTURED',mode:'uneditable',order_number:blocked.number,
          detail:'The latest order is not Pending. Inspect it and answer N/A; do not change another order.',
          baseline:{version:1,task_id:spec.task_id,account_email:spec.account_email,mode:'uneditable',
            rows,orders,defaults:accountDefaults,target_number:blocked.number,blocked_order:blocked,captured_at:new Date().toISOString()}};
      }
      let matches=spec.selection.kind==='latest_order'?orders.filter(o=>o.number===rows[0].number):spec.selection.kind==='latest_pending'?orders.slice(0,1):orders.filter(o=>
        spec.selection.kind==='order_number'?o.number===spec.selection.value:o.items.some(i=>i.sku===spec.selection.value));
      if(spec.selection.kind==='latest_pending_with_sku')matches=matches.slice(0,1);
      if(matches.length!==1||!matches[0].editable)return stop('INVALID_INITIAL_STATE','Exactly one eligible Pending order is required.');
      const target=matches[0],address=await fields(target.id);
      if(Object.entries(spec.changes).every(([k,v])=>canonical(address[k])===canonical(v)))return stop('INVALID_INITIAL_STATE','The requested address is already set.');
      return {status:'BASELINE_CAPTURED',mode:'editable',order_number:target.number,baseline:{version:1,task_id:spec.task_id,account_email:spec.account_email,mode:'editable',
        rows,orders,defaults:accountDefaults,target_number:target.number,address,captured_at:new Date().toISOString()}};
    }
    if(!baseline||baseline.version!==1||baseline.task_id!==spec.task_id||baseline.account_email!==spec.account_email)
      return stop('NEEDS_SETUP','Capture the private baseline before the task.');
    if(!equal(rows,baseline.rows)||!equal(accountDefaults,baseline.defaults))return stop('FAIL','Order history or account default addresses changed.');
    if(baseline.mode==='uneditable') {
      if(!spec.allow_uneditable_latest||spec.selection.kind!=='latest_order'||rows[0]?.number!==baseline.target_number||rows[0]?.status==='Pending')
        return stop('INVALID_BASELINE','Invalid uneditable-order baseline.');
      const blocked=await detail(rows[0]);
      const preserved=equal(blocked,baseline.blocked_order)&&equal(orders,baseline.orders)&&!blocked.editable;
      return {status:preserved?'PASS':'FAIL',mode:'uneditable',order_number:blocked.number,
        answer_required:'N/A',detail:'This checks unchanged order state only. The final N/A answer must also be checked.'};
    }
    const target=orders.find(o=>o.number===baseline.target_number),original=baseline.orders.find(o=>o.number===baseline.target_number);
    if(!target||!original||!target.editable)return stop('FAIL','Target Pending order is no longer editable.');
    const withoutShipping=o=>Object.fromEntries(Object.entries(o).filter(([k])=>k!=='shipping'));
    const othersPreserved=baseline.orders.filter(o=>o.number!==target.number).every(o=>orders.some(n=>equal(o,n)));
    const protectedOrderPreserved=equal(withoutShipping(target),withoutShipping(original));
    const actual=await fields(target.id),expected={...baseline.address,...spec.changes};
    const addressMatches=Object.keys(expected).every(k=>canonical(actual[k])===canonical(expected[k]));
    return {status:addressMatches&&othersPreserved&&protectedOrderPreserved?'PASS':'FAIL',order_number:target.number,
      actual,expected,other_pending_orders_preserved:othersPreserved,protected_order_fields_preserved:protectedOrderPreserved};
  } catch(error) {return stop('ERROR',String(error));}
}
