"""WebArena login helper for the ATE-routed evaluation browser.

Call ``open_task_page`` only after the Playwright context has the evaluator's
ATE route installed. It opens the task URL, signs in with WebArena's published
benchmark accounts if that site presents its login form, and reopens the task
URL in the same context so the task starts authenticated.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit


# These are the benchmark accounts from WebAgent-R1/Eval/browser_env/env_config.py.
# Environment variables can override them without changing this helper.
_ACCOUNTS = {
    "shopping_admin": ("admin", "admin1234"),
    "shopping": ("emma.lopez@gmail.com", "Password.123"),
    "reddit": ("MarvelsGrantMan136", "test1234"),
    "gitlab": ("byteblaze", "hello1234"),
}

_SITE_ROOTS = {
    "shopping_admin": "http://localhost:8002/admin/",
    "shopping": "http://localhost:8006/customer/account/login/",
    "reddit": "http://localhost:8080/login",
    "gitlab": "http://metis.lti.cs.cmu.edu:9001/users/sign_in",
}


def _credentials(site: str) -> tuple[str, str]:
    username, password = _ACCOUNTS[site]
    prefix = f"WEBARENA_{site.upper()}"
    return (
        os.environ.get(f"{prefix}_USERNAME", username),
        os.environ.get(f"{prefix}_PASSWORD", password),
    )


async def _is_visible(locator) -> bool:
    try:
        return await locator.count() > 0 and await locator.first.is_visible()
    except Exception:
        return False


async def is_login_page(page, site: str) -> bool:
    """Detect the login form using the same selectors as WebArena auto_login.py."""
    if site == "shopping_admin":
        return await _is_visible(page.get_by_placeholder("user name"))
    if site == "shopping":
        return await _is_visible(page.get_by_label("Email", exact=True))
    if site == "reddit":
        # Reddit account pages can also expose a visible Username field.
        # It is a login screen only on the actual login route.
        path = urlsplit(page.url).path.rstrip("/")
        return path == "/login" and await _is_visible(page.get_by_label("Username")) and await _is_visible(page.get_by_label("Password"))
    if site == "gitlab":
        return await _is_visible(page.get_by_test_id("username-field"))
    return False


async def login_current_page(page, site: str) -> bool:
    """Log in only when the current page is a WebArena login screen.

    Raises RuntimeError when a login form remains after submission. This keeps
    an unauthenticated page from silently producing misleading zero scores.
    """
    if site not in _ACCOUNTS or not await is_login_page(page, site):
        return False

    username, password = _credentials(site)
    if site == "shopping_admin":
        await page.get_by_placeholder("user name").fill(username)
        await page.get_by_placeholder("password").fill(password)
        await page.get_by_role("button", name="Sign in").click()
    elif site == "shopping":
        await page.get_by_label("Email", exact=True).fill(username)
        await page.get_by_label("Password", exact=True).fill(password)
        await page.get_by_role("button", name="Sign In").click()
    elif site == "reddit":
        await page.get_by_label("Username").fill(username)
        await page.get_by_label("Password").fill(password)
        await page.get_by_role("button", name="Log in").click()
    elif site == "gitlab":
        await page.get_by_test_id("username-field").fill(username)
        await page.get_by_test_id("password-field").fill(password)
        await page.get_by_test_id("sign-in-button").click()

    post_error = ""
    for selector in ("[data-ui-id='message-error']", ".message-error", ".messages", "[role='alert']"):
        try:
            post_error = (await page.locator(selector).first.inner_text(timeout=800)).strip()
            if post_error:
                break
        except Exception:
            pass

    # Do not trust an implicit POST redirect: Playwright's ATE route proxy may
    # fulfill the 302 without committing the browser navigation. Verify login
    # by explicitly opening the same pages WebArena uses to validate auth state.
    verify_urls = {
        "shopping_admin": "http://localhost:8002/admin/dashboard",
        "shopping": "http://localhost:8006/wishlist/",
        "reddit": f"http://localhost:8080/user/{_ACCOUNTS['reddit'][0]}/account",
        "gitlab": "http://metis.lti.cs.cmu.edu:9001/-/profile",
    }
    await page.goto(verify_urls[site], wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(300)
    if await is_login_page(page, site):
        detail = post_error
        for selector in ("[data-ui-id='message-error']", ".message-error", ".messages", "[role='alert']"):
            try:
                detail = (await page.locator(selector).first.inner_text(timeout=800)).strip()
                if detail:
                    break
            except Exception:
                pass
        suffix = f"; site message: {detail[:240]}" if detail else f"; verification URL: {page.url}"
        raise RuntimeError(
            f"WebArena {site} login did not complete{suffix}; stopping before task scoring"
        )

    if site == "shopping_admin":
        body = await page.locator("body").inner_text()
        if "Dashboard" not in body and "dashboard" not in page.url.lower():
            raise RuntimeError("Magento login did not reach the Dashboard")
    return True


async def login_site(page, site: str) -> bool:
    """Open WebArena's canonical login entry and sign in when required.

    Reddit vote-baseline preparation calls this before opening the task URL.
    The page must already have the worker's ATE routing installed.
    """
    if site not in _SITE_ROOTS:
        raise ValueError(f"unsupported WebArena login site: {site}")
    await page.goto(_SITE_ROOTS[site], wait_until="domcontentloaded", timeout=60000)
    return await login_current_page(page, site)


async def open_task_page(page, site: str, task_url: str) -> bool:
    """Open WebArena start URLs as separate tabs, matching BrowserEnv."""
    urls = [part.strip() for part in str(task_url).split(" |AND| ") if part.strip()]
    if not urls:
        raise ValueError("Task has no usable start URL")
    await page.goto(urls[0], wait_until="domcontentloaded", timeout=60000)
    logged_in = await login_current_page(page, site)
    if logged_in:
        await page.goto(urls[0], wait_until="domcontentloaded", timeout=60000)
        if await is_login_page(page, site):
            raise RuntimeError(
                f"WebArena {site} task URL still requires login after sign-in"
            )
    for url in urls[1:]:
        tab = await page.context.new_page()
        await tab.goto(url, wait_until="domcontentloaded", timeout=60000)
    await page.bring_to_front()
    return logged_in
