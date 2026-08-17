"""Mode gating: which tools exist in essentials vs extended."""

from __future__ import annotations

ESSENTIALS = {
    "search_scores",
    "score_info",
    "best_performance",
    "search_traits",
    "trait_info",
    "normalize_vcf",
    "download_sample_genome",
    "list_genomes",
    "vcf_metainfo",
    "compute_prs",
    "compute_prs_batch",
    "compute_prs_by_trait",
    "percentile",
    "absolute_risk",
    "assess_quality",
    "compare_genomes",
    "build_prs_prompt",
    "plot_trait_panel",
    "prs_job_status",
    "list_prs_jobs",
}

EXTENDED_ONLY = {
    "normalize_array",
    "download_scoring_file",
    "list_pgs_ids",
    "download_all_metadata",
    "bulk_download_scores",
    "prevalence_info",
    "absolute_risk_bundle",
    "push_catalog_to_hf",
    "download_reference_panel",
    "reference_score",
    "reference_score_batch",
    "pgen_read_pvar",
    "pgen_read_psam",
    "pgen_score",
}


async def _tool_names(client) -> set[str]:
    return {t.name for t in await client.list_tools()}


async def test_essentials_surface(essentials_client):
    names = await _tool_names(essentials_client)
    assert names >= ESSENTIALS
    # Extended-only tools must NOT be present in essentials mode.
    assert not (EXTENDED_ONLY & names)


async def test_extended_is_superset(essentials_client, extended_client):
    essentials = await _tool_names(essentials_client)
    extended = await _tool_names(extended_client)
    assert essentials <= extended
    assert extended >= EXTENDED_ONLY


async def test_no_auth_tool(essentials_client, extended_client):
    """The cake auth tier was dropped — no authenticate/order tools anywhere."""
    for client in (essentials_client, extended_client):
        names = await _tool_names(client)
        assert "authenticate" not in names
        assert "order_custom_cake" not in names


async def test_tool_annotations_distinguish_analysis_from_writes(
    essentials_client, extended_client
):
    """Cache-only analyses are permissionless; user-visible writes are not."""
    essentials = {tool.name: tool for tool in await essentials_client.list_tools()}
    extended = {tool.name: tool for tool in await extended_client.list_tools()}

    for name in (
        "search_scores",
        "compute_prs",
        "compare_genomes",
        "build_prs_prompt",
    ):
        annotations = essentials[name].annotations
        assert annotations and annotations.readOnlyHint is True
        assert annotations.destructiveHint is False
        assert annotations.idempotentHint is True

    for name in (
        "normalize_vcf",
        "download_sample_genome",
        "compute_prs_by_trait",
        "plot_trait_panel",
    ):
        annotations = essentials[name].annotations
        assert annotations and annotations.readOnlyHint is False
        assert annotations.destructiveHint is False
        assert annotations.idempotentHint is True

    for name in ("download_scoring_file", "push_catalog_to_hf"):
        annotations = extended[name].annotations
        assert annotations and annotations.readOnlyHint is False
        assert annotations.destructiveHint is False


async def test_html_report_tools_require_url_in_description(essentials_client):
    """LLMs must see an explicit html_link delivery rule on the tools they list."""
    from just_prs_mcp.tools.compute import _HTML_REPORT_DELIVERY

    tools = {tool.name: tool for tool in await essentials_client.list_tools()}
    for name in ("compute_prs_by_trait", "plot_trait_panel"):
        tool = tools[name]
        assert tool.annotations and "html_link" in (tool.annotations.title or "")
        assert _HTML_REPORT_DELIVERY in (tool.description or "")
        schema = getattr(tool, "outputSchema", None) or getattr(tool, "output_schema", None) or {}
        html_link = (schema.get("properties") or {}).get("html_link") or {}
        description = html_link.get("description") or ""
        assert "PRIMARY REPORT DELIVERY TARGET" in description
        assert "markdown link" in description


async def test_compute_descriptions_make_normalization_optional(essentials_client):
    """Raw VCF input must be clear enough that agents do not add a redundant tool call."""
    tools = {tool.name: tool for tool in await essentials_client.list_tools()}
    normalize_description = tools["normalize_vcf"].description or ""
    assert "optional preprocessing" in normalize_description
    assert "not a prerequisite" in normalize_description

    for name in ("compute_prs", "compute_prs_batch", "compute_prs_by_trait"):
        description = tools[name].description or ""
        assert "raw" in description.lower() and "vcf" in description.lower()
        assert "not" in description.lower()
        assert "normaliz" in description.lower()


async def test_tools_do_not_advertise_mcp_tasks(essentials_client, extended_client):
    """Current clients treat tools as blocking tools/call; do not advertise Tasks."""
    for client in (essentials_client, extended_client):
        for tool in await client.list_tools():
            execution = getattr(tool, "execution", None)
            task_support = getattr(execution, "taskSupport", None) if execution else None
            assert task_support in (None, "forbidden")
