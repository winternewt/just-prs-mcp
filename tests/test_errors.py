"""Error handling: bad inputs surface cleanly, never crash the server."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError


async def test_compute_prs_missing_vcf(essentials_client):
    with pytest.raises(ToolError):
        await essentials_client.call_tool(
            "compute_prs", {"vcf_path": "/no/such/file.vcf.gz", "pgs_id": "PGS000001"}
        )


async def test_compute_prs_missing_genotypes(essentials_client):
    with pytest.raises(ToolError):
        await essentials_client.call_tool(
            "compute_prs",
            {
                "vcf_path": "/no/such/file.vcf.gz",
                "pgs_id": "PGS000001",
                "genotypes_path": "/no/such/genotypes.parquet",
            },
        )


async def test_compute_prs_by_trait_missing_sample(essentials_client):
    with pytest.raises(Exception, match="Sample file not found"):
        await essentials_client.call_tool(
            "compute_prs_by_trait",
            {"trait_id": "EFO_0001645", "samples": ["/no/such/file.vcf"]},
        )


async def test_compute_prs_by_trait_rejects_bad_workload_parameters(essentials_client, tmp_path):
    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n")

    with pytest.raises(Exception, match="limit must be at least 1"):
        await essentials_client.call_tool(
            "compute_prs_by_trait",
            {"trait_id": "EFO_0001645", "samples": [str(vcf)], "limit": -1},
        )
    with pytest.raises(Exception, match="superpopulation must be"):
        await essentials_client.call_tool(
            "compute_prs_by_trait",
            {
                "trait_id": "EFO_0001645",
                "samples": [str(vcf)],
                "superpopulation": "nonsense",
            },
        )
    with pytest.raises(Exception, match="Duplicate sample path"):
        await essentials_client.call_tool(
            "compute_prs_by_trait",
            {
                "trait_id": "EFO_0001645",
                "samples": [f"one={vcf}", f"two={vcf}"],
            },
        )


async def test_normalize_vcf_missing_file(essentials_client):
    with pytest.raises(ToolError):
        await essentials_client.call_tool("normalize_vcf", {"vcf_path": "/no/such/file.vcf.gz"})


async def test_pgen_read_pvar_missing_file(extended_client):
    with pytest.raises(ToolError):
        await extended_client.call_tool("pgen_read_pvar", {"pvar_path": "/no/such/file.pvar.zst"})


async def test_push_to_hf_without_token(extended_client, monkeypatch):
    """No HF token configured -> friendly OpResult, not an exception (offline)."""
    monkeypatch.delenv("HF_TOKEN", raising=False)
    result = await extended_client.call_tool("push_catalog_to_hf", {})
    assert result.data.success is False
    assert "token" in result.data.message.lower()
