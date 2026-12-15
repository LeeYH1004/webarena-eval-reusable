"""Bind Reddit tasks to an evaluator-owned isolated origin."""
import copy
import json
import re
from urllib.parse import urlsplit

from .origins import validate_origin


def bind_reddit_url(text, origin):
    origin = validate_origin(origin)
    return re.sub(r'http://(?:localhost|127\.0\.0\.1):8080(?=[/?#\s"\']|$)', lambda _: origin, str(text))


def bind_reddit_source(source, origin):
    """Bind trusted navigation predicates as well as complete evaluator URLs.

    A literal answer such as ``"8080"`` is data, so only port comparisons
    are rewritten. Published tasks remain canonical; each lease gets a copy.
    """
    origin = validate_origin(origin)
    value = urlsplit(origin)
    hostname = '[' + value.hostname + ']' if ':' in value.hostname else value.hostname
    port = '' if value.port is None or (value.scheme, value.port) in (
        ('http', 80), ('https', 443)
    ) else str(value.port)
    source = bind_reddit_url(source, origin)
    # These literals implement the canonical localhost allowlist in evaluator
    # source, never in the task intent or string-match reference answers.
    source = re.sub(r"(['\"])(?:localhost|127\.0\.0\.1)\1", lambda _: json.dumps(hostname), source)
    source = re.sub(r"(\bport\s*(?:===|!==|==|!=)\s*)(['\"])8080\2",
                    lambda match: match[1] + json.dumps(port), source)
    source = re.sub(r"(\bprotocol\s*(?:===|!==|==|!=)\s*)(['\"])http:\2",
                    lambda match: match[1] + json.dumps(value.scheme + ':'), source)
    return source


def _bind_value(value, origin):
    if isinstance(value, str):
        return bind_reddit_url(value, origin)
    if isinstance(value, list):
        return [_bind_value(item, origin) for item in value]
    if isinstance(value, dict):
        return {key: _bind_value(item, origin) for key, item in value.items()}
    return value


def bind_reddit_task(task, origin):
    result = copy.deepcopy(task)
    origin = validate_origin(origin)
    result['start_url'] = bind_reddit_url(result['start_url'], origin)
    result.pop('console_check', None)
    config = result['eval']
    config['stablewebarena_reddit_vote_baseline'] = None
    for key in ('reference_answers', 'reference_answer_raw_annotation'):
        if key in config:
            config[key] = _bind_value(config[key], origin)
    for target in config.get('program_html', []):
        target['url'] = bind_reddit_url(target['url'], origin)
        target['locator'] = bind_reddit_source(target['locator'], origin)
    if config.get('reference_url'):
        config['reference_url'] = bind_reddit_url(config['reference_url'], origin)
    return result
