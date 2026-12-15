({fixed}) => {
  const status=performance.getEntriesByType('navigation')[0]?.responseStatus;
  if(status>=400)return {error:'HTTP_'+status};
  const visible=e=>e.getClientRects().length&&getComputedStyle(e).display!=='none'&&getComputedStyle(e).visibility!=='hidden';
  if([...document.querySelectorAll('#login-form,[name="login[username]"]')].some(visible))return {error:'LOGIN_REQUIRED'};
  // Detect Magento's terminal error UI before the generic Ajax/loading gate.
  // Some error routes otherwise leave jQuery busy forever and turn an invalid
  // policy navigation into a 60-second infrastructure timeout.
  const bodyText=document.body?.innerText||'';
  if(bodyText.includes('Something went wrong.')||bodyText.includes('A technical problem with the server created an error.'))return {error:'PAGE_ERROR'};
  // Magento's global Ajax counters can remain non-zero after the useful DOM
  // is fully rendered (and on a few error responses).  They are therefore not
  // a sound readiness signal for deterministic evaluation.  A complete
  // document with no visible loading mask is safe to inspect.
  if(document.readyState!=='complete'||[...document.querySelectorAll('.loading-mask')].some(visible))return false;
  if(fixed){const path=new URL(fixed).pathname;
   if(/\/admin\/catalog\/product\/edit\//.test(path)&&!(document.querySelector('[name="product[sku]"]')?.value&&document.querySelector('[name="product[status]"]')))return false;
   if(/\/admin\/cms\/page\/edit\//.test(path)&&!document.querySelector('input[name="title"]')?.value)return false;
  }
  return {ready:true};
 }
