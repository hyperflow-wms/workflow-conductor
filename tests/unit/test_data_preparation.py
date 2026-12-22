"""Unit tests for the data preparation phase (all-tabix, no data container)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from workflow_conductor.config import ConductorSettings
from workflow_conductor.models import PipelineState, WorkflowPlan
from workflow_conductor.phases.data_preparation import (
    _build_tabix_job,
    _filter_commands_for_chromosomes,
    run_data_preparation_phase,
)

# Regions from the composer's table of well-known regions (GRCh37).
BRCA1 = "17:41196312-41277500"
TP53 = "17:7571720-7590868"
BRCA2 = "13:32889617-32973809"
HLA = "6:28477797-33448354"


def _make_state(**overrides: object) -> PipelineState:
    """Create a state as if provisioning has run."""
    defaults = dict(
        workflow_plan=WorkflowPlan(
            chromosomes=["1", "2"],
            populations=["EUR"],
            parallelism=10,
            description="test",
            download_commands=[
                (
                    "curl -sL https://ex.co/ALL.chr1.vcf.gz"
                    " | gunzip > /work_dir/ALL.chr1.250000.vcf"
                ),
                (
                    "curl -sL https://ex.co/ALL.chr2.vcf.gz"
                    " | gunzip > /work_dir/ALL.chr2.250000.vcf"
                ),
            ],
        ),
        namespace="wf-1000g-20260217-120000",
        cluster_ready=True,
        engine_pod_name="engine-pod-123",
    )
    defaults.update(overrides)
    return PipelineState(**defaults)  # type: ignore[arg-type]


def _region_step(region: str, tag: str) -> dict[str, Any]:
    """A region step as the composer's plan_workflow returns it."""
    chrom = region.split(":")[0]
    vcf = f"ALL.chr{chrom}.{tag}.vcf"
    ann = f"ALL.chr{chrom}.{tag}.annotation.vcf"
    return {
        "action": "extract_region",
        "source": f"https://ex.co/ALL.chr{chrom}.vcf.gz",
        "region": region,
        "output_file": vcf,
        "output_annotation": ann,
        "commands": [
            f"tabix -h https://ex.co/ALL.chr{chrom}.vcf.gz {region} > {vcf}",
            f"tabix -h https://ex.co/ann.chr{chrom}.vcf.gz {region} > {ann}",
        ],
    }


def _region_state(steps: list[dict[str, Any]], chromosomes: list[str]) -> PipelineState:
    """A state whose plan extracts the given region steps."""
    return _make_state(
        workflow_plan=WorkflowPlan(
            chromosomes=chromosomes,
            populations=["EUR"],
            download_commands=[cmd for step in steps for cmd in step["commands"]],
            data_preparation={"steps": steps},
        ),
    )


def _mock_kubectl(mock_class: MagicMock, scan_output: str) -> Any:
    """Mock the Job, the scan returning scan_output, and the header."""
    kubectl = mock_class.return_value
    kubectl.apply_json = AsyncMock(return_value="job created")
    kubectl.wait_for_job = AsyncMock(return_value="")
    kubectl.exec_in_pod = AsyncMock(
        side_effect=[
            scan_output,
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG00096",
        ]
    )
    return kubectl


