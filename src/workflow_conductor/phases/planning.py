"""Phase 2: Workflow planning via Composer MCP server.

Uses mcp-agent's Agent + AugmentedLLM to call the Workflow Composer's
MCP tools (plan_workflow, estimate_variants, etc.) and produce a WorkflowPlan.
Plan fields that the LLM's text reply does not give as JSON come from the
plan_workflow calls and replies in the LLM's history, which is read in the
format of the Google provider and of the Anthropic provider.

The run takes one plan, so planning stops when the history holds two
plan_workflow replies with different download commands or populations.
The workflow analyses one VCF file per chromosome, so planning also stops
when two requested regions of the plan lie on one chromosome. Both happen
before the validation gate and in a dry run. Data preparation later stops
when a requested region's file is not the one scanned for its chromosome.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from mcp_agent.agents.agent import Agent
from mcp_agent.workflows.llm.augmented_llm import RequestParams
from mcp_agent.workflows.llm.augmented_llm_anthropic import AnthropicAugmentedLLM

from workflow_conductor.models import PipelineState, WorkflowPlan
from workflow_conductor.phases.data_preparation import (
    _check_one_region_per_chromosome,
    _requested_regions,
)

if TYPE_CHECKING:
    from workflow_conductor.config import ConductorSettings

logger = logging.getLogger(__name__)

COMPOSER_INSTRUCTION = """You are a genomics workflow planning assistant.
You have access to tools from the 1000 Genomes Workflow Composer MCP server.

Available tools:
- plan_workflow: Create a workflow plan from a research intent
- estimate_variants: Estimate variant counts and data sizes for given regions
- generate_workflow: Generate a complete workflow.json
- list_known_regions: List available chromosomal regions
- list_populations: List available population groups

