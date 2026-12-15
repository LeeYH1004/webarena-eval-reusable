from datetime import datetime, timezone
from pathlib import Path
import shutil

root = Path('/root/.jupyter/lab/workspaces/WebCurriculums')
path = root / 'benchmark_dev/webarena_ate_login.py'
backup_dir = root / 'benchmark_dev/backups' / ('login-verify-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
backup_dir.mkdir(parents=True, exist_ok=False)
shutil.copy2(path, backup_dir / path.name)
src = path.read_text()
old = '''    try:
        await page.wait_for_load_state("domcontentloaded", timeout=30000)
    except Exception:
        pass
    await page.wait_for_timeout(750)

    if await is_login_page(page, site):
        detail = ""
        try:
            detail = (await page.locator(".message-error").first.inner_text(timeout=1500)).strip()
        except Exception:
            pass
        suffix = f"; site message: {detail[:240]}" if detail else f"; current URL: {page.url}"
        raise RuntimeError(
            f"WebArena {site} login did not complete{suffix}; stopping before task scoring"
        )

    if site == "shopping_admin":
        body = await page.locator("body").inner_text()
        if "Dashboard" not in body and "dashboard" not in page.url.lower():
            raise RuntimeError(
                "Magento login form disappeared, but Dashboard was not confirmed"
            )
    return True
'''
new = '''    # Do not trust an implicit POST redirect: Playwright's ATE route proxy may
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
        detail = ""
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
'''
if old not in src:
    raise SystemExit('expected post-login verification block not found')
path.write_text(src.replace(old, new, 1))
print('backup=' + str(backup_dir))
