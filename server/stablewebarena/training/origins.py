"""Bind evaluator code to an explicitly leased Shopping origin, never a prompt."""
import copy
import json
import re
from urllib.parse import urlsplit

CANONICAL = 'http://localhost:8082'


def validate_origin(origin):
    value = urlsplit(origin)
    if (value.scheme not in ('http', 'https') or not value.hostname or value.username
            or value.password or value.path not in ('', '/') or value.query or value.fragment):
        raise ValueError('Expected an HTTP(S) origin without credentials, path or query')
    _ = value.port  # Validate the numeric port.
    return value.scheme + '://' + value.netloc


def bind_url(text, origin):
    origin = validate_origin(origin)
    return re.sub(r'http://(?:localhost|127\.0\.0\.1):8082(?=[/?#\s\"\']|$)', lambda _: origin, text)


def bind_source(source, spec):
    """Only trusted evaluator source; never replace values in answer rules."""
    origin = spec.get('runtime_origin')
    if not origin: return source
    origin = validate_origin(origin)
    value = urlsplit(origin)
    hostname = '[' + value.hostname + ']' if ':' in value.hostname else value.hostname
    port = '' if value.port is None or (value.scheme, value.port) in (('http', 80), ('https', 443)) else str(value.port)
    source = bind_url(source, origin)
    source = re.sub(r"(['\"])(?:localhost|127\.0\.0\.1)\1", lambda _: json.dumps(hostname), source)
    source = re.sub(r"(\bport\s*(?:===|!==|==|!=)\s*)(['\"])8082\2",
                    lambda match: match[1] + json.dumps(port), source)
    return source


def bind_task(task, origin):
    """Return a private bound copy; published JSON and workbook gold stay intact."""
    from stablewebarena import shopping_transactions, shopping_account_state, shopping_order_address
    from stablewebarena import shopping_refund_drafts, shopping_contact_drafts
    result = copy.deepcopy(task)
    origin = validate_origin(origin)
    result['start_url'] = bind_url(result['start_url'], origin)
    result.pop('console_check', None)
    evaluation = result['eval']
    modules = {
        'shopping_transaction': shopping_transactions,
        'shopping_account_state': shopping_account_state,
        'shopping_order_address': shopping_order_address,
        'shopping_refund_draft': shopping_refund_drafts,
        'shopping_contact_draft': shopping_contact_drafts,
    }
    for key, module in modules.items():
        if key in evaluation:
            spec = copy.deepcopy(evaluation[key]); spec['runtime_origin'] = origin
            # Baselines are always captured anew after restoring this lease.
            result['eval'] = module.evaluation(spec)
            return result
    if evaluation.get('reference_url'):
        evaluation['reference_url'] = bind_url(evaluation['reference_url'], origin)
    for check in evaluation.get('program_html', []):
        check['url'] = bind_url(check['url'], origin)
        check['locator'] = bind_source(check['locator'], {'runtime_origin': origin})
    return result
