# WebArena 主任务评测说明

本机运行控制器和 `kubectl-ate`；远端 WebCurriculums worker 运行浏览器 driver；SGLang 提供模型。评测集固定为 `config_files/wa/train_webarena_lite_curriculum/base/` 下纯数字文件名的 JSON（542 道 MAIN 任务）。worker manifest 另含 28 个带 D1/P1/SA 前缀的辅助项，不纳入正式评测。沙箱账号固定为 `custom-user-1000057343`。

## 启动前检查

本机需要已建立 SSH 转发：worker `18766`、SGLang `30000`。确认 worker、模型和任务清单：

```bash
curl -fsS http://127.0.0.1:18766/health
curl -fsS 'http://127.0.0.1:18766/model-check?model_url=http%3A%2F%2F127.0.0.1%3A30000%2Fv1&model=Qwen3.5-9B'
curl -fsS http://127.0.0.1:30000/v1/models
curl -fsS 'http://127.0.0.1:18766/tasks?set=base' | python3 -c 'import json,sys,pathlib; d=json.load(sys.stdin); t=[x for x in d["tasks"] if pathlib.Path(x["task_config"]).stem.isdigit()]; print(len(t), "numeric tasks")'
kubectl-ate get actor -a custom-user-1000057343
```

worker 的 `/health` 应报告 570 个任务、正确的 ATE 账号；`/v1/models` 的模型 ID 必须和启动参数相同。若 worker 仍在 `18765`，把下方 `--worker-url` 改成实际转发端口。

## 单题验证

已在 2026-12-10 用当前 Qwen3.5-9B、`base/18.json`、并发 1 完成真实 ATE 执行：`score=1.0`、`completed=true`、`sandbox_deleted=true`，轨迹记录 6 步。结果在 `webarena_results/wa-single-verified-9b-20261210.jsonl`，服务器轨迹在 `benchmark_dev/results/episodes/wa-single-verified-9b-20261210/`。

## 4B 与 9B 全量主任务

下面命令按顺序切换到 4B、运行 50 步和不限步数，再切换到 9B、运行同两档；每个阶段都使用 542 道纯数字文件名的 `base` 主任务。它只会在用户本机终端启动：

```bash
cd "/Users/liyuhang/Documents/Codex/2026-12-03/w-x-z/outputs"
python3 webarena_eval_campaign.py \
  --worker-url http://127.0.0.1:18766 \
  --model-url http://127.0.0.1:30000/v1 \
  --run-id wa-main-qwen35-base-60c-fresh-v2-20261211 \
  --results webarena_results/wa-main-qwen35-base-60c-fresh-v2-20261211.jsonl \
  --workers 60 \
  --site-workers 60 \
  --kubectl-concurrency 60 \
  --exclude-task-ids 61,378,613 \
  --max-attempts 2
```

`--workers 60` 限制同一时间的总评测任务数；`--site-workers 60` 为四个站点分别设置单站并发上限 60。`--kubectl-concurrency 60` 保持 ATE/Kubernetes 控制 API 操作上限为 60；站点队列轮转派发，总评测任务仍不超过 60。`--exclude-task-ids 61,378,613` 跳过缺少 SQL fixture 的 Shopping Admin 题，本轮有效任务数为 539。每题结束会等待 actor 从 ATE 列表消失再记为已删除；`completed=true` 表示评测成功并确认清理，模型对错看 `score`。如果 ATE 没有 worker 空间，控制器会停止派发并保留未删 actor 的状态。

恢复时可用 `--start-phase qwen3.5-4b:unlimited` 跳过 4B/50 阶段，或用 `--start-phase qwen3.5-9b:50` 从 9B/50 开始。控制器仍会在所选阶段内跳过已有 `completed=true` 的题。

## 结果与轨迹

```bash
tail -n 0 -F webarena_results/wa-main-qwen35-base-60c-fresh-v2-20261211.jsonl
python3 webarena_summarize.py webarena_results/wa-main-qwen35-base-60c-fresh-v2-20261211.jsonl
```

每条记录的 `trace` 指向服务器 `benchmark_dev/results/episodes/` 中的 JSONL 轨迹；每次 episode 另保存 Playwright trace zip。`score=null` 且 `error` 非空表示流程/准备失败；`score=0` 表示评分器正常运行但任务未通过。管理站任务若需要独立 SQL fixture，必须配置 `WEBARENA_ADMIN_SQL_ARGV`，否则会得到带错误的失败记录，不应计作模型 0 分。

`score=null` 且 `error` 非空表示流程或题目准备失败；`score=0` 表示评分器运行成功但 agent 未完成任务。2026-12-11 排查时，批量 Shopping 准备失败来自登录会话未建立，修复后 `base/457` 与交易任务 `base/328` 均能完成；Admin 时区和登录问题也分别由 `base/550`、`base/351` 验证修复，`base/266` 得到 `score=1.0`。单题 `base/2003` 仍可能因为站点没有提供有效 Magento form key 而准备失败，这类单题异常允许留在结果中。Admin 任务 `base/61`、`base/378`、`base/613` 依赖独立 SQL fixture；未配置时会失败，应按数据准备问题单独看待。
