#!/usr/bin/env python3
"""Prepare and verify a new-MR task on a restored, exclusively owned GitLab slot.

prepare defaults to a read-only plan. Profiles for an already-curated clean
baseline can produce a usable read-only manifest. --apply closes only the baseline MRs named
in the profile. Unknown opened MRs or unexpected branch commits stop preparation.
verify checks persisted API state against the preparation manifest; it is a
standalone check and is not automatically wired into the WebArena evaluators.

Dependencies: playwright and the existing benchmark Chromium installation.
"""
import argparse
import ast
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROFILE = ROOT / "config_files/task_preparations/gitlab_train_644.json"
DEFAULT_BROWSER = "/root/.cache/ms-playwright/chromium-1076/chrome-linux/chrome"


def account_config():
    path = ROOT.parent / "WebAgent-R1/WebAgent-R1/Train/VisualAgentBench/VAB-WebArena-Lite/browser_env/env_config.py"
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "ACCOUNTS"
            for target in node.targets
        ):
            return ast.literal_eval(node.value)["gitlab"]
    raise RuntimeError("Benchmark GitLab account configuration not found")


class GitLabAPI:
    def __init__(self, context, base_url, csrf):
        self.context = context
        self.base_url = base_url
        self.headers = {"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest"}

    def request(self, method, path, data=None):
        try:
            response = self.context.request.fetch(
                self.base_url + path, method=method, headers=self.headers,
                data=data, timeout=60000,
            )
        except Exception:
            raise RuntimeError(
                f"GitLab {method} {path} did not return a response; inspect saved state before retrying a write"
            ) from None
        if response.status != 200:
            raise RuntimeError(f"GitLab {method} {path} returned HTTP {response.status}")
        return response.json(), response.headers

    def get(self, path):
        return self.request("GET", path)[0]

    def matching_merge_requests(self, project_id, profile):
        items, next_page = [], "1"
        while next_page:
            query = urlencode({
                "source_branch": profile["source_branch"],
                "target_branch": profile["target_branch"],
                "state": "all", "per_page": 100, "page": next_page,
            })
            batch, headers = self.request("GET", f"/api/v4/projects/{project_id}/merge_requests?{query}")
            items.extend(mr for mr in batch if
                         mr["source_project_id"] == project_id and
                         mr["target_project_id"] == project_id)
            next_page = headers.get("x-next-page", "")
        return items


@contextmanager
def authenticated_api(base_url, browser_path):
    from playwright.sync_api import sync_playwright

    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise RuntimeError("Provide an HTTP(S) GitLab base URL without credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise RuntimeError("GitLab base URL must contain only scheme, host, and port")
    account = account_config()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=browser_path, headless=True, args=["--no-sandbox"])
        try:
            context = browser.new_context()
            page = context.new_page()
            page.set_default_timeout(60000)
            try:
                page.goto(base_url + "/users/sign_in", wait_until="domcontentloaded")
                page.locator("#user_login").fill(account["username"])
                page.locator("#user_password").fill(account["password"])
                page.get_by_role("button", name="Sign in", exact=True).click()
                page.wait_for_url(lambda url: "/users/sign_in" not in url, wait_until="domcontentloaded")
                csrf = page.locator('meta[name="csrf-token"]').get_attribute("content")
            except Exception:
                raise RuntimeError("GitLab login failed; credential details suppressed") from None
            yield GitLabAPI(context, base_url, csrf)
        finally:
            browser.close()


