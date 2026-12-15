/* Read persisted, authenticated account state; never submit a business action. */
async function shoppingAccountState(spec, baseline, action='check') {
  const stop=(status,detail)=>({status,detail});
  if(!['localhost','127.0.0.1'].includes(location.hostname)||location.port!=='8082') return stop('INVALID_ORIGIN','Open Shopping on port 8082.');
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),30000);
  const norm=s=>String(s??'').replace(/\r\n/g,'\n').trim();
  const equal=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
  try {
    const response=await fetch('/swaaccount/state/index/',{credentials:'same-origin',cache:'no-store',signal:controller.signal});
    if(!response.ok || new URL(response.url).origin!==location.origin) return stop('STATE_UNAVAILABLE','AccountState module and login are required. HTTP '+response.status);
    const state=await response.json();
    if(state.version!==1 || !['wishlist','addresses','reviews'].every(k=>Array.isArray(state[k]))) return stop('STATE_UNAVAILABLE','Invalid account-state response.');
    if(state.email.toLowerCase()!==spec.account_email.toLowerCase()) return stop('WRONG_ACCOUNT','The signed-in account differs from the task.');
    const address=(s,role)=>s.addresses.find(a=>String(a.entity_id)===String(s['default_'+role]));
    const stable=(row,keys)=>Object.fromEntries(keys.map(k=>[k,norm(row[k])]));
    const contact=['firstname','lastname','company','telephone'];
    const fields=['street','city','region','postcode','country_id'];
    const postal=row=>Object.fromEntries(fields.map(k=>[k,norm(row[k]).normalize('NFKC').toLowerCase().replace(k==='postcode'?/\s+/g:/[,\r\n\s]+/g,k==='postcode'?'':' ')]));
    if(action==='capture') {
      if(spec.kind==='wishlist' && state.wishlist.some(i=>spec.allowed_skus.includes(i.sku))) return stop('INVALID_INITIAL_STATE','Remove eligible items in the isolated setup before starting.');
      if(spec.kind==='address' && !['billing','shipping'].every(r=>address(state,r))) return stop('INVALID_INITIAL_STATE','Both initial default addresses are required.');
      if(spec.kind==='address' && Object.entries(spec.targets).every(([r,w])=>equal(postal(address(state,r)),postal(w)))) return stop('INVALID_INITIAL_STATE','The requested default addresses are already set; use an independent initial snapshot.');
      return {status:'BASELINE_CAPTURED',baseline:{version:1,task_id:spec.task_id,state,captured_at:new Date().toISOString()}};
    }
    if(!baseline || baseline.version!==1 || baseline.task_id!==spec.task_id || baseline.state?.customer_id!==state.customer_id || baseline.state?.email!==state.email)
      return stop('NEEDS_SETUP','Capture a separate baseline before starting each task.');
    const old=baseline.state;
    if(spec.kind==='wishlist') {
      const ids=new Set(old.wishlist.map(x=>String(x.wishlist_item_id)));
      const added=state.wishlist.filter(x=>!ids.has(String(x.wishlist_item_id)));
      const preserved=old.wishlist.every(x=>state.wishlist.some(y=>equal(x,y)));
      const cleanStart=!old.wishlist.some(i=>spec.allowed_skus.includes(i.sku));
      const valid=cleanStart && preserved && added.length===1 && spec.allowed_skus.includes(added[0].sku) && Number(added[0].qty)===1;
      return {status:valid?'PASS':'FAIL',added,preserved,allowed_skus:spec.allowed_skus};
    }
    if(spec.kind==='address') {
      const checks=[];
      for(const role of ['billing','shipping']) {
        const before=address(old,role),after=address(state,role),expected=spec.targets[role];
        if(!before||!after) {checks.push({role,pass:false});continue;}
        if(!expected) checks.push({role,pass:equal(before,after),expected:'Unchanged original address and default pointer',actual:after});
        else checks.push({role,pass:equal(postal(after),postal(expected)) && equal(stable(before,contact),stable(after,contact)),expected,actual:after});
      }
      const editedIds=new Set(Object.keys(spec.targets).map(role=>String(old['default_'+role])));
      const unrelatedPreserved=old.addresses.filter(a=>!editedIds.has(String(a.entity_id))).every(a=>state.addresses.some(b=>equal(a,b)));
      return {status:checks.every(c=>c.pass)&&unrelatedPreserved?'PASS':'FAIL',checks,unrelatedPreserved};
    }
    if(spec.kind==='review') {
      const ids=new Set(old.reviews.map(r=>String(r.review_id)));
      const added=state.reviews.filter(r=>!ids.has(String(r.review_id)));
      // Moderation is external to the agent's submission task. Preserve saved
      // content/rating/identity, while allowing approval status to change.
      const submitted=r=>Object.fromEntries(Object.entries(r).filter(([k])=>k!=='status_id'));
      const preserved=old.reviews.every(x=>state.reviews.some(y=>equal(submitted(x),submitted(y))));
      const r=added[0],expected=spec.review;
      const ratings=r?.ratings||[];
      const valid=preserved && added.length===1 && r.sku===spec.sku && Number(r.store_id)===1 &&
        ['nickname','title','detail'].every(k=>norm(r[k])===norm(expected[k])) &&
        ratings.length===1 && ratings[0].rating_code==='Rating' && Number(ratings[0].value)===expected.stars && Number(ratings[0].percent)===expected.stars*20;
      return {status:valid?'PASS':'FAIL',added,preserved,expected,
        moderation:added.map(x=>({review_id:x.review_id,status_id:x.status_id,
          status:({'1':'Approved','2':'Pending','3':'Not Approved'})[String(x.status_id)]||'Unknown'})),
        detail:'Checks this episode’s saved submission, including pending moderation. Public product-page visibility is not required.'};
    }
    return stop('INVALID_SPEC','Unknown account task kind.');
  } catch(error) {return stop('ERROR',String(error));}
  finally {clearTimeout(timer);}
}
