from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path('/root/.jupyter/lab/workspaces/WebCurriculums')
STAMP = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
BACKUP = ROOT / 'benchmark_dev' / 'backups' / f'auth-entry-fix-{STAMP}'
BACKUP.mkdir(parents=True, exist_ok=False)

login = ROOT / 'benchmark_dev' / 'webarena_ate_login.py'
driver = ROOT / 'benchmark_dev' / 'webarena_eval_driver.py'
shutil.copy2(login, BACKUP / login.name)
shutil.copy2(driver, BACKUP / driver.name)

src = login.read_text()
old = '''_SITE_ROOTS = {
    "shopping_admin": "http://localhost:8002/admin/",
    "shopping": "http://localhost:8006/",
    "reddit": "http://localhost:8080/",
    "gitlab": "http://metis.lti.cs.cmu.edu:9001/",
}
'''
new = '''_SITE_ROOTS = {
    "shopping_admin": "http://localhost:8002/admin/",
    "shopping": "http://localhost:8006/customer/account/login/",
    "reddit": "http://localhost:8080/login",
    "gitlab": "http://metis.lti.cs.cmu.edu:9001/users/sign_in",
}
'''
if old not in src:
    raise SystemExit('login helper site roots did not match expected source')
src = src.replace(old, new, 1)
src = src.replace(
    '    """Open the site\'s routed root and perform WebArena\'s normal login if needed.\n',
    '    """Open WebArena\'s canonical login entry and sign in when required.\n',
    1,
)
login.write_text(src)

src = driver.read_text()
old = '                    login_performed = await open_task_page(page, site, task_url)\n'
new = '''                    # Match WebArena's pre-created authenticated storage state:
                    # visit each canonical sign-in entry before opening the task.
                    login_performed = await login_site(page, site)
                    login_performed = (await open_task_page(page, site, task_url)) or login_performed
'''
if src.count(old) != 1:
    raise SystemExit(f'expected one normal task login call, found {src.count(old)}')
src = src.replace(old, new, 1)
driver.write_text(src)
print(f'backup={BACKUP}')