class TestDataPreparationPhase:
    @pytest.mark.asyncio
    async def test_downloads_via_tabix_job(self) -> None:
        """All chromosomes download via K8s Job (no data container)."""
        from workflow_conductor.phases.data_preparation import (
            run_data_preparation_phase,
        )

        state = _make_state()
        settings = ConductorSettings()

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            kubectl = MockKubectl.return_value
            kubectl.apply_json = AsyncMock(return_value="job created")
            kubectl.wait_for_job = AsyncMock(return_value="")
            kubectl.exec_in_pod = AsyncMock(
                side_effect=[
                    # scan VCF files (format: chrom:count:vcf:ann:size)
                    "1:5000:ALL.chr1.250000.vcf:ALL.chr1.ann.vcf:1000000\n"
                    "2:6000:ALL.chr2.250000.vcf:ALL.chr2.ann.vcf:2000000",
                    # extract VCF header
                    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG00096",
                ]
            )

            result = await run_data_preparation_phase(state, settings)

        # Should create tabix job
        kubectl.apply_json.assert_called_once()
        job_manifest = kubectl.apply_json.call_args.args[0]
        assert job_manifest["kind"] == "Job"
        assert job_manifest["metadata"]["name"] == "tabix-extract"

        # Should wait for the job
        kubectl.wait_for_job.assert_called_once()

        # Should scan VCF row counts
        assert len(result.chromosome_data) == 2
        assert result.chromosome_data[0].row_count == 5000
        assert result.chromosome_data[1].row_count == 6000

    @pytest.mark.asyncio
    async def test_extracts_vcf_header(self) -> None:
        from workflow_conductor.phases.data_preparation import (
            run_data_preparation_phase,
        )

        state = _make_state()
        settings = ConductorSettings()

        vcf_header = (
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG00096\tHG00097"
        )

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            kubectl = MockKubectl.return_value
            kubectl.apply_json = AsyncMock(return_value="job created")
            kubectl.wait_for_job = AsyncMock(return_value="")
            kubectl.exec_in_pod = AsyncMock(
                side_effect=[
                    "1:5000:ALL.chr1.250000.vcf:ALL.chr1.ann.vcf\n"
                    "2:6000:ALL.chr2.250000.vcf:ALL.chr2.ann.vcf",
                    vcf_header,
                ]
            )

            result = await run_data_preparation_phase(state, settings)

        assert result.vcf_header == vcf_header
        # Header extraction is the second exec_in_pod call
        header_call = kubectl.exec_in_pod.call_args_list[1]
        assert "grep" in header_call.args[1][2]
        assert "#CHROM" in header_call.args[1][2]

    @pytest.mark.asyncio
    async def test_scans_row_counts(self) -> None:
        from workflow_conductor.phases.data_preparation import (
            run_data_preparation_phase,
        )

        state = _make_state()
        settings = ConductorSettings()

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            kubectl = MockKubectl.return_value
            kubectl.apply_json = AsyncMock(return_value="job created")
            kubectl.wait_for_job = AsyncMock(return_value="")
            kubectl.exec_in_pod = AsyncMock(
                side_effect=[
                    "1:12345:ALL.chr1.250000.vcf:ALL.chr1.ann.vcf:5000000\n"
                    "2:67890:ALL.chr2.250000.vcf:ALL.chr2.ann.vcf:8000000",
                    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1",
                ]
            )

            result = await run_data_preparation_phase(state, settings)

        assert len(result.chromosome_data) == 2
        assert result.chromosome_data[0].chromosome == "1"
        assert result.chromosome_data[0].row_count == 12345
        assert result.chromosome_data[0].vcf_file == "ALL.chr1.250000.vcf"
        assert result.chromosome_data[1].chromosome == "2"
        assert result.chromosome_data[1].row_count == 67890

    @pytest.mark.asyncio
    async def test_requires_engine_pod(self) -> None:
        from workflow_conductor.phases.data_preparation import (
            run_data_preparation_phase,
        )

        state = _make_state(engine_pod_name="")
        settings = ConductorSettings()

        with pytest.raises(ValueError, match="engine pod not set"):
            await run_data_preparation_phase(state, settings)

    @pytest.mark.asyncio
    async def test_requires_namespace(self) -> None:
        from workflow_conductor.phases.data_preparation import (
            run_data_preparation_phase,
        )

        state = _make_state(namespace="")
        settings = ConductorSettings()

        with pytest.raises(ValueError, match="namespace not set"):
            await run_data_preparation_phase(state, settings)

    @pytest.mark.asyncio
    async def test_requires_chromosomes_in_plan(self) -> None:
        from workflow_conductor.phases.data_preparation import (
            run_data_preparation_phase,
        )

        state = _make_state(
            workflow_plan=WorkflowPlan(chromosomes=[], populations=["EUR"]),
        )
        settings = ConductorSettings()

        with pytest.raises(ValueError, match="No chromosomes specified"):
            await run_data_preparation_phase(state, settings)

    @pytest.mark.asyncio
    async def test_requires_download_commands(self) -> None:
        from workflow_conductor.phases.data_preparation import (
            run_data_preparation_phase,
        )

        state = _make_state(
            workflow_plan=WorkflowPlan(
                chromosomes=["1"],
                populations=["EUR"],
                download_commands=[],
            ),
        )
        settings = ConductorSettings()

        with pytest.raises(ValueError, match="No download commands"):
            await run_data_preparation_phase(state, settings)

    @pytest.mark.asyncio
    async def test_no_matching_commands_raises(self) -> None:
        from workflow_conductor.phases.data_preparation import (
            run_data_preparation_phase,
        )

        state = _make_state(
            workflow_plan=WorkflowPlan(
                chromosomes=["22"],
                populations=["EUR"],
                download_commands=[
                    "curl -sL https://ex.co/ALL.chr11.vcf.gz | gunzip > ALL.chr11.vcf",
                ],
            ),
        )
        settings = ConductorSettings()

        with pytest.raises(ValueError, match="No download commands found"):
            await run_data_preparation_phase(state, settings)


