#!/usr/bin/env python3
"""Mac-side WebArena controller: kubectl-ate stays local; browser runs on server."""
from __future__ import annotations
import argparse, asyncio, fcntl, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path

ACCOUNT = "custom-user-1000057343"
TEMPLATES = {
    "gitlab":"webarenacurriculum-gitlabbase",
    "reddit":"webarenacurriculum-redditbase",
    "shopping":"webarenacurriculum-shoppingbase",
    "shopping_admin":"webarenacurriculum-shopping-adminbase",
}
TAGS = {
    "gitlab":"webarenacurriculum-gitlabbase-tag",
    "reddit":"webarenacurriculum-redditbase-tag",
    "shopping":"webarenacurriculum-shoppingbase-tag",
    "shopping_admin":"webarenacurriculum-shopping-adminbase-tag",
}
TIERS = ("MAIN", "S1", "S2", "S3", "S4")

def http_json(base: str, path: str, method="GET", data=None, timeout=30):
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(base.rstrip("/")+path, data=body, method=method,
                                 headers={"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"worker HTTP {e.code}: {detail}") from e

def kubectl(*args, check=True):
    p = subprocess.run(["kubectl-ate", *args], text=True, capture_output=True)
    if check and p.returncode:
        raise RuntimeError((p.stderr or p.stdout or f"kubectl-ate exited {p.returncode}").strip())
    return p

def site_key(value):
    v = str(value).lower().replace("-", "_")
    if "admin" in v: return "shopping_admin"
    for k in ("gitlab", "reddit", "shopping"):
        if k in v: return k
    raise ValueError(f"unsupported site: {value}")

def load_state(path):
    try: return json.loads(path.read_text())
    except FileNotFoundError: return {}
    except Exception: return {}

def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix+".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    tmp.replace(path)

def append_record(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False)+"\n")
        f.flush(); os.fsync(f.fileno())

def read_records(path):
    rows=[]
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try: rows.append(json.loads(line))
            except Exception: continue
    return rows

def safe(value, maxlen=12):
    value=re.sub(r"[^a-z0-9-]+", "-", str(value).lower()).strip("-")
    return (value or "run")[:maxlen].strip("-")

class Runner:
    def __init__(self, args, manifest):
        self.args=args; self.manifest=manifest
        self.results=Path(args.results).expanduser().resolve()
        self.active_path=self.results.with_suffix(".active.json")
        self.active=load_state(self.active_path)
        self.cli_lock=None
        self.shared_site_lock=None
        self.site_semaphores=None
        self.last_ready_report=0.0
        self.stop_dispatch=None
        self.stop_reason=None

    def persist_active(self): save_state(self.active_path, self.active)

    async def cancel_job_and_wait(self, job):
        """Stop the remote process group and wait until it is actually reaped."""
        try:
            await asyncio.to_thread(http_json, self.args.worker_url, f"/jobs/{job}", "DELETE", {})
        except Exception:
            # A restarted worker forgets completed jobs; the actor still needs cleanup.
            return
        deadline=time.monotonic()+45
        while time.monotonic()<deadline:
            try:
                state=await asyncio.to_thread(http_json, self.args.worker_url, f"/jobs/{job}", "GET", None, 10)
            except Exception:
                return
            if state.get("state") in ("completed","failed","cancelled"):
                return
            await asyncio.sleep(1)
        raise RuntimeError(f"远端 job {job} 取消后仍未退出；暂不删除其沙箱")

    async def clean_orphans(self):
        if not self.active: return
        print(f"清理上次中断留下的 {len(self.active)} 个评测沙箱…", flush=True)
        for actor, info in list(self.active.items()):
            job=info.get("job_id")
            if job:
                await self.cancel_job_and_wait(job)
            if await self.delete_actor(actor):
                self.active.pop(actor, None); self.persist_active()
            else:
                state=await asyncio.to_thread(self.get_actor_state, actor)
                if state == "ACTOR_STATE_DELETING":
                    # ATE may retain an orphaned deleting record whose asset
                    # metadata is already gone. It cannot be resumed; leave it
                    # visible in kubectl-ate, but do not block recovery forever.
                    print(f"沙箱 {actor} 已处于 ATE 删除状态；保留该残留并继续恢复", flush=True)
                    self.active.pop(actor, None); self.persist_active()
                    continue
                raise RuntimeError(f"无法清理遗留沙箱 {actor}；保留状态，停止调度以免叠加沙箱")

    async def create_actor(self, actor, site):
        async with self.cli_lock:
            await asyncio.to_thread(kubectl, "create", "actor", actor, "-a", ACCOUNT,
                                    "--template", TEMPLATES[site], "--tag", TAGS[site])
            await asyncio.to_thread(kubectl, "resume", "actor", "-a", ACCOUNT, actor)

    async def delete_actor(self, actor):
        async with self.cli_lock:
            p=await asyncio.to_thread(kubectl, "delete", "actor", "-a", ACCOUNT, actor, "--any-state", check=False)
            if p.returncode:
                # A missing actor is harmless during recovery; preserve other failures in the log.
                msg=(p.stderr or p.stdout).lower()
                if any(x in msg for x in ("not found", "does not exist", "no actor")):
                    return True
                print(f"删除沙箱 {actor} 时收到提示: {(p.stderr or p.stdout).strip()}", flush=True)
                return False
        # kubectl-ate returning success only acknowledges the delete request. Do
        # not release the controller slot or mark the result deleted until the
        # actor actually disappears from the account's actor list.
        deadline=time.monotonic()+120
        while time.monotonic()<deadline:
            async with self.cli_lock:
                listed=await asyncio.to_thread(kubectl, "get", "actor", "-a", ACCOUNT, check=False)
            if listed.returncode:
                print(f"无法确认沙箱 {actor} 是否已删除: {(listed.stderr or listed.stdout).strip()}", flush=True)
                return False
            present=any(
                len(cols:=line.split())>=2 and cols[1]==actor
                for line in listed.stdout.splitlines()[1:]
            )
            if not present:
                return True
            await asyncio.sleep(2)
        print(f"等待沙箱 {actor} 删除超时；仍保留在 ATE actor 列表中", flush=True)
        return False

    def get_actor_state(self, actor):
        p=kubectl("get", "actor", "-a", ACCOUNT, check=False)
        if p.returncode:
            return None
        for line in p.stdout.splitlines()[1:]:
            cols=line.split()
            if len(cols)>=4 and cols[1]==actor:
                return cols[3]
        return None

    async def wait_ready(self, actor, site):
        q=urllib.parse.urlencode({"actor":actor,"site":site})
        last=""
        started=time.monotonic()
        deadline=started+self.args.ready_timeout_seconds
        while time.monotonic()<deadline:
            try:
                state=await asyncio.to_thread(http_json, self.args.worker_url, "/ready?"+q, timeout=15)
                if state.get("ready"): return
                last=str(state)
            except Exception as e: last=str(e)
            now=time.monotonic()
            if now-self.last_ready_report>=30:
                self.last_ready_report=now
                print(f"沙箱启动中：{actor}，已等待 {int(now-started)} 秒；最近状态：{last}",flush=True)
            await asyncio.sleep(2)
        raise RuntimeError(f"沙箱等待就绪超时（{self.args.ready_timeout_seconds} 秒）: {actor}; {last}")

    async def run_one(self, task, limit):
        args=self.args; task_key=task["task_key"]
        existing=read_records(self.results)
        matching=[r for r in existing if r.get("run_id")==args.run_id and r.get("model")==args.model_label
                  and r.get("step_limit")==limit and r.get("task_key")==task_key]
        attempt=max([int(r.get("attempt",0)) for r in matching]+[0])+1
        for retry in range(args.max_attempts):
            attempt += 1 if retry else 0
            actor=f"waeval-{safe(args.run_id,8)}-{safe(task.get('task_id',task_key),12)}-{('u' if limit=='unlimited' else '50')}-{attempt}-{uuid.uuid4().hex[:5]}"
            started=time.time(); ready_at=None; job_started=None; cleanup_started=None; cleanup_finished=None
            job_id=None; job=None; created=False; deleted=False; payload={}; error=None
            self.active[actor]={"task_key":task_key,"job_id":None}; self.persist_active()
            try:
                # If create times out after the server accepted it, still try deleting
                # this unique waeval-prefixed name in the finally block.
                created=True
                await self.create_actor(actor, task["site"]); created=True
                await self.wait_ready(actor, task["site"])
                ready_at=time.time()
                payload={"task_key":task_key,"actor":actor,"site":task["site"],"task_id":str(task["task_id"]),
                         "tier":task["tier"],"model":args.served_model_name,"model_url":args.model_url,
                         "step_limit":limit,"run_id":args.run_id,"attempt":attempt}
                job_started=time.time()
                job=await asyncio.to_thread(http_json,args.worker_url,"/jobs","POST",payload,30)
                job_id=job["job_id"]; self.active[actor]["job_id"]=job_id; self.persist_active()
                while True:
                    job=await asyncio.to_thread(http_json,args.worker_url,f"/jobs/{job_id}","GET",None,30)
                    if job.get("state") in ("completed","failed","cancelled"): break
                    await asyncio.sleep(args.poll_seconds)
                result=job.get("result") or {}
                if job.get("state")!="completed" or job.get("returncode",1)!=0:
                    error=job.get("error") or result.get("error") or f"remote driver returned {job.get('returncode')}"
            except asyncio.CancelledError:
                if job_id:
                    await asyncio.shield(self.cancel_job_and_wait(job_id))
                raise
            except Exception as e:
                error=f"{type(e).__name__}: {e}"
                if "no worker has room for the actor" in error.lower():
                    self.stop_reason="ATE worker 无可用 actor 容量；已停止继续派发新任务"
                    if self.stop_dispatch is not None:
                        self.stop_dispatch.set()
            finally:
                if created:
                    cleanup_started=time.time()
                    deleted=await self.delete_actor(actor)
                    cleanup_finished=time.time()
                    if not deleted and error is None: error="sandbox deletion failed"
                    if not deleted and self.stop_dispatch is not None:
                        self.stop_reason=f"沙箱 {actor} 未确认删除；已停止继续派发新任务"
                        self.stop_dispatch.set()
                if deleted or not created:
                    self.active.pop(actor,None); self.persist_active()
                # A cancelled job may have result=None; keep interrupt cleanup
                # from crashing before its attempt record is written.
                final=(job or {}).get("result") or {}
                score=final.get("score")
                completed=(error is None and score is not None and deleted)
                wall_seconds=round(time.time()-started,2)
                record={"timestamp":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),"run_id":args.run_id,
                        "model":args.model_label,"served_model_name":args.served_model_name,"step_limit":limit,
                        "task_key":task_key,"task_id":task.get("task_id"),"tier":task["tier"],"site":task["site"],
                        "attempt":attempt,"actor":actor,"score":score,"steps":final.get("steps"),
                        "duration_seconds":wall_seconds,"wall_duration_seconds":wall_seconds,
                        "sandbox_setup_seconds":round(max(0,(ready_at or cleanup_started or time.time())-started),2),
                        "episode_duration_seconds":final.get("duration_seconds"),
                        "model_api_seconds":final.get("model_api_seconds"),
                        "browser_action_seconds":final.get("browser_action_seconds"),
                        "preparation_seconds":final.get("preparation_seconds"),
                        "scoring_seconds":final.get("scoring_seconds"),
                        "sandbox_cleanup_seconds":round(max(0,cleanup_finished-cleanup_started),2) if cleanup_started and cleanup_finished else None,
                        "trace":final.get("trace"),
                        "completed":completed,"sandbox_created":created,"sandbox_deleted":deleted,"error":error}
                append_record(self.results,record)
                tag="完成" if completed else "失败"
                detail=(f" / error={error[:240]}" if error else "")
                print(f"[{tag}] {task['tier']} {task.get('task_id')} / {args.model_label} / {limit}步 / score={score} / {task_key} / wall={wall_seconds}s / episode={final.get('duration_seconds')}s{detail}",flush=True)
            if completed: return
            if created and not deleted:
                print(f"暂停重试：沙箱 {actor} 未确认删除，状态保留在 {self.active_path}",flush=True)
                return
            if self.stop_dispatch is not None and self.stop_dispatch.is_set():
                return
            if retry+1<args.max_attempts:
                await asyncio.sleep(min(5*(retry+1),20))

    async def run_pool(self,tasks,limit):
        site_queues={}
        done=read_records(self.results)
        completed={(r.get("task_key"),r.get("step_limit")) for r in done if r.get("completed") and r.get("run_id")==self.args.run_id and r.get("model")==self.args.model_label}
        for t in tasks:
            if (t["task_key"],limit) in completed:
                continue
            site_name=t["site"].lower().replace("-","_")
            site_queues.setdefault(site_name,asyncio.Queue()).put_nowait(t)
        total=sum(queue.qsize() for queue in site_queues.values())
        if total==0:
            print(f"{tasks[0]['tier'] if tasks else '-'} / {limit}: 已完成，跳过",flush=True); return
        site_counts=", ".join(f"{site}={queue.qsize()}" for site,queue in site_queues.items())
        print(f"开始 {tasks[0]['tier']} / {limit}: {total} 项，调度总上限 {self.args.workers}；各站并发上限 {self.args.site_workers}；站点队列轮转（{site_counts}）",flush=True)
        site_order=list(site_queues)
        next_site_index=0
        dispatch_lock=asyncio.Lock()

        async def take_next_task():
            nonlocal next_site_index
            async with dispatch_lock:
                for _ in range(len(site_order)):
                    site=site_order[next_site_index]
                    next_site_index=(next_site_index+1)%len(site_order)
                    try:
                        return site,site_queues[site].get_nowait()
                    except asyncio.QueueEmpty:
                        continue
            return None,None

        async def slot():
            while self.stop_dispatch is None or not self.stop_dispatch.is_set():
                site,task=await take_next_task()
                if task is None:
                    return
                try:
                    async with self.site_semaphores[site]:
                        await self.run_one(task,limit)
                finally:
                    site_queues[site].task_done()
        await asyncio.gather(*(slot() for _ in range(min(self.args.workers,total))))
        if self.stop_dispatch is not None and self.stop_dispatch.is_set():
            raise RuntimeError(self.stop_reason or "评测已停止以保护 ATE 沙箱容量")

    async def run(self):
        # Bind asyncio locks to the controller's running event loop. On Python 3.9,
        # constructing them in __init__ can leave contended locks attached to a
        # different loop and abort a multi-worker run.
        self.cli_lock=asyncio.Semaphore(self.args.kubectl_concurrency)
        self.stop_dispatch=asyncio.Event()
        self.site_semaphores={name:asyncio.Semaphore(self.args.site_workers)
                              for name in ("shopping","shopping_admin","gitlab","reddit")}
        await self.clean_orphans()
        for tier in self.args.tiers:
            group=[t for t in self.manifest if t["tier"]==tier]
            if self.args.max_tasks:
                group=group[:self.args.max_tasks]
            for limit in self.args.step_limits:
                await self.run_pool(group,limit)
        print(f"评测队列结束，结果记录：{self.results}",flush=True)

