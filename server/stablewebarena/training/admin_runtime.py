"""Shopping Admin episode API, compatible with the existing Slime/verl rollout bridge."""
import asyncio
import hashlib
import json
import os
from .runtime import ShoppingEpisode
from .evaluation import EnvironmentFailure
from .admin_evaluation import bind_admin, evaluate_admin, wait_ready
from .admin_preparation import prepare_admin
from .admin_guards import AsyncReportDraftGuard, AsyncPageBuilderGuard

class ShoppingAdminEpisode(ShoppingEpisode):
    PLATFORM='shopping_admin'
    def __init__(self,*args,workflow_observer=None,**kwargs):
        # Observer is host code reporting verified UI operations; never policy JSON.
        self.RUNTIME_CAPABILITIES=('shopping_admin_runtime',)+(('page_builder_observer',) if workflow_observer else ())
        self.workflow_observer=workflow_observer;self._builder=None
        super().__init__(*args,**kwargs)
        if not callable(getattr(self.backend,'sql_session',None)):raise EnvironmentFailure('Admin requires a slot-bound persistent SQL session factory')
        catalog=args[0] if args else kwargs['catalog']
        setup=self.entry['setup'];path=(catalog.directory/setup['runtime_file']).resolve()
        if not path.is_relative_to(catalog.directory):raise EnvironmentFailure('Admin runtime path escape')
        raw=path.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=setup['runtime_sha256']:raise EnvironmentFailure('Admin runtime integrity check failed')
        self._runtime=json.loads(raw)
        if self._runtime['snapshot_id']!=setup['snapshot_id'] or self.backend.snapshot_id!=setup['snapshot_id']:raise EnvironmentFailure('Admin tasks require the pinned original business snapshot')
    async def _observation(self):
        result=await super()._observation()
        if self._template.get('public_context'):result['public_context']=self._template['public_context']
        return result
    async def reset(self):
        async with self._operation:
            if self._state!='NEW':raise EnvironmentFailure('Episode reset may run exactly once')
            self._state='PREPARING'
            try:
                self._manager=self.backend.acquire();self._lease=await self._manager.__aenter__()
                if self._lease.snapshot_id!=self._runtime['snapshot_id']:raise EnvironmentFailure('Admin lease snapshot mismatch')
                async with asyncio.timeout(self.setup_timeout_s):
                    self._page=self._lease.page
                    bound=bind_admin(self._template,self._lease.origin)
                    async with self.backend.sql_session() as sql:
                        self._task=await prepare_admin(bound,self.entry['display_task_id'],self._runtime,sql)
                    e=self._task['eval']
                    if e.get('report_draft_guard'):
                        self._guard=await AsyncReportDraftGuard(self._lease.context,e['report_draft_guard']).install()
                    if e.get('page_builder_workflow'):
                        self._builder=AsyncPageBuilderGuard(self._lease.context,e['page_builder_workflow'])
                    starts=self._task['start_url'].split(' |AND| ')
                    for i,url in enumerate(starts):
                        page=self._page if i==0 else await self._lease.context.new_page()
                        response=await page.goto(url,wait_until='load')
                        if response and response.status>=400:raise EnvironmentFailure('Admin start URL HTTP error')
                        await wait_ready(page,url)
                    path=self.private_dir/'prepared_task.json'
                    path.write_text(json.dumps(self._task,ensure_ascii=True));os.chmod(path,0o600)
                    self._prepared=self._task
                    (self.private_dir/'readiness.json').write_text(json.dumps({'status':'BASELINE_CAPTURED','snapshot_id':self._lease.snapshot_id,'business_tables_verified':len(self._runtime['business_checksums']),'fixture_applied':self.entry['display_task_id'] in self._runtime['fixtures']}))
                    os.chmod(self.private_dir/'readiness.json',0o600)
                    self._state='ACTIVE'
                    return await self._observation()
            except BaseException:
                self._state='FAILED';await self.close();raise
    async def step(self,action):
        async with self._operation:
            if self._state!='ACTIVE':raise EnvironmentFailure('Actions require completed preparation')
            if self._completion.reward is not None:raise EnvironmentFailure('Task completed; call finish')
            try:
                async with asyncio.timeout(self.action_timeout_s):
                    token=await self.workflow_observer.before(self._page,action) if self._builder else None
                    selected=await self.executor(self._page,action)
                    if selected is not None:
                        if selected.context is not self._lease.context:raise EnvironmentFailure('Cross-episode tab switch')
                        self._page=selected
                    if self._builder:
                        event=await self.workflow_observer.after(self._page,token)
                        if event:await self._builder.record(self._page,event)
                    return await self._after_action_observation()
            except BaseException:
                self._state='FAILED';await self.close();raise
    async def _score(self,answer=''):
        return await evaluate_admin(self._page,self._prepared,answer=answer,semantic_judge=self.semantic_judge,report_guard=self._guard,page_builder_guard=self._builder)
    async def finish(self,answer=''):
        async with self._operation:
            if self._state!='ACTIVE':raise EnvironmentFailure('Scoring requires an active prepared episode')
            self._state='SCORING'
            try:
                async with asyncio.timeout(self.evaluation_timeout_s):
                    reward=await self._completion.finalize(lambda:self._score(answer))
                self._state='FINISHED'
                return dict(status='PASS' if reward else 'FAIL',reward=reward,episode_id=self.episode_id,task_id=self.entry['display_task_id'],workload_id=self.entry['workload_id'])
            except BaseException:self._state='FAILED';raise
            finally:await self.close()
    async def close(self):
        try:
            if self._builder:await self._builder.close()
        finally:await super().close()