class TestRequestedRegions:
    """The phase stops when a requested region would be left out."""

    @pytest.mark.asyncio
    async def test_regions_sharing_a_chromosome_raise(self) -> None:
        state = _region_state(
            [
                _region_step(BRCA1, "brca1"),
                _region_step(TP53, "tp53"),
                _region_step(HLA, "hla"),
            ],
            ["17", "6"],
        )

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            kubectl = _mock_kubectl(
                MockKubectl,
                "17:100:ALL.chr17.brca1.vcf:ALL.chr17.brca1.annotation.vcf:1000\n"
                "6:200:ALL.chr6.hla.vcf:ALL.chr6.hla.annotation.vcf:2000",
            )
            with pytest.raises(ValueError, match="one VCF file per chromosome") as exc:
                await run_data_preparation_phase(state, ConductorSettings())

        message = str(exc.value)
        assert "chromosome 17" in message
        assert "ALL.chr17.brca1.vcf" in message
        assert BRCA1 in message
        assert "ALL.chr17.tp53.vcf" in message
        assert TP53 in message
        assert "ALL.chr6.hla.vcf" not in message
        kubectl.apply_json.assert_not_called()

    @pytest.mark.asyncio
    async def test_regions_sharing_several_chromosomes_named_in_one_error(
        self,
    ) -> None:
        state = _region_state(
            [
                _region_step(BRCA1, "brca1"),
                _region_step(TP53, "tp53"),
                _region_step(BRCA2, "brca2"),
                _region_step("13:32000000-32100000", "custom"),
            ],
            ["17", "13"],
        )

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            kubectl = _mock_kubectl(
                MockKubectl,
                "17:100:ALL.chr17.brca1.vcf:none:1000\n"
                "13:200:ALL.chr13.brca2.vcf:none:2000",
            )
            with pytest.raises(ValueError, match="one VCF file per chromosome") as exc:
                await run_data_preparation_phase(state, ConductorSettings())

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
        kubectl.apply_json.assert_not_called()

    @pytest.mark.asyncio
    async def test_region_missing_from_scan_raises(self) -> None:
        state = _region_state(
            [_region_step(BRCA1, "brca1"), _region_step(HLA, "hla")],
            ["17", "6"],
        )

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            kubectl = _mock_kubectl(
                MockKubectl,
                "6:200:ALL.chr6.hla.vcf:ALL.chr6.hla.annotation.vcf:2000",
            )
            with pytest.raises(ValueError, match="not found after the download") as exc:
                await run_data_preparation_phase(state, ConductorSettings())

        message = str(exc.value)
        assert "ALL.chr17.brca1.vcf" in message
        assert BRCA1 in message
        assert "ALL.chr6.hla.vcf" not in message
        # The header is not extracted: the scan is the only command run.
        assert kubectl.exec_in_pod.call_count == 1

    @pytest.mark.asyncio
    async def test_missing_regions_named_in_one_error(self) -> None:
        state = _region_state(
            [
                _region_step(BRCA1, "brca1"),
                _region_step(BRCA2, "brca2"),
                _region_step(HLA, "hla"),
            ],
            ["17", "13", "6"],
        )

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            _mock_kubectl(
                MockKubectl,
                "6:200:ALL.chr6.hla.vcf:ALL.chr6.hla.annotation.vcf:2000",
            )
            with pytest.raises(ValueError, match="not found after the download") as exc:
                await run_data_preparation_phase(state, ConductorSettings())

        message = str(exc.value)
        assert "ALL.chr17.brca1.vcf" in message
        assert BRCA1 in message
        assert "ALL.chr13.brca2.vcf" in message
        assert BRCA2 in message

    @pytest.mark.asyncio
    async def test_region_chromosome_not_in_plan_raises(self) -> None:
        state = _region_state(
            [_region_step(BRCA1, "brca1"), _region_step(HLA, "hla")],
            ["6"],
        )

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            kubectl = _mock_kubectl(
                MockKubectl,
                "6:200:ALL.chr6.hla.vcf:ALL.chr6.hla.annotation.vcf:2000",
            )
            with pytest.raises(ValueError, match="not found after the download") as exc:
                await run_data_preparation_phase(state, ConductorSettings())

        assert "ALL.chr17.brca1.vcf" in str(exc.value)
        assert BRCA1 in str(exc.value)
        job = kubectl.apply_json.call_args.args[0]
        script = job["spec"]["template"]["spec"]["containers"][0]["command"][2]
        assert "ALL.chr17" not in script

    @pytest.mark.asyncio
    async def test_scan_of_another_file_raises(self) -> None:
        state = _region_state([_region_step(BRCA1, "brca1")], ["17"])

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            _mock_kubectl(
                MockKubectl,
                "17:5000:ALL.chr17.vcf:ALL.chr17.annotation.vcf:9000",
            )
            with pytest.raises(ValueError, match="not found after the download") as exc:
                await run_data_preparation_phase(state, ConductorSettings())

        assert "ALL.chr17.brca1.vcf" in str(exc.value)
        assert BRCA1 in str(exc.value)

    @pytest.mark.asyncio
    async def test_regions_on_different_chromosomes_complete(self) -> None:
        state = _region_state(
            [
                _region_step(BRCA1, "brca1"),
                _region_step(BRCA2, "brca2"),
                _region_step(HLA, "hla"),
            ],
            ["17", "13", "6"],
        )

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            kubectl = _mock_kubectl(
                MockKubectl,
                "17:100:ALL.chr17.brca1.vcf:ALL.chr17.brca1.annotation.vcf:1000\n"
                "13:150:ALL.chr13.brca2.vcf:ALL.chr13.brca2.annotation.vcf:1500\n"
                "6:200:ALL.chr6.hla.vcf:ALL.chr6.hla.annotation.vcf:2000",
            )
            result = await run_data_preparation_phase(state, ConductorSettings())

        kubectl.apply_json.assert_called_once()
        assert [d.vcf_file for d in result.chromosome_data] == [
            "ALL.chr17.brca1.vcf",
            "ALL.chr13.brca2.vcf",
            "ALL.chr6.hla.vcf",
        ]
        assert result.vcf_header.startswith("#CHROM")

    @pytest.mark.asyncio
    async def test_output_file_compared_by_basename(self) -> None:
        step = _region_step(BRCA1, "brca1")
        step["output_file"] = "/work_dir/ALL.chr17.brca1.vcf"
        state = _region_state([step], ["17"])

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            _mock_kubectl(MockKubectl, "17:100:ALL.chr17.brca1.vcf:none:1000")
            result = await run_data_preparation_phase(state, ConductorSettings())

        assert result.chromosome_data[0].vcf_file == "ALL.chr17.brca1.vcf"

    @pytest.mark.asyncio
    async def test_repeated_region_step_is_one_region(self) -> None:
        state = _region_state(
            [_region_step(BRCA1, "brca1"), _region_step(BRCA1, "brca1")],
            ["17"],
        )

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            _mock_kubectl(MockKubectl, "17:100:ALL.chr17.brca1.vcf:none:1000")
            result = await run_data_preparation_phase(state, ConductorSettings())

        assert len(result.chromosome_data) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "data_preparation",
        [
            {},
            {"steps": None},
            {
                "steps": [
                    {"action": "download", "output_file": "ALL.chr1.vcf"},
                    {"action": "subset_population", "output_file": "EUR.vcf"},
                    {"action": "extract_region", "output_file": "ALL.chr2.x.vcf"},
                    {"action": "extract_region", "region": "2:1-100"},
                    {"action": "extract_region", "region": "", "output_file": "a"},
                    "not a step",
                ]
            },
        ],
    )
    async def test_plan_without_usable_region_steps_completes(
        self, data_preparation: dict[str, Any]
    ) -> None:
        state = _make_state()
        assert state.workflow_plan is not None
        state.workflow_plan.data_preparation = data_preparation

        with patch("workflow_conductor.phases.data_preparation.Kubectl") as MockKubectl:
            _mock_kubectl(
                MockKubectl,
                "1:5000:ALL.chr1.250000.vcf:ALL.chr1.ann.vcf:1000000\n"
                "2:6000:ALL.chr2.250000.vcf:ALL.chr2.ann.vcf:2000000",
            )
            result = await run_data_preparation_phase(state, ConductorSettings())

        assert len(result.chromosome_data) == 2