def parse_args():
    p=argparse.ArgumentParser(description="用 Mac 本地 kubectl-ate 管理沙箱，在远程服务器执行 WebArena 评测")
    p.add_argument("--worker-url",default="http://127.0.0.1:18765")
    p.add_argument("--model-label",required=True,help="记录用标签，例如 qwen3.5-4b")
    p.add_argument("--served-model-name",required=True,help="必须与 SGLang /v1/models 返回的 id 一致")
    p.add_argument("--model-url",default="http://127.0.0.1:30000/v1",help="服务器侧 SGLang endpoint")
    p.add_argument("--run-id",required=True,help="恢复时沿用同一个 run-id")
    p.add_argument("--results",help="JSONL 文件；默认 ./webarena_results/<run-id>_<model>.jsonl")
    p.add_argument("--workers",type=int,default=8,help="调度器允许的并发任务上限")
    p.add_argument("--site-workers",type=int,default=4,help="四个站点各自的并发上限；仍受 --workers 总并发上限约束")
    p.add_argument("--kubectl-concurrency",type=int,default=8,help="同时运行的 kubectl-ate 子进程上限")
    p.add_argument("--max-tasks",type=int,default=0,help="每个 tier 只运行前 N 个任务；0 表示全部")
    p.add_argument("--sites",default="",help="可选站点过滤，例如 shopping,shopping_admin")
    p.add_argument("--task-ids",default="",help="只运行指定的逗号分隔 task id；用于单题诊断，不改变完整评测清单")
    p.add_argument("--exclude-task-ids",default="",help="从本轮任务集排除指定的逗号分隔 task id")
    p.add_argument("--task-set", choices=("base", "curricula"), default="base",
                   help="base = base/ 下纯数字命名的主任务；curricula = S1-S4 分层任务")
    p.add_argument("--tiers",default="MAIN",
                   help="base 数据集用 MAIN；curricula 可用 S1,S2,S3,S4")
    p.add_argument("--step-limits",default="50,unlimited")
    p.add_argument("--max-attempts",type=int,default=2)
    p.add_argument("--poll-seconds",type=int,default=5)
    p.add_argument("--ready-timeout-seconds",type=int,default=600,
                   help="等待 ATE 沙箱 readyz 的最长时间；Shopping Admin 冷启动可能较慢")
    a=p.parse_args()
    if a.workers<1 or a.site_workers<1 or a.kubectl_concurrency<1 or a.max_attempts<1 or a.max_tasks<0 or a.ready_timeout_seconds<1: p.error("workers/site-workers/kubectl-concurrency/max-attempts/ready-timeout-seconds must be positive and max-tasks nonnegative")
    a.tiers=[x.strip().upper() for x in a.tiers.split(",") if x.strip()]
    a.sites=[x.strip().lower().replace("-","_") for x in a.sites.split(",") if x.strip()]
    a.task_ids={x.strip() for x in a.task_ids.split(",") if x.strip()}
    a.exclude_task_ids={x.strip() for x in a.exclude_task_ids.split(",") if x.strip()}
    if any(x not in ("shopping","shopping_admin","gitlab","reddit") for x in a.sites): p.error("sites must use shopping,shopping_admin,gitlab,reddit")
    a.step_limits=[x.strip().lower() for x in a.step_limits.split(",") if x.strip()]
    if not a.tiers or any(x not in TIERS for x in a.tiers): p.error("tiers must use MAIN,S1,S2,S3,S4")
    if a.task_set == "base" and a.tiers != ["MAIN"]:
        p.error("base tasks use --tiers MAIN")
    if a.task_set == "curricula" and "MAIN" in a.tiers:
        p.error("curricula tasks use S1,S2,S3,S4")
    if not a.step_limits or any(x not in ("50","unlimited") for x in a.step_limits): p.error("step-limits must use 50 and/or unlimited")
    a.results=a.results or str(Path("webarena_results")/(safe(a.run_id,30)+"_"+safe(a.model_label,20)+".jsonl"))
    return a

