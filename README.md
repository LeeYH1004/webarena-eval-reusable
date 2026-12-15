# WebArena Qwen evaluation bundle

This bundle collects the Mac-side campaign/controller, the server-side evaluation worker and ATE integration, the WebArena agent source used by the worker, and the exact WebCurriculums task-config snapshot copied on 2026-12-15.

## Layout

- `mac/`: campaign scheduler, local controller, and result summarizer.
- `server/benchmark_dev/`: remote worker, ATE proxy, evaluator bridge, WebArena copies, and runtime setup scripts.
- `server/stablewebarena/`: WebCurriculums task preparation/evaluation support modules used by the worker.
- `server/config_files/wa/train_webarena_lite_curriculum/base/`: task-config snapshot (570 JSON files; 542 numeric MAIN tasks). The runner excludes task IDs 61, 378, and 613 by default only when passed on the command line.
- `docs/`: original evaluation start notes.
- `config/`: editable examples for model and evaluation settings; never put secrets here.

## Provenance

The source server checkout was `/root/.jupyter/lab/workspaces/WebCurriculums`, branch `dev/weiqiu_curriculum_v2`, commit `27af7548fc0cb2980815a1fb5dd08feda0c0949d`. Several required files were untracked in that checkout; this bundle contains the copied versions. The `benchmark_dev/webarena_upstream/UPSTREAM_COMMIT` file records the upstream WebArena revision for that copy. Keep upstream license/copyright files with any redistributed upstream source.

This bundle is source/configuration only. It does not include model weights, Python/Playwright runtime, Kubernetes credentials, ATE cluster services, or the benchmark websites. A fresh machine still needs the supported Mac `kubectl-ate`/kubeconfig, a reachable WebCurriculums worker, the ATE services, and a model server.

## Quick start

1. Configure SSH forwarding so local port `18766` reaches remote worker port `18765`, and local `30000` reaches the model API.
2. Install `kubectl-ate` and configure the account `custom-user-1000057343` in the local kubeconfig.
3. Deploy the contents of `server/` into the matching paths under the WebCurriculums checkout. Review site-specific environment values before starting `benchmark_dev/scripts/start_webarena_worker.sh`.
4. Edit `config/models.example.yaml` for the model served name and server model path. The campaign code also has a `PHASES` list that must be updated when adding a new model label/path.
5. Run `python3 mac/webarena_eval_campaign.py --help`, then pass explicit worker/model URLs, run ID, results path, model phase, concurrency, and exclusions.

See `docs/WebArena评测启动说明.md` for the original run parameters. Do not reuse a run ID with a different task set or model configuration.