class TestFilterCommands:
    """Tests for _filter_commands_for_chromosomes helper."""

    def test_filters_by_chromosome_dot(self) -> None:
        commands = [
            "curl -sL https://ex.co/ALL.chr1.vcf.gz | gunzip > ALL.chr1.250000.vcf",
            ("curl -sL https://ex.co/ALL.chr11.vcf.gz | gunzip > ALL.chr11.250000.vcf"),
            "curl -sL https://ex.co/ALL.chr2.vcf.gz | gunzip > ALL.chr2.250000.vcf",
        ]
        result = _filter_commands_for_chromosomes(commands, ["11"])
        assert len(result) == 1
        assert "chr11." in result[0]

    def test_filters_by_chromosome_space(self) -> None:
        """Tabix commands have 'chr11 ' (space before region spec)."""
        commands = [
            "tabix -h https://ex.co/ALL.chr11.vcf.gz 11:1000-2000 > output.vcf",
        ]
        result = _filter_commands_for_chromosomes(commands, ["11"])
        assert len(result) == 1

    def test_no_false_positives_chr1_vs_chr11(self) -> None:
        """chr1 filter should not match chr11."""
        commands = [
            ("curl -sL https://ex.co/ALL.chr11.vcf.gz | gunzip > ALL.chr11.250000.vcf"),
        ]
        result = _filter_commands_for_chromosomes(commands, ["1"])
        assert len(result) == 0

    def test_multiple_chromosomes(self) -> None:
        commands = [
            "curl -sL .../ALL.chr11.vcf.gz | gunzip > ALL.chr11.250000.vcf",
            "curl -sL .../ALL.chr12.vcf.gz | gunzip > ALL.chr12.250000.vcf",
            "curl -sL .../ALL.chr1.vcf.gz | gunzip > ALL.chr1.250000.vcf",
        ]
        result = _filter_commands_for_chromosomes(commands, ["11", "12"])
        assert len(result) == 2

    def test_empty_commands(self) -> None:
        assert _filter_commands_for_chromosomes([], ["11"]) == []

    def test_empty_chromosomes(self) -> None:
        commands = ["curl -sL .../ALL.chr11.vcf.gz | gunzip > out.vcf"]
        assert _filter_commands_for_chromosomes(commands, []) == []


