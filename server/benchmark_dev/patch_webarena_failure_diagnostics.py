from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path('/root/.jupyter/lab/workspaces/WebCurriculums')
STAMP = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
BACKUP = ROOT / 'benchmark_dev' / 'backups' / f'failure-fix-{STAMP}'
BACKUP.mkdir(parents=True, exist_ok=False)

episode = ROOT / 'stablewebarena' / 'shopping_episode.py'
driver = ROOT / 'benchmark_dev' / 'webarena_eval_driver.py'
shutil.copy2(episode, BACKUP / episode.name)
shutil.copy2(driver, BACKUP / driver.name)

src = episode.read_text()
src = src.replace('import copy\nimport math\n', 'import copy\nimport json\nimport math\n', 1)
old = '''            except Exception as error:
                self._state = 'FAILED'
                # Do not include captured account data in logs/model context.
                raise ShoppingPreparationError(
                    f'Shopping task {self._task["task_id"]} preparation failed '
                    f'({type(error).__name__}); discard/reset this episode'
                ) from error
'''
new = '''            except Exception as error:
                self._state = 'FAILED'
                # Preserve only safe status/detail fields from browser-side
                # preparation results; never log account snapshots.
                diagnostic = type(error).__name__
                message = str(error)
                for prefix in ('Preparation failed: ', 'Shopping preparation failed: '):
                    if message.startswith(prefix):
                        try:
                            result = json.loads(message[len(prefix):])
                        except (TypeError, json.JSONDecodeError):
                            result = None
                        if isinstance(result, dict):
                            fields = [str(result.get(key, '')).strip()
                                      for key in ('status', 'detail') if result.get(key)]
                            if fields:
                                diagnostic += ': ' + ' | '.join(fields)
                        break
                raise ShoppingPreparationError(
                    f'Shopping task {self._task["task_id"]} preparation failed '
                    f'({diagnostic}); discard/reset this episode'
                ) from error
'''
if old not in src:
    raise SystemExit('shopping_episode.py expected block not found')
src = src.replace(old, new, 1)
episode.write_text(src)

src = driver.read_text()
anchor = 'ROOT = Path(__file__).resolve().parents[1]\n'
addition = '''ROOT = Path(__file__).resolve().parents[1]
# Minimal vendored IANA timezone data for slim worker images without tzdata.
from zoneinfo import TZPATH, reset_tzpath
_vendored_zoneinfo = ROOT / "benchmark_dev/runtime/zoneinfo"
if _vendored_zoneinfo.is_dir():
    reset_tzpath([str(_vendored_zoneinfo), *TZPATH])
'''
if anchor not in src:
    raise SystemExit('webarena_eval_driver.py ROOT anchor not found')
src = src.replace(anchor, addition, 1)
driver.write_text(src)

print(json.dumps({'backup': str(BACKUP), 'patched': [str(episode), str(driver)]}))
