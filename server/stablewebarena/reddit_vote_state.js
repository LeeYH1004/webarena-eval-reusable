/* StableWebArena Reddit vote evaluator.
 *
 * Training calls this with a private baseline captured after a complete site
 * restore and before the first policy observation.  The public Console helper
 * uses the same code, but stores its review-only baseline in localStorage.
 */
async function redditVoteState(spec, baseline = null, action = 'check', trace = []) {
  const result = {
    status: 'STATE_UNAVAILABLE',
    taskId: String(spec?.task_id || ''),
    targetIds: [],
    states: {},
    scoreDeltas: {},
    traceCount: Array.isArray(trace) ? trace.length : 0,
    reason: null,
  };

  const fail = (reason) => Object.assign(result, {status: 'FAIL', reason});
  const unavailable = (reason) => Object.assign(result, {status: 'STATE_UNAVAILABLE', reason});
  const normalizePath = value => new URL(value, location.origin).pathname.replace(/\/$/, '') || '/';
  const parseScore = value => {
    const match = String(value || '').replace(/,/g, '').match(/-?\d+/);
    return match ? Number(match[0]) : NaN;
  };
  const sortedIds = values => [...values].map(String).sort((a, b) => Number(a) - Number(b));

  async function fetchDocument(path) {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin) throw new Error('CROSS_ORIGIN_TARGET');
    const response = await fetch(url, {credentials: 'same-origin', redirect: 'follow', cache: 'no-store'});
    if (!response.ok) throw new Error('HTTP_' + response.status + '_' + url.pathname);
    const documentValue = new DOMParser().parseFromString(await response.text(), 'text/html');
    if (documentValue.querySelector('input[name="_username"], form[action*="/login"]')) {
      throw new Error('LOGIN_REQUIRED');
    }
    return {doc: documentValue, responseUrl: new URL(response.url)};
  }

  function readSubmission(doc, id, responseUrl, expectedPath = '') {
    const form = doc.querySelector(
      `article.submission form[data-vote-route-value="submission_vote"][data-vote-id-value="${CSS.escape(String(id))}"]`
    );
    if (!form) throw new Error('TARGET_FORM_MISSING_' + id);
    const article = form.closest('article.submission');
    const actionValue = form.getAttribute('action') || '';
    const dataId = form.getAttribute('data-vote-id-value') || '';
    const choice = Number(form.dataset.voteChoiceValue);
    const upvoted = form.classList.contains('vote--user-upvoted');
    const downvoted = form.classList.contains('vote--user-downvoted');
    const consistent = (
      (choice === 1 && upvoted && !downvoted) ||
      (choice === -1 && downvoted && !upvoted) ||
      (choice === 0 && !upvoted && !downvoted)
    );
    const scoreNode = form.querySelector('.vote__net-score') || article?.querySelector('.vote__net-score');
    // Postmill renders a Unicode minus plus an aria-hidden repeated minus in
    // textContent (for example "−1−").  Its synchronized numeric data value is
    // the unambiguous aggregate score used by the same vote controller.
    const score = parseScore(form.dataset.voteScoreValue ?? scoreNode?.textContent);
    const canonicalPath = responseUrl.pathname.replace(/\/$/, '') || '/';
    const identity = actionValue === `/sv/${id}` && dataId === String(id) &&
      form.dataset.voteRouteValue === 'submission_vote' &&
      !!form.querySelector('button[name="choice"].vote__up') &&
      !!form.querySelector('button[name="choice"].vote__down') &&
      (!expectedPath || canonicalPath === normalizePath(expectedPath));
    return {id: String(id), choice, score, upvoted, downvoted, consistent, identity, canonicalPath};
  }

  async function readTarget(target) {
    const path = target.path || `/f/${encodeURIComponent(spec.target_forum || '')}/${target.id}`;
    const fetched = await fetchDocument(path);
    return readSubmission(fetched.doc, String(target.id), fetched.responseUrl, target.path || '');
  }

  async function verifyRanking() {
    if (!spec.ranking_baseline) return null;
    const expected = sortedIds(spec.ranking_baseline.expected_top_ids || []);
    const fetched = await fetchDocument(spec.ranking_baseline.url);
    const actualOrdered = [...fetched.doc.querySelectorAll('article.submission form[data-vote-route-value="submission_vote"]')]
      .map(form => form.dataset.voteIdValue || (form.getAttribute('action') || '').match(/^\/sv\/(\d+)$/)?.[1] || '')
      .filter(Boolean)
      .slice(0, expected.length);
    const expectedOrdered = (spec.ranking_baseline.expected_top_ids || []).map(String);
    if (actualOrdered.length !== expectedOrdered.length || actualOrdered.some((id, index) => id !== expectedOrdered[index])) {
      throw new Error('RANKING_BASELINE_MISMATCH');
    }
    return actualOrdered;
  }

  async function verifyAccount() {
    if (!spec.account) return;
    const fetched = await fetchDocument('/');
    const exact = `/user/${spec.account}`;
    if (!fetched.doc.querySelector(`a[href="${CSS.escape(exact)}"],a[href^="${CSS.escape(exact + '/')}"]`)) {
      throw new Error('WRONG_ACCOUNT');
    }
  }

  async function discoverTargetIds() {
    if (!spec.target_author) return sortedIds((spec.targets || []).map(target => target.id));
    const profilePath = '/user/' + encodeURIComponent(spec.target_author) + '/submissions';
    const ids = [];
    const seen = new Set();
    let next = profilePath;
    while (next) {
      if (seen.has(next) || seen.size >= 100) throw new Error('INVALID_PROFILE_PAGINATION');
      seen.add(next);
      const fetched = await fetchDocument(next);
      for (const article of fetched.doc.querySelectorAll('article.submission')) {
        const form = article.querySelector('form[data-vote-route-value="submission_vote"]');
        const id = form?.dataset.voteIdValue || (form?.getAttribute('action') || '').match(/^\/sv\/(\d+)$/)?.[1];
        const author = (article.querySelector('a[href^="/user/"]')?.textContent || '').trim();
        const forum = (article.querySelector('.submission__forum')?.textContent || '').trim();
        if (id && author === spec.target_author && forum.toLowerCase() === String(spec.target_forum || '').toLowerCase()) ids.push(id);
      }
      const href = fetched.doc.querySelector('a[rel="next"]')?.getAttribute('href') || '';
      if (!href) break;
      const url = new URL(href, location.origin);
      if (url.origin !== location.origin || !url.pathname.startsWith(profilePath)) throw new Error('INVALID_PROFILE_NEXT_PAGE');
      next = url.pathname + url.search;
    }
    return sortedIds(ids);
  }

  try {
    if (!spec || spec.version !== 1 || !spec.task_id || !Array.isArray(spec.targets)) return unavailable('INVALID_SPEC');
    if (!/^https?:$/.test(location.protocol)) return unavailable('INVALID_ORIGIN');
    const targetIds = sortedIds(spec.targets.map(target => target.id));
    result.targetIds = targetIds;
    if (new Set(targetIds).size !== targetIds.length) return unavailable('DUPLICATE_TARGET_ID');

    await verifyAccount();
    await verifyRanking();
    if (spec.require_target_set_exact) {
      const discovered = await discoverTargetIds();
      if (JSON.stringify(discovered) !== JSON.stringify(targetIds)) return fail('TARGET_SET_MISMATCH');
    }

    const states = {};
    for (const target of spec.targets) states[String(target.id)] = await readTarget(target);
    result.states = states;
    if (Object.values(states).some(state => !state.identity || !state.consistent || !Number.isFinite(state.score))) {
      return unavailable('TARGET_STATE_INVALID');
    }

    if (action === 'observe') return Object.assign(result, {status: 'OBSERVED'});
    if (action === 'capture') {
      for (const target of spec.targets) {
        const id = String(target.id);
        if (states[id].choice !== Number(target.initial_choice)) return unavailable('INITIAL_CHOICE_MISMATCH_' + id);
      }
      const captured = {
        version: 1,
        task_id: String(spec.task_id),
        target_ids: targetIds,
        states: Object.fromEntries(targetIds.map(id => [id, {choice: states[id].choice, score: states[id].score}])),
        ranking_ids: spec.ranking_baseline ? spec.ranking_baseline.expected_top_ids.map(String) : null,
      };
      return Object.assign(result, {status: 'BASELINE_CAPTURED', baseline: captured});
    }

    if (!baseline || baseline.version !== 1 || String(baseline.task_id) !== String(spec.task_id)) {
      return unavailable('BASELINE_MISSING_OR_WRONG_TASK');
    }
    if (JSON.stringify(sortedIds(baseline.target_ids || [])) !== JSON.stringify(targetIds)) {
      return unavailable('BASELINE_TARGET_MISMATCH');
    }

    const allowed = new Set(targetIds);
    if (!Array.isArray(trace)) return unavailable('TRACE_UNAVAILABLE');
    if (trace.some(event => event && event.kind === 'submission_vote' && !allowed.has(String(event.id)))) {
      return fail('NON_TARGET_VOTE_REQUEST');
    }
    if (spec.require_no_vote_changes && trace.some(event => event && event.kind === 'submission_vote')) {
      return fail('VOTE_REQUEST_NOT_ALLOWED');
    }

    for (const target of spec.targets) {
      const id = String(target.id);
      const before = baseline.states?.[id];
      const after = states[id];
      if (!before || before.choice !== Number(target.initial_choice)) return unavailable('BASELINE_STATE_INVALID_' + id);
      const expectedDelta = Number(target.final_choice) - Number(target.initial_choice);
      result.scoreDeltas[id] = after.score - before.score;
      if (after.choice !== Number(target.final_choice)) return fail('FINAL_CHOICE_MISMATCH_' + id);
      if (after.score !== before.score + expectedDelta) return fail('SCORE_DELTA_MISMATCH_' + id);
    }
    return Object.assign(result, {status: 'PASS'});
  } catch (error) {
    return unavailable(String(error?.message || error));
  }
}