Use these tools to understand the user's research intent and create
a comprehensive workflow plan. Always call plan_workflow first, then
estimate_variants for the relevant regions."""


def _get_llm_class(provider: str) -> type:
    if provider == "anthropic":
        return AnthropicAugmentedLLM
    if provider == "google":
        from mcp_agent.workflows.llm.augmented_llm_google import GoogleAugmentedLLM  # noqa: I001

        return GoogleAugmentedLLM
    raise ValueError(f"Unsupported LLM provider: {provider}")


def _parse_plan_from_response(response: str) -> dict[str, Any]:
    """Try to extract structured plan data from the LLM response."""
    try:
        parsed: dict[str, Any] = json.loads(response)
        return parsed
    except (json.JSONDecodeError, TypeError):
        return {"description": response}


def _history_events(llm: Any) -> list[tuple[str, dict[str, Any]] | str]:
    """Return the tool calls and tool reply texts in the LLM's history, in order.

    A tool call is a (name, arguments) pair and a tool reply is its text.
    The Google provider's messages have ``parts`` with ``function_call`` and
    ``function_response``. The Anthropic provider's messages are dicts whose
    ``content`` is a string or a list of blocks; a ``tool_use`` block is a
    call and the text items of a ``tool_result`` block are replies.
    """
    events: list[tuple[str, dict[str, Any]] | str] = []
    if not hasattr(llm, "history"):
        return events
    try:
        history = llm.history.get()
    except Exception:
        return events

    for msg in history:
        if isinstance(msg, dict):
            content = msg.get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    events.append((block.get("name") or "", block.get("input") or {}))
                elif block.get("type") == "tool_result":
                    items = block.get("content")
                    events.extend(
                        item["text"]
                        for item in (items if isinstance(items, list) else [])
                        if isinstance(item, dict)
                        and item.get("type") == "text"
                        and item.get("text")
                    )
            continue
        for part in getattr(msg, "parts", None) or []:
            fc = getattr(part, "function_call", None)
            if fc:
                events.append(
                    (getattr(fc, "name", "") or "", getattr(fc, "args", {}) or {})
                )
            fr = getattr(part, "function_response", None)
            if fr and hasattr(fr, "response") and isinstance(fr.response, dict):
                for val in fr.response.get("result", []):
                    text = getattr(val, "text", None)
                    if text:
                        events.append(text)
    return events


def _check_one_plan(plans: list[dict[str, Any]]) -> None:
    """Raise if two plan_workflow replies differ in commands or populations.

    Both are compared as sets. A reply whose parameters_used names no
    populations matches any; an empty list means all populations.
    """
    scopes: list[tuple[list[str], list[str] | None]] = []
    for plan in plans:
        steps = plan.get("data_preparation", {}).get("steps", [])
        pops = (plan.get("parameters_used") or {}).get("populations")
        cmds = [c for s in steps for c in s.get("commands", [])]
        scopes.append((cmds, None if pops is None else list(pops)))
    for (cmds1, pops1), (cmds2, pops2) in itertools.combinations(scopes, 2):
        differ = []
        if set(cmds1) != set(cmds2):
            differ.append(("download commands", cmds1, cmds2))
        if pops1 is not None and pops2 is not None and set(pops1) != set(pops2):
            differ.append(("populations", pops1 or ["all"], pops2 or ["all"]))
        if differ:
            raise ValueError(
                "Planning returned two plans that differ in "
                + " and in ".join(
                    f"{what} (earlier plan: {', '.join(a) or 'none'}; "
                    f"later plan: {', '.join(b) or 'none'})"
                    for what, a, b in differ
                )
                + ". The run takes one plan, so ask again so that one plan "
                "covers the request, or split it into separate runs."
            )


def _extract_plan_data_from_history(llm: Any) -> dict[str, Any]:
    """Extract structured plan data from LLM tool calls in history.

    The text that generate_str() returns holds no tool results: the Google
    provider returns only text parts, and the Anthropic provider mixes prose
    with "[Calling tool ...]" lines. This reads the history of either
    provider for plan_workflow call arguments and tool reply texts (the
    plan markdown with embedded JSON). Chromosomes and populations come
    from the parameters_used of the last plan reply that has it, and from
    the call arguments only when no plan reply has it. The parsed plan
    replies are returned under "plans".
    """
    result: dict[str, Any] = {}
    plans: list[dict[str, Any]] = []
    for event in _history_events(llm):
        if isinstance(event, tuple):
            # Extract plan_workflow args → chromosomes, populations, focus
            # (name may be server-prefixed by mcp-agent)
            fc_name, args = event
            if fc_name.endswith("plan_workflow"):
                if args.get("chromosomes"):
                    result["chromosomes"] = list(args["chromosomes"])
                if args.get("populations"):
                    result["populations"] = list(args["populations"])
                if args.get("focus"):
                    result["focus"] = args["focus"]
            continue

        text = event
        # plan_workflow returns markdown with embedded JSON
        if "## Workflow Plan" in text:
            result.setdefault("plan_text", text)
            json_match = re.search(r"```json\s*\n(.*?)\n```", text, re.DOTALL)
            if json_match:
                try:
                    plan_json = json.loads(json_match.group(1))
                    result["raw_plan"] = plan_json
                    plans.append(plan_json)
                    if "description" not in result:
                        result["description"] = plan_json.get("description", "")
                    dp = plan_json.get("data_preparation", {})
                    if dp.get("estimated_transfer_mb"):
                        result["estimated_data_size_gb"] = (
                            dp["estimated_transfer_mb"] / 1024.0
                        )
                    hints = plan_json.get("execution_hints", {})
                    if hints.get("recommended_parallelism"):
                        result["parallelism"] = hints["recommended_parallelism"]
                except (json.JSONDecodeError, TypeError):
                    pass
        # generate_workflow may also be called during planning
        # (Gemini sometimes does the full pipeline in one shot)
        if "## Generated Workflow" in text:
            from workflow_conductor.phases.generation import (
                _extract_workflow_json,
            )

            wf = _extract_workflow_json(text)
            if wf is not None:
                result["workflow_json"] = wf
                logger.info(
                    "Workflow JSON found in planning history (%d processes)",
                    len(wf.get("processes", [])),
                )

    # The composer echoes the request in each plan's parameters_used. Take
    # chromosomes and populations from there rather than from the calls,
    # which may have failed; null chromosomes leave them to the inference.
    used = [
        p["parameters_used"]
        for p in plans
        if isinstance(p.get("parameters_used"), dict)
    ]
    if used:
        result["chromosomes"] = list(used[-1].get("chromosomes") or [])
        result["populations"] = list(used[-1].get("populations") or [])
    result["plans"] = plans

    # Also extract download_commands directly from raw_plan so they're
    # available even when chromosomes are inferred from workflow_json only.
    if not result.get("download_commands"):
        raw = result.get("raw_plan", {})
        dp = raw.get("data_preparation", {})
        cmds: list[str] = []
        for step in dp.get("steps", []):
            cmds.extend(step.get("commands", []))
        if cmds:
            result["download_commands"] = cmds

    # Fallback: infer chromosomes from raw plan, workflow JSON, or download
    # commands when the LLM used gene regions (e.g. BRCA1) instead of
    # explicit chromosome numbers.
    if not result.get("chromosomes"):
        inferred: set[str] = set()
        # From download commands (e.g. "tabix ... chr17:...")
        for cmd in result.get("download_commands", []):
            for m in re.finditer(r"chr(\d+)", cmd):
                inferred.add(m.group(1))
        # From workflow JSON process names (e.g. "chr17-sifting-1")
        wf = result.get("workflow_json", {})
        for proc in wf.get("processes", []):
            name = proc.get("name", "")
            for m in re.finditer(r"chr(\d+)", name):
                inferred.add(m.group(1))
        if inferred:
            result["chromosomes"] = sorted(inferred, key=int)
            logger.info(
                "Inferred chromosomes from plan/workflow: %s",
                result["chromosomes"],
            )

    logger.info(
        "Extracted from history: chromosomes=%s populations=%s",
        result.get("chromosomes", []),
        result.get("populations", []),
    )
    return result


def _extract_planning_estimates(raw_plan: dict[str, Any]) -> dict[str, Any]:
    """Extract estimated metrics from raw plan for reporting."""
    estimates: dict[str, Any] = {}
    dp = raw_plan.get("data_preparation", {})
    if dp.get("estimated_transfer_mb"):
        estimates["estimated_transfer_mb"] = dp["estimated_transfer_mb"]
    hints = raw_plan.get("execution_hints", {})
    if hints.get("recommended_parallelism"):
        estimates["estimated_parallelism"] = hints["recommended_parallelism"]
    if raw_plan.get("estimated_task_count"):
        estimates["estimated_tasks"] = raw_plan["estimated_task_count"]
    # Extract per-chromosome variant estimates if available
    for step in dp.get("steps", []):
        if step.get("estimated_variants"):
            chrom = step.get("chromosome", "")
            if chrom:
                estimates.setdefault("estimated_variants", {})[chrom] = step[
                    "estimated_variants"
                ]
    return estimates


async def run_planning_phase(
    state: PipelineState,
    settings: ConductorSettings,
) -> PipelineState:
    """Run the planning phase using Composer MCP tools via mcp-agent.

    Creates an Agent connected to the workflow-composer MCP server,
    attaches an LLM (Anthropic or Google based on config), and
    generates a workflow plan. Raises ValueError when the LLM history
    holds two plan_workflow replies with different download commands or
    populations, or when two requested regions of the plan lie on one
    chromosome.
    """
    provider = settings.llm.default_provider
    llm_class = _get_llm_class(provider)

    logger.info("Planning with provider=%s", provider)

    composer_agent = Agent(
        name="composer",
        instruction=COMPOSER_INSTRUCTION,
        server_names=["workflow-composer"],
    )

    async with composer_agent:
        llm = await composer_agent.attach_llm(llm_class)

        prompt = state.synthesize_context_for_composer()
        start_ms = time.monotonic()
        response = await llm.generate_str(
            message=f"Plan a workflow for: {prompt}",
            request_params=RequestParams(max_iterations=5),
        )
        latency_ms = int((time.monotonic() - start_ms) * 1000)

    logger.debug("Planning response: %s", response)

    # Primary: try parsing the text response as JSON
    plan_data = _parse_plan_from_response(response)

    # Fallback: extract structured data from tool calls in LLM history
    # (generate_str returns no tool results with the Google provider or
    # the Anthropic provider)
    history_data = _extract_plan_data_from_history(llm)
    for key in ("chromosomes", "populations", "parallelism", "estimated_data_size_gb"):
        if not plan_data.get(key) and history_data.get(key):
            plan_data[key] = history_data[key]
    if history_data.get("description") and plan_data.get("description", "") == response:
        plan_data["description"] = history_data["description"]
    if history_data.get("raw_plan") and not plan_data.get("raw_plan"):
        plan_data["raw_plan"] = history_data["raw_plan"]
    if history_data.get("plan_text"):
        plan_data.setdefault("plan_text", history_data["plan_text"])

    # Note: Gemini sometimes calls generate_workflow during planning, but
    # we intentionally discard that workflow.  The generation phase will
    # call generate_workflow deterministically with actual row counts from
    # data_preparation (not the LLM's estimated counts).
    if history_data.get("workflow_json"):
        logger.info(
            "Discarding planning-phase workflow JSON (%d processes) — "
            "generation phase will regenerate with actual row counts",
            len(history_data["workflow_json"].get("processes", [])),
        )

    # Extract data preparation commands from Composer response
    raw_plan = plan_data.get("raw_plan", plan_data)
    dp = raw_plan.get("data_preparation", {})
    download_commands: list[str] = []
    for step in dp.get("steps", []):
        download_commands.extend(step.get("commands", []))
    # Fallback: use download_commands extracted from LLM history, with the
    # steps of the history plan they come from
    if not download_commands and history_data.get("download_commands"):
        download_commands = history_data["download_commands"]
        dp = history_data["raw_plan"]["data_preparation"]
        logger.info(
            "Using %d download commands from history fallback",
            len(download_commands),
        )
    if download_commands:
        logger.info("Extracted %d download commands from plan", len(download_commands))

    state.workflow_plan = WorkflowPlan(
        description=plan_data.get("description", response[:500]),
        chromosomes=plan_data.get("chromosomes", []),
        populations=plan_data.get("populations", []),
        parallelism=plan_data.get("parallelism"),
        estimated_data_size_gb=plan_data.get("estimated_data_size_gb", 0.0),
        download_commands=download_commands,
        data_preparation=dp,
        raw_plan=raw_plan,
    )
    # The planning LLM may name a chromosome twice; keep each once, in order.
    plan = state.workflow_plan
    plan.chromosomes = list(dict.fromkeys(plan.chromosomes))

    state.planning_estimates = _extract_planning_estimates(raw_plan)

    # Capture conversation history for context replay in later phases.
    # mcp-agent stores history in llm.history (SimpleMemory), not
    # conversation_history.
    if hasattr(llm, "history"):
        with contextlib.suppress(Exception):
            state.planner_history = [
                {"role": getattr(m, "role", "unknown"), "content": str(m)}
                for m in llm.history.get()
            ]

    # Count tool calls from history for experiment reporting
    tool_call_count = 0
    with contextlib.suppress(Exception):
        tool_call_count = sum(isinstance(e, tuple) for e in _history_events(llm))

    state.llm_usage["planning"] = {
        "model": settings.llm.google_model
        if provider == "google"
        else settings.llm.anthropic_model,
        "provider": provider,
        "latency_ms": latency_ms,
        "tool_calls": tool_call_count,
    }

    state.add_conversation("assistant", response)

    # The run takes one plan, so the plan_workflow replies must agree.
    _check_one_plan(history_data["plans"])
    # The workflow analyses one VCF file per chromosome, so each requested
    # region needs a chromosome of its own.
    _check_one_region_per_chromosome(_requested_regions(dp))

    return state
