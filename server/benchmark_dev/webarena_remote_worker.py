#!/usr/bin/env python3
"""Remote WebArena HTTP worker for the Mac-side kubectl-ate controller."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASK_ROOT = ROOT / "config_files/wa/train_webarena_lite_curriculum"
MANIFEST_PATH = TASK_ROOT / "training_manifest.json"
RUNTIME = ROOT / "benchmark_dev/runtime"
JOBS_DIR = RUNTIME / "worker-jobs"
LOGS_DIR = RUNTIME / "logs"
DRIVER = ROOT / "benchmark_dev/webarena_eval_driver.py"
JUDGE_ENV = RUNTIME / "judge.env"
ROUTER_URL = os.environ.get("ATE_ROUTER_URL", "http://atenet-router.ate-system.svc.cluster.local").rstrip("/")
ACCOUNT = os.environ.get("ATE_ACCOUNT", "custom-user-1000057343")
MODEL_URL_DEFAULT = os.environ.get("SGLANG_MODEL_URL", "http://127.0.0.1:30000/v1")
HOST = os.environ.get("WEBARENA_WORKER_HOST", "127.0.0.1")
PORT = int(os.environ.get("WEBARENA_WORKER_PORT", "18765"))
MAX_MODEL_START_SECONDS = int(os.environ.get("SGLANG_START_TIMEOUT", "1100"))

RUNTIME.mkdir(parents=True, exist_ok=True)
JOBS_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)
LOCK = threading.RLock()
JOBS: dict[str, dict] = {}
MODEL_PROC: subprocess.Popen | None = None
MODEL_NAME: str | None = None
MODEL_PATH: str | None = None
MODEL_PGID_FILE = RUNTIME / "sglang.pgid"
SITE_HOSTS = {
    "shopping_admin": "localhost:8002",
    "shopping": "localhost:8006",
    "reddit": "localhost:8080",
    "gitlab": "metis.lti.cs.cmu.edu:9001",
}


def jdump(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def safe_id(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", value)[:100]


def load_private_env() -> None:
    """Load runner-only key/value settings without printing their values."""
    if not JUDGE_ENV.exists():
        return
    for line in JUDGE_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name, value = name.strip(), value.strip().strip("\"'")
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            os.environ.setdefault(name, value)


def task_index() -> tuple[list[dict], int]:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    tasks = []
    curriculum_count = 0
    for entry in manifest.get("tasks", {}).values():
        config = entry.get("config_file", "")
        if config.startswith("curricula/"):
            curriculum_count += 1
        if not config.startswith("base/"):
            continue
        tasks.append({
            "task_key": config,
            "task_id": str(entry.get("display_task_id", entry.get("task_id"))),
            "tier": "MAIN",
            "site": entry["platform"],
            "task_config": (TASK_ROOT / config).as_posix(),
        })
    tasks.sort(key=lambda t: (int(Path(t["task_key"]).stem) if Path(t["task_key"]).stem.isdigit() else 10**12,
                              t["site"], t["task_key"]))
    return tasks, curriculum_count


TASKS, CURRICULUM_COUNT = task_index()
TASK_BY_KEY = {t["task_key"]: t for t in TASKS}


def http_get_json(url: str, timeout: float = 10, headers: dict | None = None) -> tuple[int, dict | str]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return response.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return exc.code, raw
    except urllib.error.URLError as exc:
        return 0, str(exc.reason)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_get_no_redirect(url: str, timeout: float = 10, headers: dict | None = None):
    """Return the first HTTP response without following app-level redirects."""
    req = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read(65536)
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read(65536)
    except urllib.error.URLError as exc:
        return 0, {}, str(exc.reason).encode()


def model_status(base_url: str, expected: str | None = None) -> dict:
    url = base_url.rstrip("/") + "/models"
    status, body = http_get_json(url, timeout=8)
    ids = []
    if status == 200 and isinstance(body, dict):
        ids = [str(x.get("id")) for x in body.get("data", []) if isinstance(x, dict)]
    return {"ok": status == 200 and (expected is None or expected in ids),
            "http_status": status, "models": ids, "expected": expected}


def kill_process_group(pid: int, wait_seconds: float = 5) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.2)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def stop_job(job: dict) -> None:
    proc = job.get("proc")
    pid = proc.pid if proc else job.get("pgid")
    if pid:
        kill_process_group(int(pid))
    if proc:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    with LOCK:
        job["state"] = "cancelled"
        job["returncode"] = proc.returncode if proc else -signal.SIGTERM
        job["ended_at"] = time.time()
        job.pop("proc", None)
        persist_job(job)


def persist_job(job: dict) -> None:
    jdump(JOBS_DIR / (job["job_id"] + ".json"), {k: v for k, v in job.items() if k != "proc"})


def recover_stale_jobs() -> None:
    for path in JOBS_DIR.glob("*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            if job.get("state") != "running":
                continue
            pgid = int(job.get("pgid", 0))
            if pgid:
                kill_process_group(pgid)
            job["state"] = "cancelled"
            job["returncode"] = -signal.SIGTERM
            job["error"] = "worker restarted; stale driver process group terminated"
            job["ended_at"] = time.time()
            jdump(path, job)
        except Exception:
            continue


def read_last_result(text: str) -> dict | None:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "score" in value and "duration_seconds" in value:
            return value
    return None


def run_driver(job: dict, payload: dict, task: dict) -> None:
    job_id = job["job_id"]
    log_path = Path(job["log_path"])
    env = os.environ.copy()
    env["ATE_ACCOUNT"] = ACCOUNT
    env.setdefault("SGLANG_API_KEY", "EMPTY")
    command = [
        sys.executable, str(DRIVER),
        "--task-config", task["task_config"],
        "--task-id", str(payload["task_id"]),
        "--task-tier", str(payload.get("tier", "MAIN")),
        "--site", str(payload["site"]),
        "--model", str(payload["model"]),
        "--model-url", str(payload.get("model_url") or MODEL_URL_DEFAULT),
        "--step-limit", str(payload["step_limit"]),
        "--run-id", str(payload["run_id"]),
        "--attempt", str(int(payload.get("attempt", 1))),
        "--actor", str(payload["actor"]),
        "--router-url", ROUTER_URL,
    ]
    started = time.time()
    with log_path.open("w", encoding="utf-8", buffering=1) as log:
        log.write("COMMAND " + json.dumps(command, ensure_ascii=False) + "\n")
        proc = subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1,
                                start_new_session=True)
        with LOCK:
            job["proc"] = proc
            job["pgid"] = proc.pid
            persist_job(job)
        output = []
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                log.write(line)
                output.append(line)
                if len(output) > 2000:
                    output.pop(0)
            returncode = proc.wait()
            result = read_last_result("".join(output))
            with LOCK:
                job["state"] = "completed" if returncode == 0 and result and result.get("score") is not None else "failed"
                job["returncode"] = returncode
                job["result"] = result
                job["error"] = (result or {}).get("error") or (None if job["state"] == "completed" else "native runner did not write a valid score")
                job["started_at"] = started
                job["ended_at"] = time.time()
                job.pop("proc", None)
                persist_job(job)
        except BaseException as exc:
            try:
                kill_process_group(proc.pid)
            except Exception:
                pass
            with LOCK:
                job["state"] = "failed"
                job["returncode"] = proc.poll()
                job["error"] = f"{type(exc).__name__}: {exc}"
                job["ended_at"] = time.time()
                job.pop("proc", None)
                persist_job(job)


def start_model(served_name: str, model_path: str) -> dict:
    global MODEL_PROC, MODEL_NAME, MODEL_PATH
    if served_name not in ("Qwen3.5-4B", "Qwen3.5-9B"):
        raise ValueError("served_model_name must be Qwen3.5-4B or Qwen3.5-9B")
    expected_path = ROOT / "model" / served_name
    requested = (ROOT / model_path).resolve() if not Path(model_path).is_absolute() else Path(model_path).resolve()
    if requested != expected_path.resolve() or not requested.is_dir():
        raise ValueError("model_path must point to the downloaded model inside this project")
    with LOCK:
        active = [j["job_id"] for j in JOBS.values() if j.get("state") == "running"]
    if active:
        raise RuntimeError("cannot switch model while evaluation jobs are active")
    current = model_status(MODEL_URL_DEFAULT, served_name)
    if current["ok"]:
        MODEL_NAME, MODEL_PATH = served_name, str(requested)
        return {"ready": True, "served_model_name": served_name, "already_running": True}
    managed_pgid = MODEL_PROC.pid if MODEL_PROC and MODEL_PROC.poll() is None else None
    if managed_pgid is None and MODEL_PGID_FILE.exists():
        try:
            candidate = int(MODEL_PGID_FILE.read_text().strip())
            cmdline = Path(f"/proc/{candidate}/cmdline").read_bytes().replace(b"\0", b" ")
            if b"sglang" in cmdline:
                managed_pgid = candidate
        except Exception:
            pass
    if managed_pgid:
        kill_process_group(managed_pgid)
        try:
            if MODEL_PROC:
                MODEL_PROC.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        MODEL_PGID_FILE.unlink(missing_ok=True)
    else:
        # Do not kill an unmanaged listener; it may belong to another service.
        status, _ = http_get_json(MODEL_URL_DEFAULT.rstrip("/") + "/models", timeout=4)
        if status not in (0, 404, 502, 503):
            raise RuntimeError("port 30000 is already serving a different unmanaged model")
    log_path = LOGS_DIR / f"sglang-{served_name}.log"
    env = os.environ.copy()
    env["CUDA_HOME"] = os.environ.get("CUDA_HOME", str(RUNTIME / "cuda"))
    env["PATH"] = os.pathsep.join((
        str(Path(env["CUDA_HOME"]) / "bin"),
        str(RUNTIME / "sglang-venv" / "bin"),
        str(RUNTIME / "bin"),
        env.get("PATH", ""),
    ))
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("SGLANG_DEEPGEMM_PDL", "false")
    env.setdefault("SGLANG_CACHE_DIR", str(RUNTIME / "sglang-cache"))
    env.setdefault("TRITON_CACHE_DIR", str(RUNTIME / "triton-cache"))
    visible_devices = os.environ.get("SGLANG_CUDA_VISIBLE_DEVICES", "0")
    selected_devices = [device.strip() for device in visible_devices.split(",") if device.strip()]
    if not selected_devices:
        raise RuntimeError("SGLANG_CUDA_VISIBLE_DEVICES must select at least one GPU")
    env["CUDA_VISIBLE_DEVICES"] = visible_devices
    dp_size = int(os.environ.get("SGLANG_DP_SIZE", str(len(selected_devices))))
    if dp_size < 1 or dp_size > len(selected_devices):
        raise RuntimeError(
            f"SGLANG_DP_SIZE={dp_size} must be between 1 and the number of selected GPUs ({len(selected_devices)})"
        )
    command = [
        str(ROOT / "benchmark_dev/runtime/sglang-venv/bin/sglang"), "serve",
        "--model-path", str(requested), "--served-model-name", served_name,
        "--host", "127.0.0.1", "--port", "30000", "--tp-size", "1", "--dp-size", str(dp_size),
        "--context-length", "8192", "--mem-fraction-static", "0.80", "--trust-remote-code",
    ]
    with log_path.open("w", encoding="utf-8") as log:
        MODEL_PROC = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log,
                                      stderr=subprocess.STDOUT, start_new_session=True)
    MODEL_PGID_FILE.write_text(str(MODEL_PROC.pid), encoding="ascii")
    MODEL_NAME, MODEL_PATH = served_name, str(requested)
    deadline = time.monotonic() + MAX_MODEL_START_SECONDS
    while time.monotonic() < deadline:
        if MODEL_PROC.poll() is not None:
            raise RuntimeError(f"SGLang exited with code {MODEL_PROC.returncode}; see {log_path}")
        status = model_status(MODEL_URL_DEFAULT, served_name)
        if status["ok"]:
            return {"ready": True, "served_model_name": served_name, "already_running": False,
                    "model_path": str(requested), "log_path": str(log_path)}
        time.sleep(3)
    if MODEL_PROC and MODEL_PROC.poll() is None:
        kill_process_group(MODEL_PROC.pid)
    raise TimeoutError(f"SGLang did not become ready within {MAX_MODEL_START_SECONDS}s; see {log_path}")


class Handler(BaseHTTPRequestHandler):
    server_version = "WebArenaEvalWorker/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def send_json(self, status: int, value: dict):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body_json(self) -> dict:
        size = int(self.headers.get("Content-Length", "0"))
        value = json.loads(self.rfile.read(size) or b"{}")
        if not isinstance(value, dict):
            raise ValueError("JSON body must be an object")
        return value

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/health":
            self.send_json(200, {"ok": len(TASKS) == 570, "tasks": len(TASKS),
                                 "curricula_tasks": CURRICULUM_COUNT, "router": ROUTER_URL,
                                 "account": ACCOUNT, "model": MODEL_NAME,
                                 "semantic_judge_configured": all(os.environ.get(k) for k in ("OPENAI_API_KEY", "LLM_MODEL", "LLM_BASE_URL"))})
        elif parsed.path == "/tasks":
            if query.get("set", ["base"])[0] != "base":
                self.send_json(400, {"error": "this worker endpoint exposes the MAIN base task set only"})
            else:
                self.send_json(200, {"tasks": TASKS})
        elif parsed.path == "/model-check":
            base = query.get("model_url", [MODEL_URL_DEFAULT])[0]
            name = query.get("model", [None])[0]
            state = model_status(base, name)
            self.send_json(200 if state["ok"] else 503, state)
        elif parsed.path == "/ready":
            actor = query.get("actor", [""])[0]
            site = query.get("site", [""])[0].lower().replace("-", "_")
            if not actor or "/" in actor or ".." in actor:
                self.send_json(400, {"ready": False, "error": "actor must be a single actor name"})
                return
            route_headers = {"ate-target-actor": ACCOUNT + "/" + actor}
            if site in SITE_HOSTS:
                route_headers["Host"] = SITE_HOSTS[site]
            status, response_headers, body = http_get_no_redirect(
                ROUTER_URL + "/readyz", timeout=12,
                headers=route_headers,
            )
            readyz_status = status
            # Reddit's application serves a branded 404 at /readyz even when
            # the actor route is healthy. Confirm its actual site root instead.
            if status == 404 and site in SITE_HOSTS:
                status, response_headers, body = http_get_no_redirect(
                    ROUTER_URL + "/", timeout=12, headers=route_headers,
                )
            ready = 200 <= status < 400
            detail = body.decode("utf-8", "replace")[:1000]
            if status == 200:
                try:
                    parsed_body = json.loads(detail)
                    if isinstance(parsed_body, dict) and parsed_body.get("ready") is False:
                        ready = False
                    detail = parsed_body
                except (json.JSONDecodeError, TypeError):
                    pass
            self.send_json(200, {"ready": ready, "http_status": status,
                                 "readyz_status": readyz_status,
                                 "location": response_headers.get("location", ""), "detail": detail})
        elif parsed.path.startswith("/jobs/"):
            job_id = safe_id(parsed.path.rsplit("/", 1)[1])
            with LOCK:
                job = JOBS.get(job_id)
                if job is None:
                    path = JOBS_DIR / (job_id + ".json")
                    try:
                        job = json.loads(path.read_text(encoding="utf-8"))
                    except Exception:
                        job = None
                if job:
                    self.send_json(200, {k: v for k, v in job.items() if k != "proc"})
                else:
                    self.send_json(404, {"error": "unknown job"})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            data = self.body_json()
            if parsed.path == "/model/switch":
                state = start_model(str(data.get("served_model_name", "")), str(data.get("model_path", "")))
                self.send_json(200, state)
                return
            if parsed.path != "/jobs":
                self.send_json(404, {"error": "not found"})
                return
            key = str(data.get("task_key", ""))
            task = TASK_BY_KEY.get(key)
            if not task:
                self.send_json(400, {"error": "task_key is not in the pinned base manifest"})
                return
            for field in ("actor", "task_id", "site", "model", "step_limit", "run_id"):
                if not data.get(field):
                    self.send_json(400, {"error": f"missing {field}"})
                    return
            if data["site"] != task["site"] or str(data["task_id"]) != task["task_id"]:
                self.send_json(400, {"error": "task metadata does not match pinned manifest"})
                return
            if data["step_limit"] not in ("50", "unlimited"):
                self.send_json(400, {"error": "step_limit must be 50 or unlimited"})
                return
            job_id = uuid.uuid4().hex
            log_path = LOGS_DIR / f"episode-{job_id}.log"
            job = {"job_id": job_id, "state": "running", "returncode": None,
                   "result": None, "error": None, "task_key": key,
                   "log_path": str(log_path), "created_at": time.time(), "pgid": None}
            with LOCK:
                JOBS[job_id] = job
                persist_job(job)
            threading.Thread(target=run_driver, args=(job, data, task), daemon=True).start()
            self.send_json(202, {"job_id": job_id, "state": "running"})
        except Exception as exc:
            self.send_json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        if not parsed.path.startswith("/jobs/"):
            self.send_json(404, {"error": "not found"})
            return
        job_id = safe_id(parsed.path.rsplit("/", 1)[1])
        with LOCK:
            job = JOBS.get(job_id)
            if job is None:
                path = JOBS_DIR / (job_id + ".json")
                try:
                    job = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    job = None
        if not job:
            self.send_json(404, {"error": "unknown job"})
        elif job.get("state") == "running":
            stop_job(job)
            with LOCK:
                JOBS[job_id] = job
            self.send_json(200, {"job_id": job_id, "state": "cancelled"})
        else:
            self.send_json(200, {"job_id": job_id, "state": job.get("state")})


def main() -> None:
    load_private_env()
    if len(TASKS) != 570:
        raise SystemExit(f"Pinned base task set must have 570 entries; found {len(TASKS)}")
    recover_stale_jobs()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"WebArena worker listening on {HOST}:{PORT}; tasks={len(TASKS)}; router={ROUTER_URL}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        for job in list(JOBS.values()):
            if job.get("state") == "running":
                stop_job(job)
        if MODEL_PROC and MODEL_PROC.poll() is None:
            kill_process_group(MODEL_PROC.pid)
        elif MODEL_PGID_FILE.exists():
            try:
                kill_process_group(int(MODEL_PGID_FILE.read_text().strip()))
            except Exception:
                pass


if __name__ == "__main__":
    main()
