"""One isolated WebArena episode for webarena_eval_scheduler.py."""
from __future__ import annotations

import argparse
from email.utils import parsedate_to_datetime
import fcntl
import asyncio
import collections
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, urljoin

from openai import AsyncOpenAI
from playwright.async_api import async_playwright
from webarena_ate_login import login_site, open_task_page
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from stablewebarena.training.evaluation import evaluate
from stablewebarena.training.admin_evaluation import bind_admin, evaluate_admin
from stablewebarena.training.admin_guards import AsyncPageBuilderGuard, AsyncReportDraftGuard
from stablewebarena.training.origins import bind_task, bind_url
from stablewebarena.training.reddit_origins import bind_reddit_task
from stablewebarena.shopping_episode import BASELINE_KEYS, ShoppingEpisodePreparation
from stablewebarena.reddit_episode import (
    RedditSnapshotEpisodePreparation, RedditVoteEpisodePreparation,
)
from stablewebarena.shopping_refund_drafts import AsyncDraftSubmissionGuard
from stablewebarena.training.admin_workflow import PageBuilderClickObserver

ACCOUNT = os.environ.get("ATE_ACCOUNT", "custom-user-1000057343")
TEMPLATES = {
    "gitlab": "webarenacurriculum-gitlabbase",
    "reddit": "webarenacurriculum-redditbase",
    "shopping": "webarenacurriculum-shoppingbase",
    "shopping_admin": "webarenacurriculum-shopping-adminbase",
}
TAGS = {
    "gitlab": "webarenacurriculum-gitlabbase-tag",
    "reddit": "webarenacurriculum-redditbase-tag",
    "shopping": "webarenacurriculum-shoppingbase-tag",
    "shopping_admin": "webarenacurriculum-shopping-adminbase-tag",
}
SITE_ORIGINS = {"gitlab": "http://metis.lti.cs.cmu.edu:9001", "reddit": "http://localhost:8080", "shopping": "http://localhost:8006", "shopping_admin": "http://localhost:8002"}
SITE_PROXY_ORIGINS = {"gitlab": "http://localhost:9001", "reddit": "http://localhost:8080", "shopping": "http://localhost:8006", "shopping_admin": "http://localhost:8002"}
ROOT = Path(__file__).resolve().parents[1]
# Minimal vendored IANA timezone data for slim worker images without tzdata.
from zoneinfo import TZPATH, reset_tzpath
_vendored_zoneinfo = ROOT / "benchmark_dev/runtime/zoneinfo"
if _vendored_zoneinfo.is_dir():
    reset_tzpath([str(_vendored_zoneinfo), *TZPATH])
TASK_ROOT = ROOT / "config_files/wa/train_webarena_lite_curriculum"
TRAINING_MANIFEST = TASK_ROOT / "training_manifest.json"


async def resolve_admin_click(page, action):
    if action.get("action") != "click" or not action.get("selector"):
        return None
    return page.locator(action["selector"]).first


def site_name(raw):
    value = raw.replace("-", "_").lower()
    if value in ("shopping_admin", "admin"):
        return "shopping_admin"
    for key in ("gitlab", "reddit", "shopping"):
        if key in value:
            return key
    raise ValueError("Unknown WebArena site: " + raw)


def ate(*args):
    proc = subprocess.run(["kubectl-ate", *args], text=True, capture_output=True)
    if proc.returncode:
        raise RuntimeError("kubectl-ate failed: " + " ".join(args) + "\n" + proc.stderr + proc.stdout)
    return proc.stdout + proc.stderr


def actor_names(text):
    return set(re.findall(r"[a-z][a-z0-9-]{7,}", text))


