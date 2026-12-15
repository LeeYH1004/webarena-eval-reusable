"""Reject missing or fail-open evaluation configs before Shopping task export.

This validates the native WebArena schema, not whether its gold or behavioral
assertions are correct. A successful validation is never runtime verification.
"""


def require_native_shopping_eval(evaluation):
    if not isinstance(evaluation, dict):
        raise ValueError('Shopping evaluation is missing; task export is blocked.')
    methods = evaluation.get('eval_types')
    allowed = {'string_match', 'url_match', 'program_html'}
    if (not isinstance(methods, list) or not methods or
            any(not isinstance(m, str) or m not in allowed for m in methods) or
            len(set(methods)) != len(methods)):
        raise ValueError('Expected a nonempty list of supported native evaluation methods.')
    text_checks = {'exact_match', 'must_include', 'must_exclude', 'one_of', 'required_values', 'fuzzy_match'}
    html_checks = {'exact_match', 'must_include', 'must_exclude', 'required_values', 'fuzzy_match'}

    def checks(value, permitted, exactly_one=False, allow_native_na=False):
        if not isinstance(value, dict) or not value:
            raise ValueError('Empty reference checks would silently pass the native evaluator.')
        if any(k not in permitted for k in value):
            raise ValueError('Unknown check names are ignored by the native string evaluator.')
        if exactly_one and len(value) != 1:
            raise ValueError('Native HTML evaluation executes only the first matching check kind.')
        for key, reference in value.items():
            # Native StringEvaluator explicitly handles scalar fuzzy_match=N/A
            # before its normal list-reference path. Preserve that legacy
            # branch; arbitrary scalar references and HTML checks still fail.
            if allow_native_na and key == 'fuzzy_match' and reference == 'N/A':
                continue
            if key == 'exact_match':
                if not isinstance(reference, (str, int)) or isinstance(reference, bool) or reference == '':
                    raise ValueError('exact_match needs a concrete string or integer.')
            elif (not isinstance(reference, list) or not reference or
                  any(not isinstance(v, str) or not v for v in reference)):
                raise ValueError(f'{key} needs a nonempty list of concrete strings.')

    if 'string_match' in methods:
        checks(evaluation.get('reference_answers'), text_checks, allow_native_na=True)
    if 'url_match' in methods:
        if not isinstance(evaluation.get('reference_url'), str) or not evaluation['reference_url']:
            raise ValueError('url_match needs a concrete nonempty reference_url.')
        if evaluation.get('url_note', 'EXACT') not in ('EXACT', 'GOLD in PRED'):
            raise ValueError('Unsupported native URL matching rule.')
    if 'program_html' in methods:
        targets = evaluation.get('program_html')
        if not isinstance(targets, list) or not targets:
            raise ValueError('An empty program_html list silently passes without checking anything.')
        for target in targets:
            if (not isinstance(target, dict) or not isinstance(target.get('url'), str) or not target['url'] or
                    not isinstance(target.get('locator'), str)):
                raise ValueError('Every native HTML target needs url, locator and required_contents.')
            locator = target['locator']
            if locator and not locator.startswith(('document.', '[...document.', 'lambda:', 'func:')):
                raise ValueError('Unsupported native HTML locator.')
            checks(target.get('required_contents'), html_checks, exactly_one=True)
    return evaluation


def require_exportable_shopping_task(task, evaluator_backend='native'):
    if not isinstance(task, dict) or task.get('sites') != ['shopping']:
        raise ValueError('This export guard applies only to Shopping single-site tasks.')
    methods=(task.get('eval') or {}).get('eval_types',[])
    if 'shopping_structured' in methods:
        if evaluator_backend != 'stablewebarena':
            raise ValueError('shopping_structured requires the explicit StableWebArena backend; native WebArena/Slime dispatch does not support it.')
        from .shopping_structured_evaluation import validate_structured_eval
        validate_structured_eval(task['eval'])
    else:
        require_native_shopping_eval(task.get('eval'))
        evaluation = task.get('eval') or {}
        if evaluation.get('shopping_contact_draft'):
            from .shopping_contact_drafts import evaluation as contact_evaluation
            spec=evaluation['shopping_contact_draft']
            if str(task.get('task_id'))!=spec['task_id'] or evaluation!=contact_evaluation(spec):
                raise ValueError('Contact draft metadata and executable checks disagree.')
            if evaluator_backend!='stablewebarena':
                raise ValueError('Contact draft tasks require the StableWebArena submission guard.')
        if evaluation.get('shopping_order_address'):
            from .shopping_order_address import validate_spec, evaluation as order_address_evaluation
            spec=evaluation['shopping_order_address'];baseline=evaluation.get('shopping_order_address_baseline')
            validate_spec(spec)
            if not baseline or str(task.get('task_id'))!=spec['task_id'] or baseline.get('task_id')!=spec['task_id']:
                raise ValueError('Order-address tasks require a private per-episode prepare_task snapshot.')
            if evaluation!=order_address_evaluation(spec,baseline):
                raise ValueError('Order-address metadata and executable checks disagree.')
        if evaluation.get('shopping_refund_draft'):
            from .shopping_refund_drafts import evaluation as draft_evaluation
            if evaluation != draft_evaluation(evaluation['shopping_refund_draft']):
                raise ValueError('Refund facts and executable draft checks disagree.')
            if evaluator_backend != 'stablewebarena':
                raise ValueError('Draft tasks require the StableWebArena submission guard; a standalone native content check cannot prove no submission.')
        if evaluation.get('shopping_account_state'):
            from .shopping_account_state import validate_spec, evaluation as account_evaluation
            spec = evaluation['shopping_account_state']
            baseline = evaluation.get('shopping_account_baseline')
            validate_spec(spec)
            if not baseline or str(task.get('task_id')) != spec['task_id'] or baseline.get('task_id') != spec['task_id']:
                raise ValueError('Account tasks require a private per-episode prepare_task snapshot.')
            if evaluation != account_evaluation(spec, baseline):
                raise ValueError('Account metadata and executable evaluator disagree.')
        if evaluation.get('shopping_transaction'):
            from .shopping_transactions import validate_spec, evaluation as transaction_evaluation
            spec = evaluation['shopping_transaction']
            baseline = evaluation.get('shopping_episode_baseline')
            validate_spec(spec)
            if not baseline or str(task.get('task_id')) != spec['task_id'] or baseline.get('task_id') != spec['task_id']:
                raise ValueError('Shopping transactions require prepare_task before each episode; an unprepared template is not a training task.')
            if evaluation != transaction_evaluation(spec, baseline):
                raise ValueError('Transaction metadata and executable evaluator disagree; regenerate with prepare_task.')
    return task