def main():
    args=parse_args()
    if not shutil_which("kubectl-ate"):
        raise SystemExit("找不到本机 kubectl-ate；请先确认它在 PATH 中。不会把 kubeconfig 复制到服务器。")
    result_path=Path(args.results).expanduser().resolve()
    result_path.parent.mkdir(parents=True,exist_ok=True)
    lockfile=result_path.with_suffix(result_path.suffix+".lock")
    with lockfile.open("w") as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise SystemExit("同一结果文件已有评测控制器在运行。")
        try:
            http_json(args.worker_url,"/health")
            manifest=http_json(args.worker_url,"/tasks?"+urllib.parse.urlencode({"set":args.task_set})).get("tasks",[])
            if args.task_set == "base":
                # The requested WebArena Lite base evaluation set contains only
                # digit-named JSON files. Ignore D1/P1 and SA_* review fixtures.
                manifest=[t for t in manifest if Path(t.get("task_config","")).stem.isdigit()]
            if args.exclude_task_ids:
                available={str(t.get("task_id")) for t in manifest}
                missing=sorted(args.exclude_task_ids-available)
                if missing:
                    raise SystemExit("指定排除任务不在当前任务清单中："+", ".join(missing))
                manifest=[t for t in manifest if str(t.get("task_id")) not in args.exclude_task_ids]
            if args.sites:
                manifest=[t for t in manifest if t.get("site") in args.sites]
            if args.task_ids:
                manifest=[t for t in manifest if str(t.get("task_id")) in args.task_ids]
                found={str(t.get("task_id")) for t in manifest}
                missing=sorted(args.task_ids-found)
                if missing:
                    raise SystemExit("指定任务不在当前任务清单/站点过滤结果中："+", ".join(missing))
            if not manifest: raise SystemExit("远程任务清单为空；请检查服务器 worker 和任务目录。")
            if args.task_set == "base":
                invalid=[t for t in manifest if t.get("tier") != "MAIN" or "/base/" not in t.get("task_config", "")]
                if invalid:
                    raise SystemExit("base 主任务清单校验失败：检测到非 base 文件或分层任务，已停止。")
            model_check=http_json(args.worker_url,"/model-check?"+urllib.parse.urlencode({"model_url":args.model_url,"model":args.served_model_name}))
            if not model_check.get("ok"):
                raise SystemExit("SGLang 检查失败："+str(model_check))
            label="主任务（base，纯数字文件名）" if args.task_set == "base" else "curricula 分层任务"
            print(f"预检通过：{len(manifest)} 个{label}，模型 {args.served_model_name}；Mac 沙箱账号 {ACCOUNT}",flush=True)
            try: asyncio.run(Runner(args,manifest).run())
            except KeyboardInterrupt: print("收到中断；活动沙箱会在下次启动时清理，已完成结果可续跑。",flush=True)
        except urllib.error.URLError as e:
            raise SystemExit(f"无法访问评测 worker {args.worker_url}：{e}; 先确认评测 worker 服务可达。")

def shutil_which(name):
    from shutil import which
    return which(name)

if __name__=="__main__": main()