def create_actor(site):
    lock_path = Path('benchmark_dev/results/actor_create.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = actor_names(ate('get', 'actor', '-a', ACCOUNT))
        output = ate('create', 'actor', '-a', ACCOUNT, '--template', TEMPLATES[site], '--tag', TAGS[site])
        after = actor_names(ate('get', 'actor', '-a', ACCOUNT))
        created = sorted(after - before)
        if len(created) != 1:
            raise RuntimeError('Cannot identify newly created actor. create output: ' + output)
        return created[0]


def delete_actor(name):
    ate("delete", "actor", "-a", ACCOUNT, name, "--any-state")


def local_url(url, site):
    parsed = urlparse(url)
    if not parsed.scheme:
        raise ValueError("Invalid task start_url: " + url)
    suffix = parsed.path or "/"
    if parsed.query:
        suffix += "?" + parsed.query
    if parsed.fragment:
        suffix += "#" + parsed.fragment

    return SITE_ORIGINS[site] + suffix


def local_start_urls(value, site):
    """Rebase each URL separately; never treat '|AND|' as part of a URL path."""
    parts = [part.strip() for part in str(value).split(" |AND| ") if part.strip()]
    if not parts:
        raise ValueError("Task has no usable start_url")
    return " |AND| ".join(local_url(part, site) for part in parts)


def load_manifest_entry(task_path, site):
    path = Path(task_path).resolve()
    try:
        relative = path.relative_to(TASK_ROOT.resolve()).as_posix()
    except ValueError as exc:
        raise RuntimeError("Task config is outside the WebArena training manifest") from exc
    manifest = json.loads(TRAINING_MANIFEST.read_text(encoding="utf-8"))
    matches = [entry for entry in manifest.get("tasks", {}).values()
               if entry.get("platform") == site and entry.get("config_file") == relative]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one manifest entry for {site}:{relative}; found {len(matches)}")
    entry = matches[0]
    if entry.get("blocked_reasons"):
        raise RuntimeError("Task is blocked by the training manifest: " + ", ".join(entry["blocked_reasons"]))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != entry.get("sha256"):
        raise RuntimeError("Task config hash differs from the training manifest; refusing to score a changed task")
    return entry


async def prepare_admin_task(task, entry):
    """Apply the same dynamic-date/fixture preparation as the Admin runtime."""
    setup = entry.get("setup") or {}
    runtime_name = setup.get("runtime_file")
    if not runtime_name:
        return task
    runtime_path = (TASK_ROOT / runtime_name).resolve()
    if not runtime_path.is_relative_to(TASK_ROOT.resolve()):
        raise RuntimeError("Admin runtime metadata path escaped the task catalog")
    raw = runtime_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != setup.get("runtime_sha256"):
        raise RuntimeError("Admin runtime metadata hash differs from the training manifest")
    runtime = json.loads(raw)
    if runtime.get("snapshot_id") != setup.get("snapshot_id"):
        raise RuntimeError("Admin task snapshot metadata does not match its runtime manifest")
    task_id = str(entry.get("display_task_id", entry.get("task_id")))
    needs_dynamic_date = "__EPISODE_SAVE_DATE__" in json.dumps(task.get("eval", {}))
    needs_fixture = task_id in runtime.get("fixtures", {})
    argv_text = os.environ.get("WEBARENA_ADMIN_SQL_ARGV", "")
    if needs_fixture and not argv_text:
        raise RuntimeError("Admin task requires a per-episode SQL fixture; configure WEBARENA_ADMIN_SQL_ARGV for the isolated actor")
    if argv_text:
        try:
            argv = json.loads(argv_text)
        except json.JSONDecodeError as exc:
            raise RuntimeError("WEBARENA_ADMIN_SQL_ARGV must be a JSON array of mysql argv strings") from exc
        if not isinstance(argv, list) or not argv or any(not isinstance(item, str) or not item for item in argv):
            raise RuntimeError("WEBARENA_ADMIN_SQL_ARGV must be a non-empty JSON array of strings")
        from stablewebarena.training.admin_backend import SQLSession
        from stablewebarena.training.admin_preparation import prepare_admin
        async with SQLSession(argv) as sql:
            task = await prepare_admin(task, task_id, runtime, sql)
    elif needs_dynamic_date:
        # Only the evaluator-owned date token is filled. It never enters the model prompt.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        zone = runtime.get("timezone")
        if not zone:
            raise RuntimeError("Admin runtime is missing the timezone required for this task")
        day = datetime.now(ZoneInfo(zone)).strftime("%Y-%m-%d")
        for target in task.get("eval", {}).get("program_html", []):
            target["locator"] = target["locator"].replace("__EPISODE_SAVE_DATE__", day)
        task["_private_preparation"] = {"save_date": day, "timezone": zone}
    return task


def json_line(path, value):
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(value, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def needs_semantic_judge(task):
    config = task.get("eval") or {}
    if "fuzzy_match" in (config.get("reference_answers") or {}):
        return True
    return any(
        "fuzzy_match" in (target.get("required_contents") or {})
        for target in config.get("program_html", [])
    )


def clip_middle(value, max_chars):
    value = str(value)
    if len(value) <= max_chars:
        return value
    marker = "\n...[middle of page omitted]...\n"
    side = max(1, (max_chars - len(marker)) // 2)
    return value[:side] + marker + value[-side:]


async def webarena_semantic_judge(client, *, intent, prediction, reference, note=""):
    message = (
        "Grade a WebArena answer against the reference. Allow paraphrases, but require the same facts. "
        "The literal answer N/A means the task is not achievable. Use the note only as grading guidance.\n"
        f"Question: {intent}\nReference: {reference}\nGrading note: {note}\nStudent answer: {prediction}\n"
        'Return exactly one JSON object: {"verdict":"correct"}, '
        '{"verdict":"incorrect"}, or {"verdict":"partially_correct"}. '
        "Do not add any explanation or other fields."
    )
    response = await client.chat.completions.create(
        model=os.environ["LLM_MODEL"],
        messages=[
            {"role": "system", "content": "You are a helpful assistant"},
            {"role": "user", "content": message},
        ],
        temperature=0,
        max_tokens=768,
        top_p=1.0,
    )
    verdict = (response.choices[0].message.content or "").strip().lower()
    parsed = None
    for candidate in re.findall(r"\{[^{}]*\}", verdict):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("verdict") in ("correct", "incorrect", "partially_correct"):
            parsed = value["verdict"]
            break
    if parsed is None:
        if re.search(r"\bpartially[ _-]+correct\b", verdict):
            parsed = "partially_correct"
        elif re.search(r"\bincorrect\b", verdict):
            parsed = "incorrect"
        elif re.search(r"\bcorrect\b", verdict):
            parsed = "correct"
    if parsed is None:
        raise RuntimeError("DeepSeek semantic judge returned no recognized verdict")
    return parsed == "correct"


async def run(args):
    task_path = Path(args.task_config).resolve()
    task = json.loads(task_path.read_text(encoding="utf-8"))
    sites = task.get("sites") or [args.site]
    if len(sites) != 1:
        raise ValueError("This driver requires one site per actor: " + str(sites))
    site = site_name(sites[0])
    entry = load_manifest_entry(task_path, site)
    setup = entry.get("setup") or {}
    if site == "shopping_admin":
        task = bind_admin(task, SITE_ORIGINS[site])
    elif site == "shopping":
        task = bind_task(task, SITE_ORIGINS[site])
    elif site == "reddit":
        task = bind_reddit_task(task, SITE_ORIGINS[site])
    if not args.actor:
        raise ValueError("This remote driver requires an actor created and resumed by the Mac controller")
    if not task.get("start_url"):
        raise ValueError("Task has no start_url")
    limit = None if args.step_limit == "unlimited" else int(args.step_limit)
    output = Path("benchmark_dev/results/episodes") / args.run_id / args.model / args.step_limit / site / args.task_id
    output.mkdir(parents=True, exist_ok=True)
    private_dir = output / ("attempt-" + str(args.attempt) + "-private")
    private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(private_dir, 0o700)
    prepared_path = private_dir / "prepared_task.json"
    trace = output / ("attempt-" + str(args.attempt) + ".jsonl")
    trace_started = False
    actor = args.actor
    created = True
    deleted = False
    score = None
    steps = 0
    error = None
    route_debug = []
    answer = ""
    started = time.monotonic()
    preparation_seconds = 0.0
    model_api_seconds = 0.0
    browser_action_seconds = 0.0
    scoring_seconds = 0.0
    login_performed = False
    site_5xx = []
    try:
        client = AsyncOpenAI(base_url=args.model_url, api_key=os.environ.get("SGLANG_API_KEY", "EMPTY"))
        judge_client = None
        if needs_semantic_judge(task):
            required = ("OPENAI_API_KEY", "LLM_MODEL", "LLM_BASE_URL")
            missing = [name for name in required if not os.environ.get(name)]
            if missing:
                raise RuntimeError("WebArena semantic judge configuration missing: " + ", ".join(missing))
            judge_client = AsyncOpenAI(
                api_key=os.environ["OPENAI_API_KEY"],
                base_url=os.environ["LLM_BASE_URL"],
                timeout=120,
            )
        if judge_client is not None:
            async def score_semantic_judge(**kwargs):
                return await webarena_semantic_judge(judge_client, **kwargs)
        else:
            score_semantic_judge = None
        prep_started = time.monotonic()
        if site == "shopping_admin":
            task = await prepare_admin_task(task, entry)
        preparation_seconds += time.monotonic() - prep_started
        async with async_playwright() as playwright:
            browser_env = os.environ.copy()
            browser_libs = ROOT / "benchmark_dev/runtime/browser-libs"
            lib_dirs = (
                browser_libs / "usr/lib/x86_64-linux-gnu",
                browser_libs / "lib/x86_64-linux-gnu",
                browser_libs / "usr/lib",
                browser_libs / "lib",
            )
            existing_ld = browser_env.get("LD_LIBRARY_PATH", "")
            browser_env["LD_LIBRARY_PATH"] = os.pathsep.join(
                [str(p) for p in lib_dirs] + ([existing_ld] if existing_ld else [])
            )
            browser_env["PLAYWRIGHT_BROWSERS_PATH"] = str(ROOT / "benchmark_dev/runtime/playwright-browsers")
            fontconfig_dir = browser_libs / "etc/fonts"
            fontconfig_file = fontconfig_dir / "fonts.conf"
            font_cache = ROOT / "benchmark_dev/runtime/fontconfig-cache"
            font_cache.mkdir(parents=True, exist_ok=True)
            if not fontconfig_file.is_file():
                fontconfig_dir.mkdir(parents=True, exist_ok=True)
                fontconfig_file.write_text(
                    "<fontconfig>\n"
                    f"  <dir>{browser_libs / 'usr/share/fonts'}</dir>\n"
                    f"  <cachedir>{font_cache}</cachedir>\n"
                    "</fontconfig>\n",
                    encoding="utf-8",
                )
            browser_env["FONTCONFIG_PATH"] = str(fontconfig_dir)
            browser_env["FONTCONFIG_FILE"] = str(fontconfig_file)
            browser_env.pop("FONTCONFIG_SYSROOT", None)
            alsa_config = browser_libs / "usr/share/alsa/alsa.conf"
            if alsa_config.is_file():
                browser_env["ALSA_CONFIG_PATH"] = str(alsa_config)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                cdp_port = probe.getsockname()[1]
            browser = await playwright.chromium.launch(
                headless=True, env=browser_env,
                args=[f"--remote-debugging-port={cdp_port}"],
            )
            context = await browser.new_context(
                record_video_dir=str(output),
                # Chromium may follow a fulfilled 302 without re-entering the
                # route callback. Keep the actor header on those browser-level
                # redirects so ATE can still resolve the sandbox.
                extra_http_headers={"ate-target-actor": ACCOUNT + "/" + actor},
            )
            async def route_ate(route):
                req = route.request
                parsed = urlparse(req.url)
                router_host = urlparse(args.router_url).hostname
                site_origin = urlparse(SITE_ORIGINS[site])
                headers = dict(req.headers)
                if req.resource_type == "document" and len(route_debug) < 20:
                    route_debug.append(f"request {req.method} {req.url}")
                try:
                    aliases = {
                        "shopping_admin": {"luma.com", "www.luma.com"},
                        "shopping": {"onestopmarket.com", "www.onestopmarket.com"},
                        "reddit": {"reddit.com", "www.reddit.com"},
                        "gitlab": {"gitlab.com", "www.gitlab.com"},
                    }[site]
                    exact_site_origin = (
                        parsed.hostname == site_origin.hostname and parsed.port == site_origin.port
                    )
                    local_alias = (
                        parsed.hostname in ("localhost", "127.0.0.1")
                        and parsed.port == site_origin.port
                    )
                    canonical_alias = parsed.hostname in aliases and parsed.port in (None, 80)
                    if not (exact_site_origin or local_alias or canonical_alias or parsed.hostname == router_host):
                        headers.pop("ate-target-actor", None)
                        await route.continue_(headers=headers)
                        return
                    if req.method == "POST" and "loginPost" in (parsed.path or "") and len(route_debug) < 20:
                        from http.cookies import SimpleCookie
                        request_cookies = SimpleCookie()
                        request_cookies.load(headers.get("cookie", ""))
                        route_debug.append("login_post_cookie_names=" + ",".join(sorted(request_cookies.keys())))
                    headers["ate-target-actor"] = ACCOUNT + "/" + actor
                    headers["host"] = site_origin.netloc
                    target = args.router_url.rstrip("/") + (parsed.path or "/")
                    if parsed.query:
                        target += "?" + parsed.query
                    response = await route.fetch(url=target, headers=headers, max_redirects=0)
                    if req.resource_type == "document" and len(route_debug) < 20:
                        route_debug.append(f"response {response.status} location={response.headers.get('location', '')}")
                    from http.cookies import SimpleCookie
                    for item in response.headers_array:
                        if item["name"].lower() != "set-cookie":
                            continue
                        jar = SimpleCookie()
                        jar.load(item["value"])
                        for name, morsel in jar.items():
                            domain = morsel["domain"].lstrip(".").lower()
                            router_cookie = domain.endswith("atenet-router.ate-system.svc.cluster.local")
                            site_cookie = (not domain or domain == site_origin.hostname
                                           or domain in aliases
                                           or any(domain.endswith("." + alias) for alias in aliases))
                            if not (router_cookie or site_cookie):
                                continue
                            cookie_domain = site_origin.hostname
                            cookie_path = morsel["path"] or "/"
                            expiry = None
                            max_age = morsel["max-age"].strip()
                            if max_age:
                                try:
                                    expiry = time.time() + int(max_age)
                                except ValueError:
                                    pass
                            if expiry is None and morsel["expires"]:
                                try:
                                    expiry = parsedate_to_datetime(morsel["expires"]).timestamp()
                                except (TypeError, ValueError, OverflowError):
                                    pass
                            # Preserve browser deletion semantics. Without this,
                            # Magento's form_key=deleted; Max-Age=0 response is
                            # incorrectly stored as a live cookie across episodes.
                            if expiry is not None and expiry <= time.time():
                                for cookie_host in {cookie_domain, "localhost"}:
                                    await context.clear_cookies(
                                        name=name, domain=cookie_host, path=cookie_path
                                    )
                                if req.resource_type == "document" and len(route_debug) < 20:
                                    route_debug.append(f"delete_cookie {name} source_domain={domain or '<host-only>'} mapped=true")
                                continue
                            cookie = {"name": name, "value": morsel.value,
                                      "domain": cookie_domain, "path": cookie_path}
                            if expiry is not None:
                                cookie["expires"] = expiry
                            # A host-only Set-Cookie returned by the ATE router
                            # is otherwise scoped to the internal router origin.
                            # Rebind it to the browser's site alias explicitly.
                            if req.resource_type == "document" and len(route_debug) < 20:
                                route_debug.append(f"set_cookie {name} source_domain={domain or '<host-only>'} mapped=true")
                            if morsel["secure"]: cookie["secure"] = True
                            if morsel["httponly"]: cookie["httpOnly"] = True
                            if morsel["samesite"]: cookie["sameSite"] = morsel["samesite"].capitalize()
                            await context.add_cookies([cookie])
                            # Redirect-follow requests can bypass Playwright's route
                            # callback and land on the loopback ATE proxy. Mirror the
                            # router cookie to localhost so those requests carry the
                            # authenticated session too (especially for GitLab).
                            if site_origin.hostname != "localhost":
                                proxy_cookie = dict(cookie)
                                proxy_cookie["domain"] = "localhost"
                                await context.add_cookies([proxy_cookie])
                    location = response.headers.get("location", "")
                    if location.startswith("/"):
                        location = SITE_PROXY_ORIGINS[site].rstrip("/") + location
                        await route.fulfill(response=response, headers={"location": location})
                    elif location:
                        redirect = urlparse(location)
                        if redirect.hostname == router_host or redirect.hostname in (
                            "localhost", "127.0.0.1", "metis.lti.cs.cmu.edu", *aliases
                        ):
                            location = SITE_PROXY_ORIGINS[site].rstrip("/") + (redirect.path or "/")
                            if redirect.query:
                                location += "?" + redirect.query
                            if redirect.fragment:
                                location += "#" + redirect.fragment
                            await route.fulfill(response=response, headers={"location": location})
                        else:
                            await route.fulfill(response=response)
                    else:
                        await route.fulfill(response=response)
                except Exception as route_exc:
                    if len(route_debug) < 20:
                        route_debug.append(f"route_error {req.method} {req.url}: {type(route_exc).__name__}: {route_exc}")
                    try:
                        await route.abort()
                    except Exception:
                        pass
            await context.route("**/*", route_ate)
            def record_response(response):
                request = response.request
                if response.status >= 500 and request.resource_type == "document":
                    parsed = urlparse(response.url)
                    if parsed.hostname == urlparse(SITE_ORIGINS[site]).hostname:
                        site_5xx.append({"status": response.status, "url": response.url[:500]})
            context.on("response", record_response)
            report_guard = None
            page_builder_guard = None
            page_builder_observer = None
            draft_guard = None
            if site == "shopping_admin":
                if task.get("eval", {}).get("report_draft_guard"):
                    report_guard = await AsyncReportDraftGuard(
                        context, task["eval"]["report_draft_guard"]
                    ).install()
                if task.get("eval", {}).get("page_builder_workflow"):
                    page_builder_guard = AsyncPageBuilderGuard(
                        context, task["eval"]["page_builder_workflow"]
                    )
                    page_builder_observer = PageBuilderClickObserver(resolve_admin_click)
            if site == "shopping" and (task.get("eval", {}).get("shopping_refund_draft")
                                        or task.get("eval", {}).get("shopping_contact_draft")):
                draft_guard = await AsyncDraftSubmissionGuard(
                    context, SITE_ORIGINS[site]
                ).install()
            page = await context.new_page()
            page.on("requestfailed", lambda req: route_debug.append(f"request_failed {req.url}: {req.failure}") if len(route_debug) < 40 else None)
            try:
                if setup.get("viewport_size"):
                    await page.set_viewport_size(setup["viewport_size"])
                task_url = local_start_urls(task["start_url"], site)
                gate = None
                prepared = task
                if site == "reddit" and "stablewebarena_reddit_vote_set" in task.get("eval", {}):
                    prep_started = time.monotonic()
                    login_performed = await login_site(page, site)
                    gate = RedditVoteEpisodePreparation(
                        page, task, prepared_path, isolated_site=True, timeout_s=180
                    )
                    receipt = await gate.wait_ready()
                    if receipt.get("status") != "BASELINE_CAPTURED":
                        raise RuntimeError("Reddit vote baseline was not captured")
                    prepared = gate.prepared_task
                    await open_task_page(page, site, task_url)
                    gate.claim_for(task, context)
                    preparation_seconds += time.monotonic() - prep_started
                else:
                    prep_started = time.monotonic()
                    # Match WebArena's pre-created authenticated storage state:
                    # visit each canonical sign-in entry before opening the task.
                    login_performed = await login_site(page, site)
                    login_performed = (await open_task_page(page, site, task_url)) or login_performed
                    if site == "shopping":
                        if setup.get("expand_review_form"):
                            form = page.locator("#review-form")
                            if not await form.is_visible():
                                await page.locator('a[href="#reviews"]').first.click(timeout=15000)
                            await form.wait_for(state="visible", timeout=30000)
                            if await form.locator("#summary_field").input_value() or await form.locator("#review_field").input_value():
                                raise RuntimeError("Review title/body did not start blank in the isolated episode")
                        if setup.get("initial_menu_state") == "collapsed":
                            await page.mouse.move(0, 0)
                        if any(key in task.get("eval", {}) for key in BASELINE_KEYS):
                            initializer = None
                            if task["eval"].get("shopping_transaction"):
                                seed = []
                                for product in setup.get("seed_products", []):
                                    product = dict(product)
                                    product["url"] = bind_url(product["url"], SITE_ORIGINS[site])
                                    seed.append(product)
                                initializer = {"task": task, "seed": seed,
                                               "initial_checkout_step": setup.get("initial_checkout_step")}
                            gate = ShoppingEpisodePreparation(
                                page, task, prepared_path, isolated_site=True,
                                entry=initializer, timeout_s=180,
                            )
                            receipt = await gate.wait_ready()
                            if receipt.get("status") != "BASELINE_CAPTURED":
                                raise RuntimeError("Shopping task baseline was not captured")
                            prepared = gate.prepared_task
                            gate.claim_for(task, context)
                    elif site == "reddit" and task.get("require_reset"):
                        gate = RedditSnapshotEpisodePreparation(
                            page, task, prepared_path, isolated_site=True
                        )
                        receipt = await gate.wait_ready()
                        if receipt.get("status") != "BASELINE_CAPTURED":
                            raise RuntimeError("Reddit mutation baseline was not captured")
                        prepared = gate.prepared_task
                        gate.claim_for(task, context)
                    preparation_seconds += time.monotonic() - prep_started
                print(f"[ATE auth] site={site} login_performed={login_performed}", flush=True)
                await context.tracing.start(screenshots=True, snapshots=True, sources=True)
                trace_started = True
                upstream = ROOT / "benchmark_dev/original_webarena"
                bridge = ROOT / "benchmark_dev/webarena_official_bridge.py"
                prompt_path = upstream / "agent/prompts/jsons/p_cot_id_actree_2s_no_na.json"
                dependencies = ROOT / "benchmark_dev/runtime/webarena-upstream-deps"
                if not all(path.is_file() for path in (bridge, prompt_path)):
                    raise RuntimeError("Official WebArena agent files are missing")
                bridge_env = os.environ.copy()
                bridge_env.update({
                    "DATASET": "webarena",
                    "PYTHONPATH": str(upstream),
                    "OPENAI_API_KEY": "EMPTY",
                    "OPENAI_API_BASE": args.model_url.rstrip("/"),
                    "OPENAI_API_URL": args.model_url.rstrip("/"),
                    "REDDIT": SITE_ORIGINS["reddit"],
                    "SHOPPING": SITE_ORIGINS["shopping"],
                    "SHOPPING_ADMIN": SITE_ORIGINS["shopping_admin"] + "/admin",
                    "GITLAB": SITE_ORIGINS["gitlab"],
                    "WIKIPEDIA": "http://localhost:8006/wikipedia",
                    "MAP": "http://localhost:8006/map",
                    "HOMEPAGE": "http://localhost:8006/homepage",
                })
                command = [
                    sys.executable, str(bridge),
                    "--cdp-url", f"http://127.0.0.1:{cdp_port}",
                    "--initial-url", page.url,
                    "--intent", task.get("intent", ""),
                    "--model", args.model,
                    "--model-url", args.model_url,
                    "--step-limit", args.step_limit,
                    "--trace", str(trace),
                    "--prompt-path", str(prompt_path),
                ]
                process = await asyncio.create_subprocess_exec(
                    *command, env=bridge_env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                output_lines = []
                page_builder_token = None
                try:
                    while line := await process.stdout.readline():
                        decoded = line.decode("utf-8", "replace").rstrip("\n")
                        output_lines.append(decoded)
                        if decoded.startswith("OFFICIAL_BEFORE="):
                            event = json.loads(decoded.split("=", 1)[1])
                            if event["url"] != page.url:
                                matching = [candidate for candidate in context.pages if candidate.url == event["url"]]
                                if matching:
                                    page = matching[-1]
                            if page_builder_observer is not None:
                                page_builder_token = await page_builder_observer.before(
                                    page, {"action": "click" if event["action_type"] == "ACTION_TYPES.CLICK" else "other",
                                           "selector": event.get("selector")}
                                )
                            process.stdin.write(b"CONTINUE\n")
                            await process.stdin.drain()
                        elif decoded.startswith("OFFICIAL_AFTER="):
                            event = json.loads(decoded.split("=", 1)[1])
                            matching = [candidate for candidate in context.pages if candidate.url == event["url"]]
                            if matching:
                                page = matching[-1]
                            if page_builder_observer is not None and page_builder_token:
                                token = await page_builder_observer.after(page, page_builder_token)
                                await page_builder_guard.record(page, token)
                                page_builder_token = None
                            if gate is not None and hasattr(gate, "record_step"):
                                await gate.record_step(page)
                            process.stdin.write(b"CONTINUE\n")
                            await process.stdin.drain()
                    await process.wait()
                except BaseException:
                    process.kill()
                    await process.wait()
                    raise
                stderr = await process.stderr.read()
                output_text = "\n".join(output_lines)
                official_lines = [line.split("=", 1)[1] for line in output_text.splitlines()
                                  if line.startswith("OFFICIAL_RESULT=")]
                if process.returncode or len(official_lines) != 1:
                    raise RuntimeError(
                        f"Official WebArena agent exited {process.returncode}: "
                        + stderr.decode("utf-8", "replace")[-3000:]
                        + output_text[-1000:]
                    )
                official = json.loads(official_lines[0])
                answer = str(official["answer"])
                steps = int(official["steps"])
                model_api_seconds += float(official["model_api_seconds"])
                browser_action_seconds += float(official["browser_action_seconds"])
                final_url = official.get("final_url")
                matching_pages = [candidate for candidate in context.pages
                                  if candidate.url == final_url]
                if matching_pages:
                    page = matching_pages[-1]
                elif final_url != page.url:
                    raise RuntimeError("Official WebArena agent final page not found in ATE context")
                final_body = await page.locator("body").inner_text(timeout=15000)
                if site_5xx:
                    raise RuntimeError("Site returned HTTP 5xx during the episode: " + json.dumps(site_5xx[-5:]))
                if re.search(r"\b(?:502\s+Bad Gateway|503\s+Service Unavailable|504\s+Gateway Timeout)\b", final_body, re.I):
                    raise RuntimeError("Site displayed a gateway/service 5xx page; retry this episode instead of scoring 0")
                score_started = time.monotonic()
                if site == "shopping_admin":
                    score = float(await evaluate_admin(
                        page, prepared, answer=answer, semantic_judge=score_semantic_judge,
                        report_guard=report_guard, page_builder_guard=page_builder_guard,
                    ))
                else:
                    score = float(await evaluate(
                        page, prepared, answer=answer, guard=draft_guard,
                        semantic_judge=score_semantic_judge,
                        vote_trace=gate.trace if gate is not None and hasattr(gate, "trace") else None,
                    ))
                scoring_seconds += time.monotonic() - score_started
            finally:
                if trace_started:
                    await context.tracing.stop(path=str(output / ("attempt-" + str(args.attempt) + ".zip")))
                if report_guard is not None:
                    await report_guard.close()
                if page_builder_guard is not None:
                    await page_builder_guard.close()
                if draft_guard is not None:
                    await draft_guard.close()
                if gate is not None and hasattr(gate, "close"):
                    gate.close()
                await context.close()
                await browser.close()
    except Exception as exc:
        error = repr(exc)
        if route_debug:
            error += " route_debug=" + json.dumps(route_debug[-20:], ensure_ascii=False)
    finally:
        result = {"sandbox_created": created, "sandbox_deleted": deleted, "sandbox_id": actor,
                  "score": score, "steps": steps, "duration_seconds": round(time.monotonic() - started, 2),
                  "preparation_seconds": round(preparation_seconds, 2),
                  "model_api_seconds": round(model_api_seconds, 2),
                  "browser_action_seconds": round(browser_action_seconds, 2),
                  "scoring_seconds": round(scoring_seconds, 2),
                  "login_performed": login_performed,
                  "site_http_5xx": site_5xx[-10:],
                  "answer": answer, "trace": str(trace), "error": error}
        print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if error is None and score is not None else 1


def main():
    parser = argparse.ArgumentParser(description="Run one WebArena browser episode")
    parser.add_argument("--task-config", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--task-tier", required=True)
    parser.add_argument("--site", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--model-url", required=True)
    parser.add_argument("--step-limit", choices=("50", "unlimited"), required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--router-url", required=True)
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
