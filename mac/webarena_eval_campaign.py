#!/usr/bin/env python3
"""One-command WebArena main-task campaign: 4B/50, 4B/unlimited, 9B/50, 9B/unlimited."""
from __future__ import annotations
import argparse
import fcntl
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONTROLLER = ROOT / "webarena_eval_controller.py"
DEFAULT_RESULTS = ROOT / "webarena_results" / "wa-main-qwen35-campaign.jsonl"
PHASES = (
    ("qwen3.5-4b", "Qwen3.5-4B", "model/Qwen3.5-4B", "50"),
    ("qwen3.5-4b", "Qwen3.5-4B", "model/Qwen3.5-4B", "unlimited"),
    ("qwen3.5-9b", "Qwen3.5-9B", "model/Qwen3.5-9B", "50"),
    ("qwen3.5-9b", "Qwen3.5-9B", "model/Qwen3.5-9B", "unlimited"),
)
PHASE_KEYS = tuple(f"{label}:{limit}" for label, _served, _path, limit in PHASES)


def request_json(url: str, payload=None, timeout=30):
    body = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=body,
        method="GET" if payload is None else "POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"worker HTTP {exc.code}: {detail}") from exc


def main():
    p = argparse.ArgumentParser(description="按主任务顺序连续评测 Qwen3.5 4B/9B")
    p.add_argument("--worker-url", default="http://127.0.0.1:18765")
    p.add_argument("--model-url", default="http://127.0.0.1:30000/v1")
    p.add_argument("--run-id", default="wa-main-qwen35")
    p.add_argument("--results", default=str(DEFAULT_RESULTS))
    p.add_argument("--start-phase", choices=PHASE_KEYS, default=PHASE_KEYS[0],
                   help="从指定阶段开始；例如 qwen3.5-9b:50 可跳过前面的 4B 阶段")
    p.add_argument("--workers", type=int, default=8,
                   help="调度任务总上限；需要平稳运行时建议保持 8")
    p.add_argument("--site-workers", type=int, default=4,
                   help="四个站点各自的并发上限；仍受 --workers 总并发上限约束")
    p.add_argument("--kubectl-concurrency", type=int, default=8,
                   help="同时运行的 kubectl-ate 子进程上限")
    p.add_argument("--max-attempts", type=int, default=2)
    p.add_argument("--poll-seconds", type=int, default=5)
    p.add_argument("--max-tasks", type=int, default=0,
                   help="只跑前 N 道纯数字文件名主任务用于短测；0 表示完整 542 道")
    p.add_argument("--exclude-task-ids", default="",
                   help="从本轮任务集排除指定的逗号分隔 task id，例如 61,378,613")
    args = p.parse_args()
    if args.workers < 1 or args.site_workers < 1 or args.kubectl_concurrency < 1 or args.max_attempts < 1 or args.max_tasks < 0:
        p.error("workers/site-workers/kubectl-concurrency/max-attempts must be positive; max-tasks must be nonnegative")
    if not CONTROLLER.is_file():
        raise SystemExit(f"missing controller: {CONTROLLER}")
    from shutil import which
    if not which("kubectl-ate"):
        raise SystemExit("找不到 Mac 本机 kubectl-ate；请在配置好 kubeconfig 的终端运行。")

    base = args.worker_url.rstrip("/")
    health = request_json(base + "/health")
    query = urllib.parse.urlencode({"set": "base"})
    tasks = request_json(base + "/tasks?" + query).get("tasks", [])
    tasks = [t for t in tasks if Path(t.get("task_config", "")).stem.isdigit()]
    if len(tasks) != 542 or any(t.get("tier") != "MAIN" or "/base/" not in t.get("task_config", "") for t in tasks):
        raise SystemExit(f"主任务清单预检失败：预期 542 个纯数字文件名的 base 主任务，实际 {len(tasks)}；停止评测。")
    excluded={x.strip() for x in args.exclude_task_ids.split(",") if x.strip()}
    available={str(t.get("task_id")) for t in tasks}
    missing=sorted(excluded-available)
    if missing:
        raise SystemExit("指定排除任务不在 base 数字任务集中："+", ".join(missing))
    tasks=[t for t in tasks if str(t.get("task_id")) not in excluded]

    result_path = Path(args.results).expanduser().resolve()
    result_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = result_path.with_suffix(result_path.suffix + ".campaign.lock")
    with lock_path.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("同一个 campaign 结果文件已有流水线在运行。")
        print(f"主任务预检通过：{len(tasks)} 道纯数字文件名任务；排除={','.join(sorted(excluded)) or '-'}；workers={args.workers}；remote worker={health}", flush=True)
        start_index=PHASE_KEYS.index(args.start_phase)
        selected_phases=PHASES[start_index:]
        print(f"从阶段 {args.start_phase} 开始；之前阶段不会调度未完成任务。", flush=True)
        for label, served, model_path, limit in selected_phases:
            print(f"\n=== 切换/确认 {served}；开始 {limit} 步 ===", flush=True)
            switched = request_json(
                base + "/model/switch",
                {"served_model_name": served, "model_path": model_path},
                timeout=1200,
            )
            if not switched.get("ready") or switched.get("served_model_name") != served:
                raise SystemExit(f"模型切换失败，流水线停止：{switched}")
            command = [
                sys.executable, str(CONTROLLER),
                "--worker-url", args.worker_url,
                "--model-label", label,
                "--served-model-name", served,
                "--model-url", args.model_url,
                "--run-id", args.run_id,
                "--results", str(result_path),
                "--workers", str(args.workers),
                "--site-workers", str(args.site_workers),
                "--kubectl-concurrency", str(args.kubectl_concurrency),
                "--max-attempts", str(args.max_attempts),
                "--poll-seconds", str(args.poll_seconds),
                "--task-set", "base",
                "--tiers", "MAIN",
                "--step-limits", limit,
            ]
            if args.max_tasks:
                command += ["--max-tasks", str(args.max_tasks)]
            if excluded:
                command += ["--exclude-task-ids", ",".join(sorted(excluded))]
            result = subprocess.run(command, check=False)
            if result.returncode:
                raise SystemExit(f"阶段失败（退出码 {result.returncode}），流水线暂停；修复后用相同 run-id 重启可续跑。")
        print(f"四阶段评测完成，记录：{result_path}", flush=True)


if __name__ == "__main__":
    main()
