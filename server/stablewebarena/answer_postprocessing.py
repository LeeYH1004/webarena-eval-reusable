"""Template-scoped answer normalization for self-hosted GitLab SSH addresses.

Only explicitly configured GitLab-only tasks using template 329 and allowed
SSH hosts are eligible. Project path, protocol, account, and port are preserved.
"""
import json
import re
import shlex
from urllib.parse import urlsplit


def normalize_answer(answer, config, page_url=None):
    rule = config.get('eval', {}).get('answer_postprocessor')
    if not rule:
        return answer
    if rule.get('name') != 'gitlab_ssh_clone':
        raise ValueError('Unknown answer postprocessor')
    if config.get('sites') != ['gitlab'] or config.get('intent_template_id') != 329:
        raise ValueError('SSH normalization is restricted to GitLab template 329')
    hosts = set(rule.get('allowed_hosts', [])) | {'localhost', '127.0.0.1'}
    # A navigation to an unrelated public site must not expand the allowlist.
    if page_url:
        host = urlsplit(page_url).hostname
        if host and host == urlsplit(config.get('start_url', '')).hostname:
            hosts.add(host)
    text = answer.strip()
    fenced = re.fullmatch(r'```(?:bash|sh|shell)?\s*\n([^\n]+)\n```', text)
    if fenced:
        text = fenced.group(1)
    if '\n' in text or '\r' in text:
        return answer
    try:
        tokens = shlex.split(text)
        if len(tokens) != 3 or tokens[:2] != ['git', 'clone']:
            return answer
        url = urlsplit(tokens[2])
        if (url.scheme != 'ssh' or url.username != 'git' or url.password is not None
                or url.hostname not in hosts or url.port != rule.get('port', 2222)
                or url.query or url.fragment
                or not re.fullmatch(r'/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.git', url.path)):
            return answer
    except ValueError:
        return answer
    return f'git clone ssh://git@localhost:{url.port}{url.path}'


class PostprocessedEvaluator:
    """Wrap Train's synchronous EvaluatorComb ABI with exit_message/config_obj.

    Eval's three-argument evaluator and Slime's async browser worker have
    different interfaces. Async callers should reuse normalize_answer directly.
    """
    def __init__(self, evaluator):
        self.evaluator = evaluator

    def __call__(self, trajectory, config_file, page, exit_message=None, config_obj=None):
        if config_obj is None:
            with open(config_file) as handle:
                config = json.load(handle)
        else:
            config = config_obj
        if config.get('eval', {}).get('answer_postprocessor'):
            answer = exit_message
            if answer is None:
                answer = trajectory[-1]['answer']
            exit_message = normalize_answer(answer, config, getattr(page, 'url', None))
        return self.evaluator(trajectory, config_file, page, exit_message, config)


def evaluator_router(config_file, captioning_fn=None, eval_types=None):
    """Opt-in replacement for the Train WebArena-Lite evaluator router only."""
    from evaluation_harness.evaluators import evaluator_router as upstream_router
    return PostprocessedEvaluator(upstream_router(config_file, captioning_fn, eval_types))
