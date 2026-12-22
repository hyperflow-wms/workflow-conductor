"""Unit tests for CLI argument parsing and commands."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from tests.unit.test_data_preparation import BRCA1, TP53, _region_step
from workflow_conductor.cli import main
from workflow_conductor.models import PipelineState, PipelineStatus


class TestMainGroup:
    def test_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["--help"])
        assert result.exit_code == 0
        assert "Workflow Conductor" in result.output

    def test_version(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["--version"])
        assert result.exit_code == 0
        assert "version" in result.output


class TestRunCommand:
    """Test CLI argument parsing — run_pipeline is mocked to avoid
    Docker/MCP/LLM calls that make tests take 25+ seconds."""

    def _invoke(self, args: list[str]) -> tuple:
        """Invoke CLI with run_pipeline mocked; return (result, mock)."""
        mock_pipeline = AsyncMock()
        with patch("workflow_conductor.cli.run_pipeline", mock_pipeline):
            runner = CliRunner()
            result = runner.invoke(main, args)
        return result, mock_pipeline

    def test_default_prompt(self) -> None:
        result, mock = self._invoke(["run"])
        assert result.exit_code == 0
        mock.assert_called_once()
        call_args = mock.call_args
        assert "chromosome 22" in call_args[0][0]  # default prompt

    def test_custom_prompt(self) -> None:
        result, mock = self._invoke(["run", "Analyze GBR, chr 1"])
        assert result.exit_code == 0
        assert mock.call_args[0][0] == "Analyze GBR, chr 1"

    def test_dry_run_flag(self) -> None:
        result, mock = self._invoke(["run", "--dry-run"])
        assert result.exit_code == 0
        assert mock.call_args[1]["dry_run"] is True

    def test_auto_approve_flag(self) -> None:
        result, mock = self._invoke(["run", "--auto-approve"])
        assert result.exit_code == 0
        assert mock.call_args[1]["auto_approve"] is True

    def test_demo_flag(self) -> None:
        result, mock = self._invoke(["run", "--demo"])
        assert result.exit_code == 0
        assert mock.call_args[1]["demo"] is True

    def test_no_pause_flag(self) -> None:
        result, mock = self._invoke(["run", "--demo", "--no-pause"])
        assert result.exit_code == 0
        assert mock.call_args[1]["demo"] is True
        assert mock.call_args[1]["no_pause"] is True

    def test_log_level_option(self) -> None:
        result, _ = self._invoke(["--log-level", "DEBUG", "run"])
        assert result.exit_code == 0


class TestRunExitStatus:
    """The run command exits with status 1 when the pipeline failed."""

    @pytest.mark.parametrize(
        ("status", "exit_code"),
        [
            (PipelineStatus.FAILED, 1),
            (PipelineStatus.COMPLETED, 0),
            (PipelineStatus.ABORTED, 0),
            (PipelineStatus.AWAITING_USER, 0),
        ],
    )
    def test_exit_status_follows_pipeline_status(
        self, status: PipelineStatus, exit_code: int
    ) -> None:
        mock_pipeline = AsyncMock(return_value=PipelineState(status=status))
        with patch("workflow_conductor.cli.run_pipeline", mock_pipeline):
            result = CliRunner().invoke(main, ["run"])

        assert result.exit_code == exit_code
        # Only exit statuses, no exception from the command itself.
        assert result.exception is None or isinstance(result.exception, SystemExit)
        # The pipeline has shown the error; the command prints nothing.
        assert result.output == ""

    def test_failed_phase_exits_1(self) -> None:
        """The real pipeline fails in planning: BRCA1 and TP53 share chr17."""
        mock_llm = AsyncMock()
        mock_llm.generate_str.return_value = json.dumps(
            {
                "description": "BRCA1 and TP53 analysis",
                "chromosomes": ["17"],
                "populations": ["EUR"],
                "data_preparation": {
                    "steps": [
                        _region_step(BRCA1, "brca1"),
                        _region_step(TP53, "tp53"),
                    ]
                },
            }
        )
        history_mock = MagicMock()
        history_mock.get.return_value = []
        mock_llm.history = history_mock

        mock_agent = MagicMock()
        mock_agent.__aenter__ = AsyncMock(return_value=mock_agent)
        mock_agent.__aexit__ = AsyncMock(return_value=False)
        mock_agent.attach_llm = AsyncMock(return_value=mock_llm)

        with patch(
            "workflow_conductor.phases.planning.Agent",
            return_value=mock_agent,
        ):
            result = CliRunner().invoke(
                main,
                ["run", "--dry-run", "--auto-approve", "Compare BRCA1 and TP53"],
            )

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
