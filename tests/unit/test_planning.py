"""Unit tests for the planning phase — download_commands extraction."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from tests.unit.test_data_preparation import (
    BRCA1,
    BRCA2,
    HLA,
    TP53,
    _mock_kubectl,
    _region_step,
)
from workflow_conductor.config import ConductorSettings
from workflow_conductor.models import PipelineState
from workflow_conductor.phases.data_preparation import run_data_preparation_phase
from workflow_conductor.phases.planning import run_planning_phase


def _make_mock_llm(response_json: str, history: list | None = None) -> AsyncMock:
    """Build a mock LLM returning *response_json* with optional history."""
    mock_llm = AsyncMock()
    mock_llm.generate_str.return_value = response_json
    history_mock = MagicMock()
    history_mock.get.return_value = history or []
    mock_llm.history = history_mock
    return mock_llm


def _make_mock_agent(mock_llm: AsyncMock) -> MagicMock:
    """Wrap *mock_llm* in an async-context-manager mock Agent."""
    mock_agent = MagicMock()
    mock_agent.__aenter__ = AsyncMock(return_value=mock_agent)
    mock_agent.__aexit__ = AsyncMock(return_value=False)
    mock_agent.attach_llm = AsyncMock(return_value=mock_llm)
    return mock_agent


def _plan_history(plan: dict[str, Any]) -> list[MagicMock]:
    """A history whose plan_workflow reply embeds *plan* as JSON."""
    fr_part = MagicMock()
    fr_part.function_call = None
    plan_text = f"## Workflow Plan\n\n```json\n{json.dumps(plan)}\n```"
    fr_part.function_response.response = {"result": [MagicMock(text=plan_text)]}
    msg = MagicMock()
    msg.parts = [fr_part]
    return [msg]


def _region_plan(populations: list[str], *regions: str) -> dict[str, Any]:
    """A plan_workflow plan extracting the named regions for *populations*."""
    coordinates = {"BRCA1": BRCA1, "BRCA2": BRCA2}
    steps = [_region_step(coordinates[r], r.lower()) for r in regions]
    return {
        "description": " and ".join(regions) + " analysis",
        "data_preparation": {"steps": steps},
        "parameters_used": {"regions": list(regions), "populations": populations},
    }


def _google_plan_history(*plans: dict[str, Any]) -> list[MagicMock]:
    """A Google history with a plan_workflow reply for each plan."""
    return [msg for plan in plans for msg in _plan_history(plan)]


def _anthropic_plan_history(*plans: dict[str, Any]) -> list[dict[str, Any]]:
    """An Anthropic history with a plan_workflow call and reply for each plan.

    Each call's arguments are the plan's parameters_used.
    """
    history: list[dict[str, Any]] = [{"role": "user", "content": "Plan a workflow"}]
    for i, plan in enumerate(plans):
        plan_text = f"## Workflow Plan\n\n```json\n{json.dumps(plan)}\n```"
        call = {
            "type": "tool_use",
            "id": f"toolu_{i}",
            "name": "workflow-composer_plan_workflow",
            "input": plan["parameters_used"],
        }
        reply = {
            "type": "tool_result",
            "tool_use_id": f"toolu_{i}",
            "is_error": False,
            "content": [{"type": "text", "text": plan_text}],
        }
        text = {"type": "text", "text": "I'll plan the workflow."}
        history.append({"role": "assistant", "content": [text, call]})
        history.append({"role": "user", "content": [reply]})
    return history


def _google_call(arguments: dict[str, Any], reply_text: str) -> list[MagicMock]:
    """A Google history with a plan_workflow call and its reply text."""
    call_part = MagicMock()
    call_part.function_call.name = "workflow-composer_plan_workflow"
    call_part.function_call.args = arguments
    call_part.function_response = None
    reply_part = MagicMock()
    reply_part.function_call = None
    reply_part.function_response.response = {"result": [MagicMock(text=reply_text)]}
    call_msg, reply_msg = MagicMock(), MagicMock()
    call_msg.parts = [call_part]
    reply_msg.parts = [reply_part]
    return [call_msg, reply_msg]


def _anthropic_failed_call(arguments: dict[str, Any]) -> list[dict[str, Any]]:
    """An Anthropic history with a plan_workflow call and its error reply."""
    call = {
        "type": "tool_use",
        "id": "toolu_failed",
        "name": "workflow-composer_plan_workflow",
        "input": arguments,
    }
    reply = {
        "type": "tool_result",
        "tool_use_id": "toolu_failed",
        "is_error": True,
        "content": [{"type": "text", "text": "Error: individuals must be positive"}],
    }
    return [
        {"role": "assistant", "content": [call]},
        {"role": "user", "content": [reply]},
    ]


async def _run_planning(
    response: str, history: list[MagicMock] | None = None
) -> PipelineState:
    """Run the planning phase with the LLM replying *response*."""
    state = PipelineState()
    state.intent_classification = "1000genome"
    state.add_conversation("user", "Compare BRCA1 and TP53 in EUR")
    mock_agent = _make_mock_agent(_make_mock_llm(response, history))
    with patch("workflow_conductor.phases.planning.Agent", return_value=mock_agent):
        return await run_planning_phase(state, ConductorSettings())


class TestDownloadCommandsExtraction:
    """Verify planning phase extracts download_commands from raw_plan."""

    @pytest.mark.asyncio
    async def test_extracts_download_commands_from_raw_plan(self) -> None:
        from workflow_conductor.models import PipelineState
        from workflow_conductor.phases.planning import run_planning_phase

        state = PipelineState()
        state.intent_classification = "1000genome"
        state.add_conversation("user", "Analyze chr11 EUR")
        settings = ConductorSettings()

        # Simulate Composer returning a plan with data_preparation commands
        plan_json = {
            "description": "1000 Genomes analysis",
            "chromosomes": ["11"],
            "populations": ["EUR"],
            "data_preparation": {
                "source_type": "ftp",
                "base_url": "https://ftp.1000genomes.ebi.ac.uk/...",
                "steps": [
                    {
                        "action": "download",
                        "commands": [
                            (
                                "curl -sL https://ftp.example.com"
                                "/ALL.chr11.vcf.gz"
                                " | gunzip > ALL.chr11.250000.vcf"
                            ),
                            (
                                "curl -sL https://ftp.example.com"
                                "/ALL.chr11.ann.vcf.gz"
                                " | gunzip > ALL.chr11.ann.vcf"
                            ),
                        ],
                        "output_file": "ALL.chr11.250000.vcf",
                    },
                ],
                "estimated_transfer_mb": 500.0,
                "use_remote_extraction": False,
            },
        }

        import json

        mock_llm = _make_mock_llm(json.dumps(plan_json))
        mock_agent = _make_mock_agent(mock_llm)

        with patch(
            "workflow_conductor.phases.planning.Agent",
            return_value=mock_agent,
        ):
            result = await run_planning_phase(state, settings)

        assert result.workflow_plan is not None
        assert len(result.workflow_plan.download_commands) == 2
        assert "chr11" in result.workflow_plan.download_commands[0]
        assert result.workflow_plan.data_preparation["source_type"] == "ftp"
        assert len(result.workflow_plan.data_preparation["steps"]) == 1

    @pytest.mark.asyncio
    async def test_no_data_preparation_yields_empty_commands(self) -> None:
        from workflow_conductor.models import PipelineState
        from workflow_conductor.phases.planning import run_planning_phase

        state = PipelineState()
        state.intent_classification = "1000genome"
        state.add_conversation("user", "Analyze chr1 EUR")
        settings = ConductorSettings()

        import json

        plan_json = {
            "description": "1000 Genomes analysis",
            "chromosomes": ["1"],
            "populations": ["EUR"],
        }

        mock_llm = _make_mock_llm(json.dumps(plan_json))
        mock_agent = _make_mock_agent(mock_llm)

        with patch(
            "workflow_conductor.phases.planning.Agent",
            return_value=mock_agent,
        ):
            result = await run_planning_phase(state, settings)

        assert result.workflow_plan is not None
        assert result.workflow_plan.download_commands == []
        assert result.workflow_plan.data_preparation == {}


class TestLLMUsageCapture:
    """Verify planning phase captures LLM usage metrics."""

    @pytest.mark.asyncio
    async def test_llm_usage_populated_after_planning(self) -> None:
        """state.llm_usage['planning'] should contain model, provider,
        latency_ms, and tool_calls after run_planning_phase."""
        import json

        from workflow_conductor.models import PipelineState
        from workflow_conductor.phases.planning import run_planning_phase

        state = PipelineState()
        state.intent_classification = "1000genome"
        state.add_conversation("user", "Analyze chr1 EUR")
        settings = ConductorSettings()

        plan_json = {
            "description": "1000 Genomes analysis",
            "chromosomes": ["1"],
            "populations": ["EUR"],
        }

        mock_llm = _make_mock_llm(json.dumps(plan_json))
        mock_agent = _make_mock_agent(mock_llm)

        with patch(
            "workflow_conductor.phases.planning.Agent",
            return_value=mock_agent,
        ):
            result = await run_planning_phase(state, settings)

        assert "planning" in result.llm_usage
        usage = result.llm_usage["planning"]
        assert usage["provider"] == settings.llm.default_provider
        assert usage["model"] is not None
        assert usage["latency_ms"] >= 0
        assert usage["tool_calls"] == 0  # mock history is empty

    @pytest.mark.asyncio
    async def test_llm_usage_counts_tool_calls(self) -> None:
        """tool_calls should reflect function_call parts in history."""
        import json

        from workflow_conductor.models import PipelineState
        from workflow_conductor.phases.planning import run_planning_phase

        state = PipelineState()
        state.intent_classification = "1000genome"
        state.add_conversation("user", "Analyze chr1 EUR")
        settings = ConductorSettings()

        plan_json = {
            "description": "1000 Genomes analysis",
            "chromosomes": ["1"],
            "populations": ["EUR"],
        }

        # Create history with 2 function calls
        fc_part1 = MagicMock()
        fc_part1.function_call = MagicMock(name="plan_workflow")
        fc_part1.function_response = None

        fc_part2 = MagicMock()
        fc_part2.function_call = MagicMock(name="list_populations")
        fc_part2.function_response = None

        msg = MagicMock()
        msg.parts = [fc_part1, fc_part2]

        mock_llm = _make_mock_llm(json.dumps(plan_json), history=[msg])
        mock_agent = _make_mock_agent(mock_llm)

        with patch(
            "workflow_conductor.phases.planning.Agent",
            return_value=mock_agent,
        ):
            result = await run_planning_phase(state, settings)

        assert result.llm_usage["planning"]["tool_calls"] == 2


class TestChromosomeInference:
    """Verify chromosome inference from download commands and workflow JSON."""

    def test_empty_history_yields_no_chromosomes(self) -> None:
        """Empty LLM history produces no inferred chromosomes."""
        from workflow_conductor.phases.planning import (
            _extract_plan_data_from_history,
        )

        mock_llm = MagicMock()
        history_mock = MagicMock()
        history_mock.get.return_value = []
        mock_llm.history = history_mock

        result = _extract_plan_data_from_history(mock_llm)
        assert result.get("chromosomes") is None
        assert result.get("download_commands") is None

    def test_infers_from_raw_plan_commands(self) -> None:
        """Chromosomes inferred from raw_plan data_preparation commands."""
        from workflow_conductor.phases.planning import (
            _extract_plan_data_from_history,
        )

        # Build a mock LLM whose history contains a plan_workflow response
        # with data_preparation commands referencing chr17
        plan_text = (
            "## Workflow Plan\n\n```json\n"
            '{"description": "BRCA1 analysis", '
            '"data_preparation": {"steps": [{"commands": ['
            '"tabix -h s3://bucket/ALL.chr17.vcf.gz chr17:41196312-41277500"'
            "]}]}}\n```"
        )

        # Simulate Google Gemini history structure
        fr_part = MagicMock()
        fr_part.function_call = None
        fr_response = MagicMock()
        fr_response.response = {"result": [MagicMock(text=plan_text)]}
        fr_part.function_response = fr_response

        msg = MagicMock()
        msg.parts = [fr_part]

        mock_llm = MagicMock()
        history_mock = MagicMock()
        history_mock.get.return_value = [msg]
        mock_llm.history = history_mock

        result = _extract_plan_data_from_history(mock_llm)

        assert result.get("chromosomes") == ["17"]
        assert len(result.get("download_commands", [])) == 1
        assert "chr17" in result["download_commands"][0]

    def test_infers_from_workflow_json_process_names(self) -> None:
        """Chromosomes inferred from workflow JSON process names."""
        from workflow_conductor.phases.planning import (
            _extract_plan_data_from_history,
        )

        # Simulate a generate_workflow response with chr17 process names
        wf_text = (
            "## Generated Workflow\n\n```json\n"
            '{"name": "1000genome", "processes": ['
            '{"name": "chr17-individuals-1", "type": "dataflow"},'
            '{"name": "chr17-sifting-1", "type": "dataflow"}'
            "]}\n```"
        )

        fr_part = MagicMock()
        fr_part.function_call = None
        fr_response = MagicMock()
        fr_response.response = {"result": [MagicMock(text=wf_text)]}
        fr_part.function_response = fr_response

        msg = MagicMock()
        msg.parts = [fr_part]

        mock_llm = MagicMock()
        history_mock = MagicMock()
        history_mock.get.return_value = [msg]
        mock_llm.history = history_mock

        result = _extract_plan_data_from_history(mock_llm)

        assert result.get("chromosomes") == ["17"]
        assert "workflow_json" in result

    @pytest.mark.asyncio
    async def test_inferred_chromosomes_carry_download_commands(self) -> None:
        """When chromosomes are inferred from history, download_commands
        from the same history should also be available in the plan."""
        from workflow_conductor.models import PipelineState
        from workflow_conductor.phases.planning import run_planning_phase

        state = PipelineState()
        state.intent_classification = "1000genome"
        state.add_conversation("user", "Analyze BRCA1 in British population")
        settings = ConductorSettings()

        # LLM text response is not valid JSON (Gemini often returns prose)
        mock_llm = _make_mock_llm("I've created a workflow for BRCA1...")

        # Simulate history with plan_workflow response containing
        # data_preparation commands for chr17
        plan_text = (
            "## Workflow Plan\n\n```json\n"
            '{"description": "BRCA1 GBR analysis", '
            '"data_preparation": {"steps": [{"commands": ['
            '"tabix -h https://ftp.example.com/ALL.chr17.vcf.gz '
            'chr17:41196312-41277500 > ALL.chr17.250000.vcf"'
            "]}]}}\n```"
        )

        fr_part = MagicMock()
        fr_part.function_call = None
        fr_response = MagicMock()
        fr_response.response = {"result": [MagicMock(text=plan_text)]}
        fr_part.function_response = fr_response

        msg = MagicMock()
        msg.parts = [fr_part]

        history_mock = MagicMock()
        history_mock.get.return_value = [msg]
        mock_llm.history = history_mock

        mock_agent = _make_mock_agent(mock_llm)

        with patch(
            "workflow_conductor.phases.planning.Agent",
            return_value=mock_agent,
        ):
            result = await run_planning_phase(state, settings)

        assert result.workflow_plan is not None
        assert result.workflow_plan.chromosomes == ["17"]
        assert len(result.workflow_plan.download_commands) == 1
        assert "chr17" in result.workflow_plan.download_commands[0]

    @pytest.mark.asyncio
    async def test_workflow_json_only_infers_chromosomes(self) -> None:
        """When only workflow_json has chromosome info (no raw_plan
        commands), chromosomes are inferred but download_commands
        remain empty — this is the edge case the fallback handles."""
        from workflow_conductor.models import PipelineState
        from workflow_conductor.phases.planning import run_planning_phase

        state = PipelineState()
        state.intent_classification = "1000genome"
        state.add_conversation("user", "Analyze BRCA1 in British population")
        settings = ConductorSettings()

        mock_llm = _make_mock_llm("Created BRCA1 workflow.")

        # Only generate_workflow in history (no plan_workflow)
        wf_text = (
            "## Generated Workflow\n\n```json\n"
            '{"name": "1000genome", "processes": ['
            '{"name": "chr17-individuals-1", "type": "dataflow"},'
            '{"name": "chr17-sifting-1", "type": "dataflow"}'
            "]}\n```"
        )

        fr_part = MagicMock()
        fr_part.function_call = None
        fr_response = MagicMock()
        fr_response.response = {"result": [MagicMock(text=wf_text)]}
        fr_part.function_response = fr_response

        msg = MagicMock()
        msg.parts = [fr_part]

        history_mock = MagicMock()
        history_mock.get.return_value = [msg]
        mock_llm.history = history_mock

        mock_agent = _make_mock_agent(mock_llm)

        with patch(
            "workflow_conductor.phases.planning.Agent",
            return_value=mock_agent,
        ):
            result = await run_planning_phase(state, settings)

        assert result.workflow_plan is not None
        # Chromosomes inferred from process names
        assert result.workflow_plan.chromosomes == ["17"]
        # No download commands available (no raw_plan data_preparation)
        assert result.workflow_plan.download_commands == []
        # Workflow JSON is intentionally discarded during planning —
        # generation phase will regenerate with actual row counts
        assert result.workflow_json is None

    @pytest.mark.asyncio
    async def test_history_fallback_when_text_raw_plan_lacks_commands(
        self,
    ) -> None:
        """When the text response has a raw_plan without data_preparation
        but the history has download_commands, the fallback populates them."""
        import json

        from workflow_conductor.models import PipelineState
        from workflow_conductor.phases.planning import run_planning_phase

        state = PipelineState()
        state.intent_classification = "1000genome"
        state.add_conversation("user", "Analyze BRCA1 in British population")
        settings = ConductorSettings()

        # Text response parses as JSON with raw_plan but NO data_preparation
        text_plan = {
            "description": "BRCA1 analysis",
            "raw_plan": {"description": "BRCA1 workflow", "analysis_steps": []},
        }
        mock_llm = _make_mock_llm(json.dumps(text_plan))

        # History has plan_workflow response with data_preparation commands
        plan_text = (
            "## Workflow Plan\n\n```json\n"
            '{"description": "BRCA1 analysis", '
            '"data_preparation": {"steps": [{"commands": ['
            '"tabix -h https://ftp.example.com/ALL.chr17.vcf.gz '
            'chr17:41196312-41277500 > ALL.chr17.250000.vcf"'
            "]}]}}\n```"
        )

        fr_part = MagicMock()
        fr_part.function_call = None
        fr_response = MagicMock()
        fr_response.response = {"result": [MagicMock(text=plan_text)]}
        fr_part.function_response = fr_response

        msg = MagicMock()
        msg.parts = [fr_part]

        history_mock = MagicMock()
        history_mock.get.return_value = [msg]
        mock_llm.history = history_mock

        mock_agent = _make_mock_agent(mock_llm)

        with patch(
            "workflow_conductor.phases.planning.Agent",
            return_value=mock_agent,
        ):
            result = await run_planning_phase(state, settings)

        assert result.workflow_plan is not None
        # Chromosomes inferred from history download commands
        assert result.workflow_plan.chromosomes == ["17"]
        # Download commands populated via history fallback
        assert len(result.workflow_plan.download_commands) == 1
        assert "chr17" in result.workflow_plan.download_commands[0]

    @pytest.mark.asyncio
    async def test_history_fallback_keeps_regions_sharing_a_chromosome(
        self,
    ) -> None:
        """The history fallback takes the region steps along with their
        commands, so BRCA1 and TP53 on chromosome 17 stop the run."""
        text_plan = {
            "description": "BRCA1 and TP53 analysis",
            "raw_plan": {"description": "BRCA1 and TP53", "analysis_steps": []},
        }
        steps = [_region_step(BRCA1, "brca1"), _region_step(TP53, "tp53")]
        history = _plan_history({"data_preparation": {"steps": steps}})

        with pytest.raises(ValueError, match="one VCF file per chromosome") as exc:
            await _run_planning(json.dumps(text_plan), history)

        message = str(exc.value)
        assert "chromosome 17" in message
        assert "ALL.chr17.brca1.vcf" in message
        assert "ALL.chr17.tp53.vcf" in message

    @pytest.mark.asyncio
    async def test_history_fallback_region_steps_reach_data_preparation(
        self,
    ) -> None:
        """Region steps taken from the history plan are checked against
        the scan in data preparation."""
        text_plan = {
            "description": "BRCA1 and HLA analysis",
            "raw_plan": {"description": "BRCA1 and HLA", "analysis_steps": []},
        }
        steps = [_region_step(BRCA1, "brca1"), _region_step(HLA, "hla")]
        history = _plan_history({"data_preparation": {"steps": steps}})

        state = await _run_planning(json.dumps(text_plan), history)

        assert state.workflow_plan is not None
        assert state.workflow_plan.data_preparation["steps"] == steps
        assert state.workflow_plan.chromosomes == ["6", "17"]

        # Data preparation as after provisioning; the scan lacks the HLA file.
        state.namespace = "wf-1000g-20261222-120000"
        state.engine_pod_name = "engine-pod-123"
        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            _mock_kubectl(
                MockKubectl,
                "17:100:ALL.chr17.brca1.vcf:ALL.chr17.brca1.annotation.vcf:1000",
            )
            with pytest.raises(ValueError, match="not found after the download") as exc:
                await run_data_preparation_phase(state, ConductorSettings())

        message = str(exc.value)
        assert "ALL.chr6.hla.vcf" in message
        assert HLA in message
        assert BRCA1 not in message


class TestRegionsSharingAChromosome:
    """Planning stops when two requested regions lie on one chromosome."""

    @pytest.mark.asyncio
    async def test_regions_sharing_a_chromosome_raise(self) -> None:
        plan = {
            "description": "BRCA1, TP53 and HLA analysis",
            "chromosomes": ["17", "6"],
            "populations": ["EUR"],
            "data_preparation": {
                "steps": [
                    _region_step(BRCA1, "brca1"),
                    _region_step(TP53, "tp53"),
                    _region_step(HLA, "hla"),
                ]
            },
        }

        with (
            patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl,
            pytest.raises(ValueError, match="one VCF file per chromosome") as exc,
        ):
            await _run_planning(json.dumps(plan))

        message = str(exc.value)
        assert "chromosome 17" in message
        assert "ALL.chr17.brca1.vcf" in message
        assert BRCA1 in message
        assert "ALL.chr17.tp53.vcf" in message
        assert TP53 in message
        assert "ALL.chr6.hla.vcf" not in message
        # Planning stops the run before data preparation creates the Job.
        MockKubectl.return_value.apply_json.assert_not_called()

    @pytest.mark.asyncio
    async def test_regions_sharing_several_chromosomes_named_in_one_error(
        self,
    ) -> None:
        plan = {
            "description": "BRCA1, TP53 and BRCA2 analysis",
            "chromosomes": ["17", "13"],
            "populations": ["EUR"],
            "data_preparation": {
                "steps": [
                    _region_step(BRCA1, "brca1"),
                    _region_step(TP53, "tp53"),
                    _region_step(BRCA2, "brca2"),
                    _region_step("13:32000000-32100000", "custom"),
                ]
            },
        }

        with (
            patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl,
            pytest.raises(ValueError, match="one VCF file per chromosome") as exc,
        ):
            await _run_planning(json.dumps(plan))

        message = str(exc.value)
        assert "chromosome 17" in message
        assert "chromosome 13" in message
        for name in (
            "ALL.chr17.brca1.vcf",
            "ALL.chr17.tp53.vcf",
            "ALL.chr13.brca2.vcf",
            "ALL.chr13.custom.vcf",
        ):
            assert name in message
        # Planning stops the run before data preparation creates the Job.
        MockKubectl.return_value.apply_json.assert_not_called()


history_formats = pytest.mark.parametrize(
    "history_of",
    [_google_plan_history, _anthropic_plan_history],
    ids=["google", "anthropic"],
)


class TestPlanFromHistory:
    """The plan comes from the history of either provider, and planning
    stops when two plan_workflow replies disagree."""

    @pytest.mark.asyncio
    async def test_anthropic_history_gives_the_plan(self) -> None:
        brca1 = _region_plan(["EUR"], "BRCA1")
        response = (
            "I'll plan the BRCA1 analysis.\n"
            "[Calling tool workflow-composer_plan_workflow with args "
            "{'regions': ['BRCA1'], 'populations': ['EUR']}]\n"
            "The plan extracts BRCA1 from chromosome 17."
        )

        state = await _run_planning(response, _anthropic_plan_history(brca1))

        plan = state.workflow_plan
        assert plan is not None
        assert plan.chromosomes == ["17"]
        assert plan.populations == ["EUR"]
        assert (
            plan.download_commands == brca1["data_preparation"]["steps"][0]["commands"]
        )
        assert plan.data_preparation == brca1["data_preparation"]
        assert state.llm_usage["planning"]["tool_calls"] == 1

    @history_formats
    @pytest.mark.asyncio
    async def test_plans_with_different_commands_raise(self, history_of: Any) -> None:
        brca1 = _region_plan(["EUR"], "BRCA1")
        brca2 = _region_plan(["EUR"], "BRCA2")

        with pytest.raises(ValueError, match="differ in download commands") as exc:
            await _run_planning("Planned BRCA1 and BRCA2.", history_of(brca1, brca2))

        message = str(exc.value)
        for plan in (brca1, brca2):
            for command in plan["data_preparation"]["steps"][0]["commands"]:
                assert command in message
        assert "in populations" not in message
        assert "separate runs" in message

    @history_formats
    @pytest.mark.asyncio
    async def test_same_reply_twice_gives_the_plan(self, history_of: Any) -> None:
        brca1 = _region_plan(["EUR"], "BRCA1")

        state = await _run_planning("Planned BRCA1.", history_of(brca1, brca1))

        plan = state.workflow_plan
        assert plan is not None
        assert plan.chromosomes == ["17"]
        assert (
            plan.download_commands == brca1["data_preparation"]["steps"][0]["commands"]
        )
        assert plan.data_preparation == brca1["data_preparation"]

    @pytest.mark.asyncio
    async def test_plans_with_different_populations_raise(self) -> None:
        gbr = _region_plan(["GBR"], "BRCA1")
        eur = _region_plan(["EUR"], "BRCA1")

        with pytest.raises(ValueError, match="differ in populations") as exc:
            await _run_planning("Planned BRCA1.", _google_plan_history(gbr, eur))

        message = str(exc.value)
        assert "GBR" in message
        assert "EUR" in message
        assert "download commands" not in message

    @pytest.mark.asyncio
    async def test_same_populations_in_another_order_pass(self) -> None:
        first = _region_plan(["EUR", "GBR"], "BRCA1")
        second = _region_plan(["GBR", "EUR"], "BRCA1")
        history = _anthropic_plan_history(first, second)

        state = await _run_planning("Planned BRCA1.", history)

        plan = state.workflow_plan
        assert plan is not None
        assert plan.chromosomes == ["17"]
        assert sorted(plan.populations) == ["EUR", "GBR"]

    @pytest.mark.asyncio
    async def test_reply_without_populations_matches_any(self) -> None:
        named = _region_plan(["GBR"], "BRCA1")
        unnamed = {k: v for k, v in named.items() if k != "parameters_used"}
        history = _google_plan_history(unnamed, named)

        state = await _run_planning("Planned BRCA1.", history)

        plan = state.workflow_plan
        assert plan is not None
        assert plan.chromosomes == ["17"]
        assert (
            plan.download_commands == named["data_preparation"]["steps"][0]["commands"]
        )

    @pytest.mark.asyncio
    async def test_same_plan_with_commands_in_another_order_passes(self) -> None:
        first = _region_plan(["EUR"], "BRCA2", "BRCA1")
        second = _region_plan(["EUR"], "BRCA1", "BRCA2")
        history = _anthropic_plan_history(first, second)

        state = await _run_planning("Planned BRCA1 and BRCA2.", history)

        plan = state.workflow_plan
        assert plan is not None
        assert plan.chromosomes == ["13", "17"]
        commands = [
            c for s in first["data_preparation"]["steps"] for c in s["commands"]
        ]
        assert sorted(plan.download_commands) == sorted(commands)

    @pytest.mark.asyncio
    async def test_failed_call_after_the_plan_keeps_its_populations(self) -> None:
        gbr = _region_plan(["GBR"], "BRCA1")
        failed = _anthropic_failed_call({"regions": ["BRCA1"], "populations": ["EUR"]})
        history = _anthropic_plan_history(gbr) + failed

        state = await _run_planning("Planned BRCA1 in GBR.", history)

        assert state.workflow_plan is not None
        assert state.workflow_plan.populations == ["GBR"]

    @pytest.mark.asyncio
    async def test_failed_call_before_the_plan_leaves_its_chromosomes(self) -> None:
        brca1 = _region_plan(["EUR"], "BRCA1")
        brca1["parameters_used"]["chromosomes"] = None
        plan_text = f"## Workflow Plan\n\n```json\n{json.dumps(brca1)}\n```"
        failed = _google_call(
            {"chromosomes": ["2"], "populations": ["EUR"]},
            "Error: plan_workflow failed",
        )
        good = _google_call({"regions": ["BRCA1"], "populations": ["EUR"]}, plan_text)

        state = await _run_planning("Planned BRCA1.", failed + good)

        assert state.workflow_plan is not None
        assert state.workflow_plan.chromosomes == ["17"]

    @pytest.mark.asyncio
    async def test_named_populations_and_empty_list_raise(self) -> None:
        gbr = _region_plan(["GBR"], "BRCA1")
        every = _region_plan([], "BRCA1")

        with pytest.raises(ValueError, match="differ in populations") as exc:
            await _run_planning("Planned BRCA1.", _google_plan_history(gbr, every))

        assert "GBR" in str(exc.value)

    @pytest.mark.asyncio
    async def test_repeated_region_passes(self) -> None:
        twice = _region_plan(["GBR"], "BRCA1", "BRCA1")
        once = _region_plan(["GBR"], "BRCA1")
        history = _google_plan_history(twice, once)

        state = await _run_planning("Planned BRCA1.", history)

        assert state.workflow_plan is not None
        assert state.workflow_plan.chromosomes == ["17"]

    @pytest.mark.asyncio
    async def test_repeated_population_passes(self) -> None:
        twice = _region_plan(["GBR", "GBR"], "BRCA1")
        once = _region_plan(["GBR"], "BRCA1")
        history = _anthropic_plan_history(twice, once)

        state = await _run_planning("Planned BRCA1.", history)

        assert state.workflow_plan is not None
        assert state.workflow_plan.populations == ["GBR"]

    @pytest.mark.asyncio
    async def test_stopped_run_keeps_history_and_usage(self) -> None:
        state = PipelineState()
        state.intent_classification = "1000genome"
        state.add_conversation("user", "Analyse BRCA1 and BRCA2 in EUR")
        history = _anthropic_plan_history(
            _region_plan(["EUR"], "BRCA1"), _region_plan(["EUR"], "BRCA2")
        )
        mock_agent = _make_mock_agent(_make_mock_llm("Planned.", history))

        with (
            patch("workflow_conductor.phases.planning.Agent", return_value=mock_agent),
            pytest.raises(ValueError, match="differ in download commands"),
        ):
            await run_planning_phase(state, ConductorSettings())

        assert state.llm_usage["planning"]["tool_calls"] == 2
        assert state.planner_history


class TestRepeatedChromosomes:
    @pytest.mark.asyncio
    async def test_repeated_chromosome_kept_once(self) -> None:
        plan = {
            "description": "BRCA1 analysis",
            "chromosomes": ["17", "17"],
            "populations": ["EUR"],
        }

        state = await _run_planning(json.dumps(plan))

        assert state.workflow_plan is not None
        assert state.workflow_plan.chromosomes == ["17"]

    @pytest.mark.asyncio
    async def test_chromosomes_as_string_rejected(self) -> None:
        plan = {
            "description": "BRCA1 analysis",
            "chromosomes": "17",
            "populations": ["EUR"],
        }

        with pytest.raises(ValidationError):
            await _run_planning(json.dumps(plan))


class TestPlanningEstimates:
    def test_extract_planning_estimates_full(self) -> None:
        from workflow_conductor.phases.planning import _extract_planning_estimates

        raw = {
            "data_preparation": {
                "estimated_transfer_mb": 512,
                "steps": [
                    {"chromosome": "6", "estimated_variants": 50000, "commands": []},
                    {"chromosome": "17", "estimated_variants": 3000, "commands": []},
                ],
            },
            "execution_hints": {"recommended_parallelism": 10},
            "estimated_task_count": 340,
        }
        result = _extract_planning_estimates(raw)
        assert result["estimated_transfer_mb"] == 512
        assert result["estimated_parallelism"] == 10
        assert result["estimated_tasks"] == 340
        assert result["estimated_variants"]["6"] == 50000
        assert result["estimated_variants"]["17"] == 3000

    def test_extract_planning_estimates_empty(self) -> None:
        from workflow_conductor.phases.planning import _extract_planning_estimates

        assert _extract_planning_estimates({}) == {}
