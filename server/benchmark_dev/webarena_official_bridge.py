"""Run the upstream WebArena agent against an already prepared ATE browser.

The ATE host owns browser creation, login, task fixtures, and scoring. This
process uses the upstream PromptAgent, prompt, observation processor, action
executor, and early-stop logic without modifying their source files.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import openai
from playwright.sync_api import sync_playwright

from agent.agent import PromptAgent
from agent import agent as upstream_agent_module
from browser_env import actions as upstream_actions
from agent.prompts.prompt_constructor import CoTPromptConstructor
from browser_env import ActionTypes, ScriptBrowserEnv, create_stop_action
from browser_env.helper_functions import get_action_description
from browser_env.utils import DetachedPage


def early_stop(trajectory, max_steps, thresholds, actions=None):
    """Verbatim text-mode stopping rule from the pinned WebArena run.py."""
    num_steps = (len(trajectory) - 1) / 2
    if num_steps >= max_steps:
        return True, f"Reach max steps {max_steps}"
    k = thresholds["parsing_failure"]
    last_k_actions = trajectory[1::2][-k:]
    if len(last_k_actions) >= k and all(
        action["action_type"] == ActionTypes.NONE for action in last_k_actions
    ):
        return True, f"Failed to parse actions for {k} times"
    k = thresholds["repeating_action"]
    last_k_actions = trajectory[1::2][-k:]
    action_seq = trajectory[1::2]
    if len(action_seq) == 0:
        return False, ""
    if actions is None:
        last_action = action_seq[-1]
        if last_action["action_type"] != ActionTypes.TYPE:
            if len(last_k_actions) >= k and all(
                upstream_actions.is_equivalent(action, last_action)
                for action in last_k_actions
            ):
                return True, f"Same action for {k} times"
        elif sum(
            upstream_actions.is_equivalent(action, last_action)
            for action in action_seq
        ) >= k:
            return True, f"Same typing action for {k} times"
        return False, ""
    last_k_actions = actions[-k:]
    last_action = actions[-1]
    if len(last_k_actions) >= k and all(action == last_action for action in last_k_actions):
        return True, f"Same action for {k} times"
    return False, ""
from llms.lm_config import LMConfig
from llms.tokenizers import Tokenizer


def append_json(path: Path, value: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(value, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def find_page(browser, initial_url: str):
    pages = [page for context in browser.contexts for page in context.pages]
    matches = [page for page in pages if page.url == initial_url]
    if len(matches) == 1:
        return matches[0]
    nonblank = [page for page in pages if page.url != "about:blank"]
    if len(nonblank) == 1:
        return nonblank[0]
    raise RuntimeError(
        f"WebArena CDP page is ambiguous: {len(matches)} exact, {len(nonblank)} nonblank"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cdp-url", required=True)
    parser.add_argument("--initial-url", required=True)
    parser.add_argument("--intent", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--model-url", required=True)
    parser.add_argument("--step-limit", required=True)
    parser.add_argument("--trace", required=True)
    parser.add_argument("--prompt-path", required=True)
    args = parser.parse_args()
    openai.api_base = args.model_url.rstrip("/")
    openai.api_key = os.environ.get("OPENAI_API_KEY", "EMPTY")
    upstream_call_llm = upstream_agent_module.call_llm

    def sglang_compatible_call_llm(config, messages, **_provider_options):
        # Upstream encodes few-shot examples as named system messages.
        # SGLang accepts the same text when sent with standard example roles.
        if isinstance(messages, list):
            normalized = []
            for message in messages:
                message = dict(message)
                if message.get("name") == "example_user":
                    message["role"] = "user"
                    message.pop("name", None)
                elif message.get("name") == "example_assistant":
                    message["role"] = "assistant"
                    message.pop("name", None)
                normalized.append(message)
            messages = normalized
        request_body = {
            "model": config.model,
            "messages": messages,
            "temperature": config.gen_config["temperature"],
            "top_p": config.gen_config["top_p"],
            "max_tokens": config.gen_config["max_tokens"],
            # Qwen3.5 thinks by default; that often consumed the action budget
            # and returned reasoning without the WebArena action fence.
            "chat_template_kwargs": {"enable_thinking": False},
        }
        request = urllib.request.Request(
            args.model_url.rstrip("/") + "/chat/completions",
            data=json.dumps(request_body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + openai.api_key},
            method="POST",
        )
        # High-concurrency SGLang batches can queue an action request longer
        # than the old 120-second client deadline. Let the response arrive
        # instead of terminating the official agent while the server is working.
        request_timeout = float(os.environ.get("WEBARENA_MODEL_REQUEST_TIMEOUT_SECONDS", "600"))
        try:
            with urllib.request.urlopen(request, timeout=request_timeout) as api_response:
                response = json.loads(api_response.read().decode("utf-8"))["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:1000]
            raise RuntimeError(f"SGLang HTTP {exc.code}: {detail}") from exc
        # Qwen often expresses the upstream scroll command as
        # `scroll [direction=down]` or `scroll [down=down]`. These are
        # semantically the same action, but WebArena's original parser accepts
        # only `scroll [down|up]`; normalize this equivalent spelling before
        # handing the response to the unchanged upstream PromptAgent parser.
        return re.sub(
            r"(?i)scroll\s*\[(?:direction\s*=\s*)?(up|down)(?:\s*=\s*(?:up|down))?\]",
            lambda match: f"scroll [{match.group(1).lower()}]",
            response,
        )

    upstream_agent_module.call_llm = sglang_compatible_call_llm

    config = LMConfig(
        provider="openai",
        model=args.model,
        mode="chat",
        gen_config={
            # Match upstream WebArena run.py defaults. Greedy decoding (the
            # previous temperature=0 override) made Qwen repeat ineffective
            # clicks/scrolls across episodes.
            "temperature": 1.0,
            "top_p": 0.9,
            "context_length": 0,
            # Qwen3.5 emits a reasoning preamble before its fenced WebArena
            # action. The upstream GPT-3.5 default of 384 truncated many
            # completions before the action, producing NONE and false 0s.
            "max_tokens": 2048,
            "stop_token": None,
            # Match the pinned upstream run.py observation budget exactly.
            "max_obs_length": 3840,
            # Match the upstream run.py default; malformed outputs are
            # handled by the original PromptAgent retry logic.
            "max_retry": 1,
        },
    )
    # The upstream tokenizer is GPT-specific. It only budgets observations;
    # the actual model request still names the SGLang served model.
    tokenizer = Tokenizer("openai", "gpt-3.5-turbo")
    prompt = CoTPromptConstructor(args.prompt_path, config, tokenizer)
    agent = PromptAgent("id_accessibility_tree", config, prompt)
    trace = Path(args.trace)
    max_steps = float("inf") if args.step_limit == "unlimited" else int(args.step_limit)
    # Match the pinned upstream run.py defaults: three parse failures and
    # five identical action descriptions before stopping.
    thresholds = {"parsing_failure": 3, "repeating_action": 5}
    model_seconds = 0.0
    action_seconds = 0.0
    steps = 0
    answer = ""
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp_url)
        page = find_page(browser, args.initial_url)
        env = ScriptBrowserEnv(
            observation_type="accessibility_tree",
            # Keep the upstream observation processor, but expose the current
            # viewport so scrolling changes what the model can see. With the
            # full-page tree truncated to 1920 tokens, reviews below the fold
            # were never present in the prompt even after scrolling.
            current_viewport_only=True,
            viewport_size=page.viewport_size or {"width": 1280, "height": 720},
            # The upstream WebArena evaluation entrypoint forces this delay.
            # It allows asynchronous website mutations and route transitions to
            # settle before the next accessibility snapshot is observed.
            sleep_after_execution=3.0,
        )
        env.context = page.context
        env.page = page
        env.reset_finished = True
        client = page.context.new_cdp_session(page)
        client.send("Accessibility.enable")
        page.client = client
        env.page.set_default_timeout(120000)
        env.page.set_default_navigation_timeout(120000)
        observation = env._get_obs()
        info = {
            "page": DetachedPage(env.page.url, ""),
            "fail_error": "",
            "observation_metadata": env._get_obs_metadata(),
        }
        state = {"observation": observation, "info": info}
        trajectory = [state]
        metadata = {"action_history": ["None"]}
        while True:
            # The upstream runner counts its rendered action-description list
            # (not semantic action equivalence) for repeat-stop detection.
            stop, reason = early_stop(
                trajectory, max_steps, thresholds, metadata["action_history"][1:]
            )
            if stop:
                action = create_stop_action(f"Early stop: {reason}")
            else:
                started = time.monotonic()
                action = agent.next_action(trajectory, args.intent, metadata)
                model_seconds += time.monotonic() - started
            trajectory.append(action)
            steps += 1
            try:
                description = get_action_description(
                    action,
                    state["info"]["observation_metadata"],
                    action_set_tag="id_accessibility_tree",
                    prompt_constructor=prompt,
                )
            except Exception:
                description = action.get("raw_prediction", "")
            metadata["action_history"].append(description)
            record = {
                "step": steps,
                "url": env.page.url,
                "action_type": str(action["action_type"]),
                "action": description,
                "raw_prediction": action.get("raw_prediction", ""),
                "time": time.time(),
            }
            obs_text = state["observation"].get("text", "")
            node_map = state["info"]["observation_metadata"].get("text", {}).get("obs_nodes_info", {})
            target_id = str(action.get("element_id", ""))
            record["observation_chars"] = len(obs_text)
            record["ax_node_count"] = len(node_map)
            if target_id:
                record["target_id_present"] = target_id in node_map
            try:
                record["scroll_metrics"] = env.page.evaluate(
                    "() => ({top: window.scrollY, height: document.documentElement.scrollHeight, viewport: window.innerHeight})"
                )
            except Exception:
                pass
            if (action["action_type"] in (ActionTypes.NONE, ActionTypes.STOP)
                    or (target_id and target_id not in node_map)):
                record["observation_excerpt"] = obs_text[:4000]
            if action["action_type"] != ActionTypes.STOP:
                selector = None
                if action["action_type"] in (ActionTypes.CLICK, ActionTypes.TYPE) and action.get("element_id"):
                    try:
                        nodes = state["info"]["observation_metadata"]["text"]["obs_nodes_info"]
                        node = nodes.get(str(action["element_id"]))
                        if node and node.get("backend_id"):
                            resolved = env.page.client.send("DOM.resolveNode", {"backendNodeId": int(node["backend_id"])})
                            object_id = resolved.get("object", {}).get("objectId")
                            if object_id:
                                marker = "swa-official-step-" + str(steps)
                                env.page.client.send("Runtime.callFunctionOn", {"objectId": object_id, "functionDeclaration": "function(marker) { this.setAttribute('data-swa-official-target', marker); }", "arguments": [{"value": marker}]})
                                selector = f'[data-swa-official-target="{marker}"]'
                    except Exception:
                        selector = None
                print("OFFICIAL_BEFORE=" + json.dumps({"step": steps, "action_type": str(action["action_type"]), "selector": selector, "url": env.page.url}), flush=True)
                if input().strip() != "CONTINUE":
                    raise RuntimeError("Host rejected WebArena action before execution")
            if action["action_type"] == ActionTypes.STOP:
                answer = str(action.get("answer", ""))
                record["answer"] = answer
                append_json(trace, record)
                break
            started = time.monotonic()
            original_mouse_click = upstream_actions.execute_mouse_click
            if action["action_type"] in (ActionTypes.CLICK, ActionTypes.TYPE) and selector:
                # ATE-routed pages can silently miss the upstream coordinate
                # target. Use the exact AX node, but fail quickly if an overlay
                # blocks it; the host will retry the whole episode in a fresh actor.
                upstream_actions.execute_mouse_click = (
                    lambda _x, _y, current_page:
                    current_page.locator(selector).click(timeout=10000)
                )
                record["target_mode"] = (
                    "ax_dom_type_focus" if action["action_type"] == ActionTypes.TYPE
                    else "ax_dom_locator"
                )
            try:
                observation, _, terminated, _, info = env.step(action)
            finally:
                upstream_actions.execute_mouse_click = original_mouse_click
            action_seconds += time.monotonic() - started
            record["url_after"] = env.page.url
            record["fail_error"] = info.get("fail_error", "")
            append_json(trace, record)
            print("OFFICIAL_AFTER=" + json.dumps({"step": steps, "url": env.page.url, "fail_error": record["fail_error"]}), flush=True)
            if input().strip() != "CONTINUE":
                raise RuntimeError("Host rejected WebArena action after execution")
            # Match the pinned upstream run.py: preserve the observation and
            # info after a failed action, then let the agent choose its next step.
            # An action-level fail_error must not abort the whole episode.
            state = {"observation": observation, "info": info}
            trajectory.append(state)
            if terminated:
                break
        print(
            "OFFICIAL_RESULT="
            + json.dumps(
                {
                    "answer": answer,
                    "steps": steps,
                    "final_url": env.page.url,
                    "model_api_seconds": round(model_seconds, 3),
                    "browser_action_seconds": round(action_seconds, 3),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
