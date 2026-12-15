"""Fail-closed, deterministic Shopping answer evaluation; no model calls.

This is an opt-in StableWebArena backend, NOT a native WebArena check name.
The reference tree checks exact object keys, unordered complete arrays, bound
fields, Decimal amounts, exact rational arithmetic, and source-bound quotes.
Unknown configuration operators raise instead of silently granting a reward.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[1]
METHOD = 'shopping_structured'
OPERATORS = {'$decimal', '$fraction', '$url', '$quote', '$one_of', '$selection'}


class ConfigurationError(ValueError):
    pass


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def _constant(value):
    raise ValueError(f'Non-finite JSON constant: {value}')


def parse_answer(answer):
    if not isinstance(answer, str) or len(answer) > 1_000_000:
        raise ValueError('Expected a JSON answer string of at most 1 MB.')
    text = answer.strip()
    fence = re.fullmatch(r'```(?:json)?\s*\n([\s\S]*?)\n```', text)
    if fence:
        text = fence.group(1)
    return json.loads(text, object_pairs_hook=_pairs, parse_float=Decimal,
                      parse_constant=_constant)


def _decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError('A monetary amount must be a plain decimal string or number.')
    text = str(value)
    if not re.fullmatch(r'-?\d+(?:\.\d+)?', text):
        raise ValueError('Non-decimal amount.')
    result = Decimal(text)
    if not result.is_finite():
        raise ValueError('Non-finite amount.')
    return result


def _fraction(value):
    if (not isinstance(value, dict) or set(value) != {'numerator', 'denominator'}
            or type(value['denominator']) is not int or value['denominator'] <= 0):
        raise ValueError('Use a decimal numerator and a positive integer denominator.')
    return Fraction(_decimal(value['numerator'])) / value['denominator']


def _quote_text(value):
    value = unicodedata.normalize('NFC', value)
    value = value.translate(str.maketrans({'’': "'", '‘': "'", '“': '"', '”': '"'}))
    return ' '.join(value.split())


def _url(value):
    if not isinstance(value, str):
        raise ValueError('Expected a URL string.')
    u = urlsplit(value)
    if u.username or u.password or u.scheme not in ('http', 'https') or not u.hostname:
        raise ValueError('Invalid product URL.')
    host = 'localhost' if u.hostname in ('localhost', '127.0.0.1') else u.hostname
    return u.scheme, host, u.port, u.path.rstrip('/'), tuple(sorted(parse_qsl(u.query, keep_blank_values=True)))


@lru_cache(maxsize=8)
def _evidence(path, expected_sha):
    # References are repository-local immutable artifacts, not arbitrary files.
    resolved = (ROOT / path).resolve()
    if ROOT not in resolved.parents or not str(path).startswith('data/shopping_structured_'):
        raise ConfigurationError('Evidence path is outside the Shopping artifact directory.')
    raw = resolved.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ConfigurationError('Evidence checksum mismatch; re-audit the reference.')
    return json.loads(raw)['sources']


def validate_reference(node, sources):
    if isinstance(node, dict):
        if any(not isinstance(key,str) for key in node):
            raise ConfigurationError('Non-string reference key.')
        operators = [key for key in node if key.startswith('$')]
        if operators:
            if len(node) != 1 or len(operators) != 1 or operators[0] not in OPERATORS:
                raise ConfigurationError('Unknown or mixed reference operator.')
            op = operators[0]; value = node[op]
            try:
                if op == '$decimal': _decimal(value)
                elif op == '$fraction': _fraction(value)
                elif op == '$url': _url(value)
                elif op == '$one_of':
                    if not isinstance(value, list) or not value: raise ValueError('Empty alternatives.')
                    for item in value: validate_reference(item, sources)
                elif op == '$quote':
                    if not isinstance(value, list) or not value: raise ValueError('Empty quote sources.')
                    for sid in value:
                        source = sources[sid]
                        if not source['text'].strip() or not (source['anchors'] or source.get('allow_any_quote') is True): raise ValueError('Empty evidence.')
                        if any(not a.strip() or _quote_text(a) not in _quote_text(source['text']) for a in source['anchors']):
                            raise ValueError('An evidence anchor is not in its source.')
                elif op == '$selection':
                    if set(value) != {'count', 'pool', 'price_field'} or type(value['count']) is not int or not 0 < value['count'] <= len(value['pool']):
                        raise ValueError('Invalid selection cardinality.')
                    names = [p['url']['$url'] for p in value['pool']]
                    if len(names) != len(set(names)): raise ValueError('Duplicate candidate URL.')
                    for item in value['pool']:
                        validate_reference(item, sources)
                        if value['price_field'] not in item or '$decimal' not in item[value['price_field']]:
                            raise ValueError('Selection price is not typed.')
            except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
                raise ConfigurationError(f'Invalid {op}: {exc}') from exc
        else:
            if any(not isinstance(key, str) for key in node): raise ConfigurationError('Non-string object key.')
            for item in node.values(): validate_reference(item, sources)
    elif isinstance(node, list):
        for item in node: validate_reference(item, sources)
    elif node is not None and type(node) not in (str, int, bool):
        raise ConfigurationError('Use typed Decimal nodes rather than binary floats.')


def validate_structured_eval(evaluation):
    if not isinstance(evaluation, dict) or evaluation.get('eval_types') != [METHOD]:
        raise ConfigurationError('Expected the sole shopping_structured method.')
    if set(evaluation) != {'eval_types','structured_eval'}:
        raise ConfigurationError('Unexpected fields in the structured evaluation wrapper.')
    rule = evaluation.get('structured_eval')
    if not isinstance(rule, dict) or type(rule.get('version')) is not int or rule['version'] != 1 or 'expected' not in rule:
        raise ConfigurationError('Missing structured_eval version or expected tree.')
    if set(rule) - {'version', 'expected', 'evidence'}:
        raise ConfigurationError('Unknown structured rule option.')
    sources = {}
    if 'evidence' in rule:
        evidence = rule['evidence']
        if not isinstance(evidence, dict) or set(evidence) != {'path', 'sha256'}:
            raise ConfigurationError('Invalid evidence artifact descriptor.')
        sources = _evidence(evidence['path'], evidence['sha256'])
    if not isinstance(rule['expected'], dict) or not rule['expected']:
        raise ConfigurationError('A task answer needs a nonempty object reference.')
    validate_reference(rule['expected'], sources)
    return sources


def _matches(value, expected, sources):
    if isinstance(expected, dict):
        if '$decimal' in expected:
            try: return _decimal(value) == _decimal(expected['$decimal'])
            except (ValueError, InvalidOperation): return False
        if '$fraction' in expected:
            try: return _fraction(value) == _fraction(expected['$fraction'])
            except (ValueError, InvalidOperation): return False
        if '$url' in expected:
            try: return _url(value) == _url(expected['$url'])
            except ValueError: return False
        if '$one_of' in expected:
            return any(_matches(value, e, sources) for e in expected['$one_of'])
        if '$quote' in expected:
            if not isinstance(value, str) or not value.strip(): return False
            quote = _quote_text(value)
            return any(quote in _quote_text(sources[sid]['text']) and (sources[sid].get('allow_any_quote') is True or any(_quote_text(a) in quote for a in sources[sid]['anchors'])) for sid in expected['$quote'])
        if '$selection' in expected:
            rule = expected['$selection']
            if not isinstance(value, dict) or set(value) != {'products', 'min_usd', 'max_usd'}: return False
            products = value['products']
            if not isinstance(products, list) or len(products) != rule['count']: return False
            unused = list(rule['pool']); prices = []
            for product in products:
                hit = next((i for i,p in enumerate(unused) if _matches(product,p,sources)),None)
                if hit is None: return False
                item = unused.pop(hit)
                prices.append(_decimal(item[rule['price_field']]['$decimal']))
            return _matches(value['min_usd'],{'$decimal':str(min(prices))},sources) and _matches(value['max_usd'],{'$decimal':str(max(prices))},sources)
        return (isinstance(value, dict) and set(value) == set(expected)
                and all(_matches(value[k],v,sources) for k,v in expected.items()))
    if isinstance(expected, list):
        if not isinstance(value, list) or len(value) != len(expected): return False
        # Match whole records, retaining duplicates only when the reference has
        # distinct records. Swapping an amount between two rows cannot pass.
        unused = list(expected)
        for item in value:
            hit = next((i for i,e in enumerate(unused) if _matches(item,e,sources)),None)
            if hit is None: return False
            unused.pop(hit)
        return True
    return type(value) is type(expected) and value == expected


@dataclass(frozen=True)
class EvaluationResult:
    score: float
    reason: str


def evaluate_answer(answer, evaluation):
    # Configuration errors propagate: a broken evaluator must not look like a
    # wrong model answer, or silently pass through another native check.
    sources = validate_structured_eval(evaluation)
    try:
        parsed = parse_answer(answer)
    except (ValueError, TypeError, RecursionError):
        return EvaluationResult(0.0, 'invalid_json')
    try:
        ok = _matches(parsed, evaluation['structured_eval']['expected'], sources)
    except (ValueError, TypeError, RecursionError, InvalidOperation):
        ok = False
    return EvaluationResult(float(ok), 'match' if ok else 'reference_mismatch')


class StructuredShoppingEvaluator:
    """Train synchronous ABI; no browser is needed for answer-only checks."""
    def __call__(self, trajectory, config_file, page=None, exit_message=None, config_obj=None):
        task = config_obj if config_obj is not None else json.loads(Path(config_file).read_text())
        if task.get('sites') != ['shopping']:
            raise ConfigurationError('This evaluator applies only to Shopping single-site tasks.')
        answer = exit_message if exit_message is not None else trajectory[-1].get('answer')
        return evaluate_answer(answer, task['eval']).score


def evaluator_router(config_file, captioning_fn=None, eval_types=None):
    """Explicit opt-in router. Existing native evaluations retain their router."""
    task = json.loads(Path(config_file).read_text())
    methods = task.get('eval', {}).get('eval_types', [])
    if METHOD in methods:
        if eval_types is not None and eval_types != methods:
            raise ConfigurationError('Cannot partially override a structured task evaluation.')
        if task.get('sites') != ['shopping']:
            raise ConfigurationError('shopping_structured requires sites=[shopping].')
        validate_structured_eval(task['eval'])
        return StructuredShoppingEvaluator()
    from evaluation_harness.evaluators import evaluator_router as native_router
    return native_router(config_file, captioning_fn, eval_types)