def prepare(api, profile, apply):
    project = api.get("/api/v4/projects/" + quote(profile["project_path"], safe=""))
    project_id = project["id"]
    if profile.get("project_id", project_id) != project_id:
        raise RuntimeError("Project identity differs from the task profile")
    branch_heads = {}
    for role in ("source", "target"):
        branch = api.get(f"/api/v4/projects/{project_id}/repository/branches/" + quote(profile[role + "_branch"], safe=""))
        if branch["commit"]["id"] != profile[role + "_commit"]:
            raise RuntimeError(f"Unexpected {role} branch commit; restore the task baseline first")
        branch_heads[role] = branch["commit"]["id"]
    user = api.get("/api/v4/user")
    actor_username = profile.get("actor_username", profile["reviewer_username"])
    if user["username"] != actor_username or user["id"] != profile.get("actor_id", user["id"]):
        raise RuntimeError("Signed-in user differs from the task actor")
    if actor_username == profile["reviewer_username"]:
        reviewer = user
    else:
        candidates = api.get("/api/v4/users?" + urlencode({"username": profile["reviewer_username"]}))
        exact = [u for u in candidates if u["username"] == profile["reviewer_username"]]
        if len(exact) != 1:
            raise RuntimeError("Reviewer account does not resolve uniquely")
        reviewer = exact[0]
    if reviewer["id"] != profile.get("reviewer_id", reviewer["id"]):
        raise RuntimeError("Reviewer identity differs from the task profile")
    if profile.get("check_reviewer_eligibility"):
        eligible = api.get("/-/autocomplete/users.json?" + urlencode({
            "search": reviewer["username"], "active": "true", "project_id": project_id,
            "current_user": "true", "approval_rules": "true", "target_branch": profile["target_branch"]}))
        if not any(u["id"] == reviewer["id"] for u in eligible):
            raise RuntimeError("Required reviewer is not selectable in the project UI")
    before = api.matching_merge_requests(project_id, profile)
    expected = {item["iid"]: item for item in profile["baseline_merge_requests"]}
    before_by_iid = {mr["iid"]: mr for mr in before}
    for iid, baseline in expected.items():
        mr = before_by_iid.get(iid)
        if not mr or mr["id"] != baseline["id"] or mr["author"]["username"] != baseline["author_username"] or mr["created_at"] != baseline["created_at"]:
            raise RuntimeError(f"Baseline MR !{iid} identity differs from the profile")
        if mr["state"] not in {"opened", "closed"}:
            raise RuntimeError(f"Baseline MR !{iid} is {mr['state']}; restore the task baseline first")
    unknown = [mr["iid"] for mr in before if mr["state"] == "opened" and mr["iid"] not in expected]
    if unknown:
        raise RuntimeError(f"Unexpected opened MRs {unknown}; restore the slot instead of closing task results")
    to_close = [mr["iid"] for mr in before if mr["state"] == "opened"]
    if profile.get("baseline_policy") == "already_closed" and to_close:
        raise RuntimeError("Pinned curated baseline is not clean; restore the snapshot instead of closing MRs")
    if apply:
        for iid in to_close:
            api.request("PUT", f"/api/v4/projects/{project_id}/merge_requests/{iid}", {"state_event": "close"})
    after = api.matching_merge_requests(project_id, profile)
    remaining = [mr["iid"] for mr in after if mr["state"] == "opened"]
    if apply and remaining:
        raise RuntimeError(f"Preparation left conflicting opened MRs: {remaining}")
    _, headers = api.request("GET", f"/api/v4/projects/{project_id}")
    server_date = headers.get("date")
    if not server_date:
        raise RuntimeError("GitLab response lacks a server Date header for the preparation cutoff")
    return {
        "task": profile["task"], "base_url": api.base_url,
        "project_id": project_id, "project_path": project["path_with_namespace"],
        "source_branch": profile["source_branch"], "target_branch": profile["target_branch"],
        "branch_heads": branch_heads, "actor_id": user["id"], "actor_username": user["username"],
        "reviewer_id": reviewer["id"], "reviewer_username": reviewer["username"],
        "baseline_merge_requests": profile["baseline_merge_requests"],
        "pre_existing_matching_mr_ids": [mr["id"] for mr in before],
        "planned_close_iids": to_close, "closed_iids": to_close if apply else [],
        "remaining_opened_iids": remaining,
        "prepared": (apply or profile.get("allow_read_only_preparation", False)) and not remaining,
        "preparation_mode": "read_only_clean_snapshot" if not apply else "applied_baseline_preparation",
        "prepared_server_time_utc": parsedate_to_datetime(server_date).astimezone(timezone.utc).isoformat(),
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def verify(api, profile, prepared, iid):
    if not prepared.get("prepared") or prepared["task"] != profile["task"] or prepared["base_url"] != api.base_url:
        raise RuntimeError("A valid preparation manifest from this task and instance is required")
    if prepared["project_path"] != profile["project_path"] or any(
        prepared[role + "_branch"] != profile[role + "_branch"] for role in ("source", "target")
    ) or prepared["reviewer_username"] != profile["reviewer_username"]:
        raise RuntimeError("Preparation manifest differs from the task profile")
    if profile.get("actor_username") and (prepared.get("actor_username") != profile["actor_username"]
            or prepared.get("actor_id") != profile["actor_id"]):
        raise RuntimeError("Preparation actor differs from the task profile")
    if profile.get("reviewer_id") and prepared["reviewer_id"] != profile["reviewer_id"]:
        raise RuntimeError("Preparation reviewer differs from the task profile")
    project_id = prepared["project_id"]
    mr = api.get(f"/api/v4/projects/{project_id}/merge_requests/{iid}")
    created = datetime.fromisoformat(mr["created_at"].replace("Z", "+00:00"))
    cutoff = datetime.fromisoformat(prepared["prepared_server_time_utc"])
    checks = {
        "new_id": mr["id"] not in prepared["pre_existing_matching_mr_ids"],
        "created_after_preparation_cutoff": created >= cutoff,
        "opened": mr["state"] == "opened",
        "source_project": mr["source_project_id"] == project_id,
        "target_project": mr["target_project_id"] == project_id,
        "source_branch": mr["source_branch"] == profile["source_branch"],
        "target_branch": mr["target_branch"] == profile["target_branch"],
        "author": mr["author"]["id"] == prepared.get("actor_id", prepared["reviewer_id"]),
        "reviewer": prepared["reviewer_id"] in [user["id"] for user in mr["reviewers"]],
    }
    if profile.get("require_exact_reviewers"):
        checks["exact_reviewer_set"] = [u["id"] for u in mr["reviewers"]] == [prepared["reviewer_id"]]
    return {
        "task": profile["task"], "iid": mr["iid"], "id": mr["id"],
        "created_at": mr["created_at"], "state": mr["state"],
        "checks": checks, "score": int(all(checks.values())),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "verify"])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--browser", default=DEFAULT_BROWSER)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Close the profile's baseline MRs during prepare")
    parser.add_argument("--prepared-state", type=Path)
    parser.add_argument("--iid", type=int)
    args = parser.parse_args()
    if args.command == "verify" and (not args.prepared_state or args.iid is None or args.apply):
        parser.error("verify requires --prepared-state and --iid, and does not accept --apply")
    if args.command == "prepare" and (args.prepared_state or args.iid is not None):
        parser.error("--prepared-state and --iid are only used with verify")
    profile = json.loads(args.profile.read_text())
    try:
        with authenticated_api(args.base_url.rstrip("/"), args.browser) as api:
            if args.command == "prepare":
                result = prepare(api, profile, args.apply)
            else:
                result = verify(api, profile, json.loads(args.prepared_state.read_text()), args.iid)
    except RuntimeError as error:
        parser.exit(2, str(error) + "\n")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == "verify" and not result["score"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
