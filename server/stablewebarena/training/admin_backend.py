"""Admin login and persistent SQL transport for operator-owned snapshot slots."""
import asyncio
import uuid
from .backend import BrowserSlot
from .evaluation import EnvironmentFailure

class AdminBrowserSlot(BrowserSlot):
    def __init__(self,*args,sql_session,**kwargs):
        super().__init__(*args,**kwargs)
        self.sql_session=sql_session
    async def login(self,page):
        await page.goto(self.origin+'/admin/',wait_until='load')
        await page.locator('[name="login[username]"]').fill(self.email)
        await page.locator('[name="login[password]"]').fill(self.password)
        await page.get_by_role('button',name='Sign in',exact=True).click()
        await page.wait_for_url('**/dashboard/**',timeout=90000)
        await page.locator('.admin-user-account-text').wait_for(state='visible',timeout=60000)
        if (await page.locator('.admin-user-account-text').inner_text()).strip()!=self.email:raise EnvironmentFailure('Wrong Admin account')

class SQLSession:
    """One mysql batch connection per preparation, preserving transaction semantics.

    argv is trusted operator configuration (local docker exec or ssh argv), ending
    in mysql --batch --skip-column-names --raw --unbuffered --force DATABASE.
    Credentials belong in operator secret configuration, never task JSON.
    """
    def __init__(self,argv):self.argv=argv;self.process=None;self.lock=asyncio.Lock()
    async def __aenter__(self):
        self.process=await asyncio.create_subprocess_exec(*self.argv,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT)
        return self
    async def __call__(self,sql):
        async with self.lock:
            marker='SWA_END_'+uuid.uuid4().hex
            self.process.stdin.write((sql.rstrip(';')+";\nSELECT '"+marker+"';\n").encode());await self.process.stdin.drain()
            rows=[];errors=[]
            while line:=await self.process.stdout.readline():
                text=line.decode().rstrip('\r\n')
                if text==marker:
                    if errors:raise EnvironmentFailure('SQL preparation failed: '+'; '.join(errors))
                    return rows
                if text.startswith('ERROR'):errors.append(text)
                elif text.startswith('mysql: [Warning]'):continue
                elif text:rows.append(tuple(text.split('\t')))
            raise EnvironmentFailure('SQL preparation connection ended')
    async def __aexit__(self,*args):
        if self.process and self.process.returncode is None:
            self.process.stdin.close()
            try:
                async with asyncio.timeout(10):await self.process.wait()
            except BaseException:
                self.process.kill();await self.process.wait();raise
