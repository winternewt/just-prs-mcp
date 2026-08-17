"""Tests for build_prs_prompt and multi-sample plot_trait_panel."""

from __future__ import annotations

from pathlib import Path

import pytest

from just_prs_mcp.models import TraitPRSReport, TraitScoreRow


def _make_report(
    genome_label: str,
    trait_id: str = "EFO_0004337",
    label: str = "intelligence",
    pgs_id: str = "PGS000777",
    percentile: float = 65.0,
    match_rate: float = 0.92,
) -> TraitPRSReport:
    return TraitPRSReport(
        trait_id=trait_id,
        label=label,
        genome_build="GRCh38",
        n_requested=1,
        n_scored=1,
        n_failed=0,
        n_skipped=0,
        n_reliable=1,
        mean_match_rate=match_rate,
        n_returned=1,
        rows=[
            TraitScoreRow(
                pgs_id=pgs_id,
                status="scored",
                score=0.4,
                variants_matched=92,
                variants_total=100,
                match_rate=match_rate,
                percentile=percentile,
                percentile_method="reference_panel",
                percentile_reliable=True,
                quality_label="High",
            )
        ],
        summary="test",
        genome_label=genome_label,
    )


async def test_build_prs_prompt_single_genome(essentials_client, tmp_path):
    report = _make_report("anton", percentile=65.0)
    path = tmp_path / "anton_iq.json"
    path.write_text(report.model_dump_json(indent=2))

    result = await essentials_client.call_tool(
        "build_prs_prompt",
        {"result_paths": [str(path)], "kind": "trait_results"},
    )
    prompt = result.data
    assert prompt.n_samples == 1
    assert prompt.sample_names == ["anton"]
    assert prompt.kind == "trait_results"
    assert "intelligence" in prompt.prompt.lower()
    assert "PGS000777" in prompt.prompt
    assert prompt.url is None


async def test_build_prs_prompt_multi_sample_comparison(essentials_client, tmp_path):
    p1 = tmp_path / "anton.json"
    p2 = tmp_path / "livia.json"
    p1.write_text(_make_report("anton", percentile=65.0).model_dump_json(indent=2))
    p2.write_text(_make_report("livia", percentile=80.0).model_dump_json(indent=2))

    result = await essentials_client.call_tool(
        "build_prs_prompt",
        {"result_paths": [str(p1), str(p2)], "kind": "trait_results"},
    )
    prompt = result.data
    assert prompt.n_samples == 2
    assert prompt.sample_names == ["anton", "livia"]
    assert "across 2 samples" in prompt.prompt
    assert "PER-SAMPLE SUMMARY" in prompt.prompt
    assert "PER-MODEL COMPARISON" in prompt.prompt


async def test_build_prs_prompt_score_kind(essentials_client, tmp_path):
    path = tmp_path / "one.json"
    path.write_text(_make_report("anton").model_dump_json(indent=2))

    result = await essentials_client.call_tool(
        "build_prs_prompt",
        {"result_paths": [str(path)], "kind": "score", "pgs_id": "PGS000777"},
    )
    prompt = result.data
    assert prompt.kind == "score"
    assert "PGS000777" in prompt.prompt
    assert "citizen scientist" in prompt.prompt.lower()


async def test_build_prs_prompt_rejects_unknown_assistant(essentials_client, tmp_path):
    path = tmp_path / "one.json"
    path.write_text(_make_report("anton").model_dump_json(indent=2))

    with pytest.raises(Exception, match="assistant must be one of"):
        await essentials_client.call_tool(
            "build_prs_prompt",
            {"result_paths": [str(path)], "assistant": "not-a-model"},
        )


async def test_plot_trait_panel_overlays_two_genomes(essentials_client, tmp_path):
    p1 = tmp_path / "anton.json"
    p2 = tmp_path / "livia.json"
    p1.write_text(_make_report("anton", percentile=65.0).model_dump_json(indent=2))
    p2.write_text(_make_report("livia", percentile=80.0).model_dump_json(indent=2))

    plot = (
        await essentials_client.call_tool(
            "plot_trait_panel",
            {"result_paths": [str(p1), str(p2)]},
        )
    ).data
    assert plot.n_samples == 2
    assert plot.sample_labels == ["anton", "livia"]
    assert plot.n_markers == 2
    html = Path(plot.html_path)
    assert html.is_file()
    text = html.read_text()
    assert "intelligence" in text.lower()
    assert "Ask" in text
    assert "vega" in text.lower() or "vega-lite" in text.lower() or "Vega" in text
    assert plot.html_url is None
    assert plot.html_link == html.resolve().as_uri()


def test_public_base_url_from_bind_rewrites_wildcard() -> None:
    from just_prs_mcp.tools.compute import public_base_url_from_bind

    assert public_base_url_from_bind("0.0.0.0", 3011) == "http://127.0.0.1:3011"
    assert public_base_url_from_bind("127.0.0.1", 3011) == "http://127.0.0.1:3011"


def test_report_html_url_only_for_results_dir(tmp_path) -> None:
    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools.compute import report_html_link, report_html_url, results_dir

    settings = Settings(cache_dir=str(tmp_path), public_base_url="http://127.0.0.1:3011")
    inside = results_dir(settings) / "family.html"
    inside.write_text("<html></html>")
    outside = tmp_path / "other.html"
    outside.write_text("<html></html>")
    assert report_html_url(settings, inside) == "http://127.0.0.1:3011/reports/family.html"
    assert report_html_url(settings, outside) is None
    assert report_html_url(Settings(cache_dir=str(tmp_path)), inside) is None
    assert report_html_link(settings, inside) == "http://127.0.0.1:3011/reports/family.html"
    assert report_html_link(Settings(cache_dir=str(tmp_path)), inside) == inside.resolve().as_uri()


def test_safe_results_html_rejects_traversal(tmp_path) -> None:
    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools.compute import results_dir, safe_results_html

    settings = Settings(cache_dir=str(tmp_path))
    (results_dir(settings) / "ok.html").write_text("<html></html>")
    assert safe_results_html(settings, "ok.html") is not None
    assert safe_results_html(settings, "../ok.html") is None
    assert safe_results_html(settings, "ok.txt") is None
    assert safe_results_html(settings, "missing.html") is None


async def test_plot_trait_panel_sets_html_url_on_http(make_client, tmp_path):
    from just_prs_mcp.settings import Settings

    settings = Settings(cache_dir=str(tmp_path), public_base_url="http://127.0.0.1:3011")
    p1 = tmp_path / "anton.json"
    p1.write_text(_make_report("anton", percentile=65.0).model_dump_json(indent=2))
    async with make_client(settings=settings) as client:
        plot = (await client.call_tool("plot_trait_panel", {"result_paths": [str(p1)]})).data
    assert plot.html_url == f"http://127.0.0.1:3011/reports/{Path(plot.html_path).name}"
    assert plot.html_link == plot.html_url
    assert Path(plot.html_path).is_file()


def test_http_serves_trait_report(tmp_path) -> None:
    from starlette.testclient import TestClient

    from just_prs_mcp.server import build_server
    from just_prs_mcp.settings import Settings
    from just_prs_mcp.tools.compute import results_dir

    settings = Settings(cache_dir=str(tmp_path), public_base_url="http://127.0.0.1:3011")
    (results_dir(settings) / "family.html").write_text("<html>family-report</html>")
    app = build_server(settings=settings).http_app()
    http = TestClient(app)
    ok = http.get("/reports/family.html")
    assert ok.status_code == 200
    assert "family-report" in ok.text
    assert http.get("/reports/../family.html").status_code == 404
    assert http.get("/reports/missing.html").status_code == 404
