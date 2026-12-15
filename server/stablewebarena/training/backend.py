"""Exclusive browser slots with mandatory snapshot restoration on every reset."""
from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import math
import os
import signal
from pathlib import Path
from .evaluation import EnvironmentFailure
from .origins import validate_origin


@dataclass(frozen=True)
class RestoreReceipt:
    snapshot_id: str
    isolated: bool


@dataclass
class Lease:
    context: object
    page: object
    origin: str
    snapshot_id: str


class BrowserSlot:
    """One site + one browser namespace. restore/release are trusted async hooks.

    restore runs while holding a cross-process slot lock and BEFORE login.
    It must restore the entire site, including DB, volumes and search index.
    No browser cookie/cart reset is a substitute. release may destroy a fresh
    disposable container. A failed release quarantines the slot on disk.
    """
    def __init__(self, browser, *, slot_id, origin, snapshot_id, restore,
                 release, email, password, lock_dir, context_options=None, timeout_s=300):
        if not snapshot_id or not slot_id or not callable(restore) or not callable(release):
            raise ValueError('Slot identity, immutable snapshot, restore and release hooks are required')
        self.browser, self.slot_id = browser, slot_id
        self.origin, self.snapshot_id = validate_origin(origin), snapshot_id
        self.restore, self.release = restore, release
        self.email, self.password = email, password
        self.context_options = dict(context_options or {})
        if self.context_options.get('storage_state'): raise ValueError('Use a fresh context and login per episode')
        self.context_options['service_workers'] = 'block'
        self.timeout_s = timeout_s
        if not isinstance(timeout_s, (int,float)) or isinstance(timeout_s,bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError('Slot timeout must be finite and positive')
        self.lock_dir = Path(lock_dir); self.lock_dir.mkdir(parents=True, exist_ok=True)
        self.lock_name = hashlib.sha256(self.origin.replace('localhost','127.0.0.1').encode()).hexdigest()

    async def login(self, page):
        await page.goto(self.origin + '/customer/account/login/', wait_until='load')
        await page.locator('#email').fill(self.email)
        await page.locator('#pass').fill(self.password)
        await page.locator('button.action.login').click()
        await page.wait_for_url('**/customer/account/**')
        await page.wait_for_selector('.box-information', timeout=60000)
        email = await page.locator('.box-information').inner_text()
        if self.email.lower() not in email.lower(): raise EnvironmentFailure('Wrong authenticated account')

    @asynccontextmanager
    async def acquire(self):
        lock = self.lock_dir / (self.lock_name + '.lock')
        quarantine = self.lock_dir / (self.lock_name + '.quarantine')
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        context = None
        locked = False
        reset_started = False
        try:
            try: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB); locked = True
            except BlockingIOError as error: raise EnvironmentFailure('Slot is already leased') from error
            if quarantine.exists(): raise EnvironmentFailure('Slot quarantined after failed cleanup')
            reset_started = True
            async with asyncio.timeout(self.timeout_s):
                receipt = await self.restore()
                if not isinstance(receipt, RestoreReceipt) or not receipt.isolated or receipt.snapshot_id != self.snapshot_id:
                    raise EnvironmentFailure('Snapshot restore did not attest the expected isolated state')
                context = await self.browser.new_context(**self.context_options)
                page = await context.new_page()
                await self.login(page)
            yield Lease(context, page, self.origin, self.snapshot_id)
        finally:
            try:
                if context: await context.close()
            finally:
                try:
                    if reset_started:
                        cleanup = asyncio.create_task(self.release())
                        try:
                            async with asyncio.timeout(self.timeout_s): await asyncio.shield(cleanup)
                        except BaseException:
                            quarantine.write_text('Cleanup failed or was cancelled. Inspect and restore before removing this marker.\n')
                            if not cleanup.done():
                                cleanup.cancel()
                                await asyncio.gather(cleanup, return_exceptions=True)
                            raise
                finally:
                    if locked: fcntl.flock(descriptor, fcntl.LOCK_UN)
                    os.close(descriptor)


class RedditBrowserSlot(BrowserSlot):
    """Fresh Postmill login; constructor uses username in BrowserSlot.email."""
    async def login(self, page):
        await page.goto(self.origin + '/login', wait_until='load')
        await page.locator('input[name="_username"]').fill(self.email)
        await page.locator('input[name="_password"]').fill(self.password)
        await page.locator('button[type="submit"],input[type="submit"]').first.click()
        await page.wait_for_load_state('load')
        profile = page.locator(f'a[href^="/user/{self.email}"]')
        await profile.first.wait_for(state='attached', timeout=60000)
        if not await profile.count():
            raise EnvironmentFailure('Wrong authenticated Reddit account')


async def command(argv, *, timeout_s=300):
    """Trusted operator argv only. Never execute a model-provided command."""
    process = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        async with asyncio.timeout(timeout_s): stdout, stderr = await process.communicate()
    except BaseException:
        if process.returncode is None:
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
        await process.wait()
        raise
    if process.returncode:
        error = EnvironmentFailure('Snapshot command failed (exit ' + str(process.returncode) + ')')
        error.private_diagnostics = stderr.decode(errors='replace')[-8000:]
        raise error
    return stdout.decode()


class CommandSnapshot:
    """Bridge Docker/Slime/verl snapshot managers without framework imports."""
    def __init__(self, restore_argv, release_argv, timeout_s=300):
        if not restore_argv or not release_argv: raise ValueError('Both snapshot commands are required')
        self.restore_argv, self.release_argv, self.timeout_s = restore_argv, release_argv, timeout_s

    async def restore(self):
        data = json.loads(await command(self.restore_argv, timeout_s=self.timeout_s))
        if data.get('status') != 'RESTORED' or data.get('isolated') is not True:
            raise EnvironmentFailure('Snapshot command did not return RESTORED')
        return RestoreReceipt(data['snapshot_id'], True)

    async def release(self):
        await command(self.release_argv, timeout_s=self.timeout_s)
