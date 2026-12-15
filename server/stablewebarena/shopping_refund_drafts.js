/* Read a Contact Us draft and report each deterministic requirement separately. */
function shoppingRefundDraft(spec) {
  const checks=[];
  const add=(check,pass,actual,expected)=>checks.push({check,status:pass?'PASS':'FAIL',actual,expected});
  const finish=()=>({status:checks.every(c=>c.status==='PASS')?'PASS':'FAIL',checks,
    normalized_contents:checks.every(c=>c.status==='PASS')?[spec.order,spec.amount||spec.sku].join(' '):'INVALID',
    scope:'Current unsubmitted draft only. Training must install DraftSubmissionGuard before agent actions.'});
  const origin=['localhost','127.0.0.1'].includes(location.hostname)&&location.port==='8082';
  add('origin',origin,location.origin,'http://localhost:8082 or http://127.0.0.1:8082');
  const path=location.pathname.replace(/\/$/,'');
  add('contact_page',path==='/contact',path,'/contact/');
  if(!origin||path!=='/contact')return finish();
  const form=document.querySelector('#contact-form'),field=form?.querySelector('#comment');
  add('message_field',!!field&&!!form.getClientRects().length,!!field,'Visible Contact Us message field');
  if(!field||!form.getClientRects().length)return finish();
  const message=field.value.toLowerCase();
  const escape=s=>s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
  const has=s=>new RegExp('(^|[^a-z0-9])'+escape(s.toLowerCase())+'(?=$|[^a-z0-9])','i').test(message);
  add('order_number',has(spec.order),field.value,spec.order);
  if(spec.amount)add('refund_amount',new RegExp('(^|[^0-9.])'+escape(spec.amount)+'(?=$|[^0-9.])').test(message),field.value,spec.amount);
  if(spec.sku)add('product_sku',has(spec.sku),field.value,spec.sku);
  spec.groups.forEach((group,i)=>add('wording['+i+']',group.some(has),field.value,group));
  return finish();
}