class TestBuildTabixJob:
    """Tests for _build_tabix_job helper."""

    def test_job_structure(self) -> None:
        job = _build_tabix_job(
            commands=["echo hello", "echo world"],
            namespace="test-ns",
            image="broadinstitute/gatk:4.4.0.0",
        )
        assert job["apiVersion"] == "batch/v1"
        assert job["kind"] == "Job"
        assert job["metadata"]["name"] == "tabix-extract"
        assert job["metadata"]["namespace"] == "test-ns"

    def test_job_container_config(self) -> None:
        job = _build_tabix_job(
            commands=["echo hello"],
            namespace="test-ns",
            image="broadinstitute/gatk:4.4.0.0",
        )
        container = job["spec"]["template"]["spec"]["containers"][0]
        assert container["image"] == "broadinstitute/gatk:4.4.0.0"
        assert container["workingDir"] == "/work_dir"
        assert container["command"] == ["/bin/sh", "-c", "echo hello"]

    def test_job_nfs_pvc_mount(self) -> None:
        job = _build_tabix_job(
            commands=["echo hello"],
            namespace="test-ns",
            image="test:1.0",
        )
        volumes = job["spec"]["template"]["spec"]["volumes"]
        assert volumes[0]["persistentVolumeClaim"]["claimName"] == "nfs"
        mounts = job["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
        assert mounts[0]["mountPath"] == "/work_dir"

    def test_job_commands_joined(self) -> None:
        job = _build_tabix_job(
            commands=["cmd1", "cmd2", "cmd3"],
            namespace="test-ns",
            image="test:1.0",
        )
        script = job["spec"]["template"]["spec"]["containers"][0]["command"][2]
        assert script == "cmd1 && cmd2 && cmd3"

    def test_job_no_retry(self) -> None:
        job = _build_tabix_job(
            commands=["echo hello"],
            namespace="test-ns",
            image="test:1.0",
        )
        assert job["spec"]["backoffLimit"] == 0
        assert job["spec"]["template"]["spec"]["restartPolicy"] == "Never"
