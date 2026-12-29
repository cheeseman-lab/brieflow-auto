"""Regression and unit tests for H1-H6 hardening (v0.5.47).

Covers:
  - H1: per-plate output verification blocks false PASS in phases, run, recover, runloop, runner;
        Slurm NODE_FAIL is classified as transient and retried.
  - H2: per-plate SBS QC fails when one plate is below min despite a passing pooled average;
        all plate eval files appear in provenance; cluster QC gates on the full-panel clustering.
  - H3: data-scaled memory formulas (channel count, parquet footers, library genes), partition
        node-size capping, 2x high-mem OOM bump without overshoot, per-rule OOM retry budget.
  - H4: phase notebooks run via srun on Slurm with scaling memory/timeout, explicit TimeoutExpired
        logging, and cluster resolution selection refuses truncated/failed passes.
  - H5: analysis/.env creation (mode 0600, git-ignored) + silent key check; channel description
        checks/writes in screen.yaml; analyze defaults + predefined selection + price gate +
        honest ending when annotation is skipped or unconfigured.
  - H6: launch review hash stays stable across None -> auto-probe/tuned-confirmed transitions
        and memory-only edits, persists launch_review.approved.json, and diffs changed keys.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import brieflow_classify as bc  # noqa: E402
import brieflow_compute as bcomp  # noqa: E402
import brieflow_env_file as bef  # noqa: E402
import brieflow_launch_review as blr  # noqa: E402
import brieflow_phases as bph  # noqa: E402
import brieflow_qc as bqc  # noqa: E402
import brieflow_recover as brec  # noqa: E402
import brieflow_resolve_resources as bres  # noqa: E402
import brieflow_runloop as brl  # noqa: E402
import brieflow_runner as brun  # noqa: E402
import brieflow_screen_geometry as bgeo  # noqa: E402
import brieflow_screen_yaml as bsy  # noqa: E402


# ---------------------------------------------------------------------------
# H1: per-plate output verification + NODE_FAIL transient classification
# ---------------------------------------------------------------------------


def _write_sbs_combo(ad: Path, plate_wells: dict[int, list[str]]) -> None:
    (ad / "config").mkdir(parents=True, exist_ok=True)
    lines = ["plate\tcycle\twell\tchannel\ttile"]
    for p, wells in plate_wells.items():
        for w in wells:
            lines.append(f"{p}\t1\t{w}\tDAPI\t1")
    (ad / "config" / "sbs_combo.tsv").write_text("\n".join(lines) + "\n")
    (ad / "config" / "config.yml").write_text(
        "all:\n  root_fp: brieflow_output\npreprocess:\n  sbs_combo_fp: config/sbs_combo.tsv\n"
    )


def _touch_sbs_plate_outputs(ad: Path, plate: int, wells: list[str]) -> None:
    sbs = ad / "brieflow_output" / "sbs"
    (sbs / "eval" / "mapping" / str(plate)).mkdir(parents=True, exist_ok=True)
    (sbs / "eval" / "mapping" / str(plate) / "mapping_overview.tsv").write_text("well\n")
    (sbs / "eval" / "segmentation" / str(plate)).mkdir(parents=True, exist_ok=True)
    (sbs / "eval" / "segmentation" / str(plate) / "segmentation_overview.tsv").write_text("well\n")
    for w in wells:
        row, col = w[0], w[1:]
        d = sbs / "parquets" / str(plate) / row / col
        d.mkdir(parents=True, exist_ok=True)
        (d / "cells.parquet").write_bytes(b"PAR1")


def test_h1_verify_phase_plates_catches_missing_plate_and_well(tmp_path):
    _write_sbs_combo(tmp_path, {1: ["A1", "A2"], 2: ["A1", "A2"], 3: ["A1", "A2"]})
    _touch_sbs_plate_outputs(tmp_path, 1, ["A1", "A2"])
    _touch_sbs_plate_outputs(tmp_path, 2, ["A1"])  # A2 missing

    rep = bph.verify_phase_plates(tmp_path, "sbs")
    assert rep["ok"] is False
    assert rep["complete_plates"] == ["1"]
    assert rep["missing_plates"] == ["2", "3"]
    assert any("A2" in msg for msg in rep["missing_details"]["2"])

    # Fill plate 2 A2 and all of plate 3 -> PASS
    _touch_sbs_plate_outputs(tmp_path, 2, ["A1", "A2"])
    _touch_sbs_plate_outputs(tmp_path, 3, ["A1", "A2"])
    rep2 = bph.verify_phase_plates(tmp_path, "sbs")
    assert rep2["ok"] is True
    assert rep2["missing_plates"] == []


def test_h1_verify_phase_plates_supports_phenix_zarr_wells(tmp_path):
    """Opera Phenix wells (r02c05, R03C11) nest as <plate>/r02/c05/ in zarr layout."""
    assert bph._split_well_row_col("A1") == ("A", "1")
    assert bph._split_well_row_col("B12") == ("B", "12")
    assert bph._split_well_row_col("r02c05") == ("r02", "c05")
    assert bph._split_well_row_col("R03C11") == ("R03", "C11")

    _write_sbs_combo(tmp_path, {1: ["r02c05", "R03C11"]})
    sbs = tmp_path / "brieflow_output" / "sbs"
    (sbs / "eval" / "mapping" / "1").mkdir(parents=True)
    (sbs / "eval" / "mapping" / "1" / "mapping_overview.tsv").write_text("well\n")
    (sbs / "eval" / "segmentation" / "1").mkdir(parents=True)
    (sbs / "eval" / "segmentation" / "1" / "segmentation_overview.tsv").write_text("well\n")
    (sbs / "parquets" / "1" / "r02" / "c05").mkdir(parents=True)
    (sbs / "parquets" / "1" / "r02" / "c05" / "cells.parquet").write_bytes(b"PAR1")

    rep_missing = bph.verify_phase_plates(tmp_path, "sbs")
    assert rep_missing["ok"] is False
    assert any("R03C11" in msg for msg in rep_missing["missing_details"]["1"])
    assert not any("r02c05" in msg for msg in rep_missing["missing_details"]["1"])

    (sbs / "parquets" / "1" / "R03" / "C11").mkdir(parents=True)
    (sbs / "parquets" / "1" / "R03" / "C11" / "cells.parquet").write_bytes(b"PAR1")
    rep_ok = bph.verify_phase_plates(tmp_path, "sbs")
    assert rep_ok["ok"] is True
    assert rep_ok["complete_plates"] == ["1"]


def test_h1_recover_ignores_partial_plate_terminal_marker(tmp_path, monkeypatch):
    """Plates 1-2 finished (leaving terminal markers in this attempt) while plate 3 OOM'd
    and plate 4 never started. recover.py must NOT return action=success."""
    _write_sbs_combo(tmp_path, {1: ["A1"], 2: ["A1"], 3: ["A1"], 4: ["A1"]})
    _touch_sbs_plate_outputs(tmp_path, 1, ["A1"])
    _touch_sbs_plate_outputs(tmp_path, 2, ["A1"])

    logs = tmp_path / ".snakemake" / "log"
    logs.mkdir(parents=True)
    p1_log = logs / "2026-12-02T010000.snakemake.log"
    p1_log.write_text("Finished jobid: 0 (Rule: all_sbs)\n")
    p3_log = logs / "2026-12-02T020000.snakemake.log"
    p3_log.write_text(
        "Error in rule combine_cells:\n"
        "    jobid: 77\n"
        "    output: brieflow_output/sbs/parquets/3/A/1/cells.parquet\n"
    )
    now = time.time()
    os.utime(p1_log, (now - 10, now - 10))
    os.utime(p3_log, (now, now))

    emitted = []
    monkeypatch.setattr(brec, "emit", lambda d: emitted.append(d))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "brieflow_recover.py",
            "--analysis-dir",
            str(tmp_path),
            "--modules",
            "sbs",
            "--backend",
            "local",
            "--since",
            str(now - 60),
        ],
    )
    rc = brec.main()
    assert rc == 0
    assert emitted and emitted[0]["action"] != "success"


def test_h1_node_fail_classified_as_transient_retry():
    cat, ev = bc.classify_failure("", {"state": "NODE_FAIL", "exit_code": "0:0"})
    assert cat == "recoverable_node_fail"
    assert "NODE_FAIL" in ev


# ---------------------------------------------------------------------------
# H2: per-plate SBS QC gate + full-panel cluster gate
# ---------------------------------------------------------------------------


_SBS_MAP_HDR = (
    "well\ttotal_cells__count\t1_barcode_cells__count\t1_barcode_cells__percent"
    "\t1_or_more_barcodes__count\t1_or_more_barcodes__percent"
    "\t1_gene_cells__count\t1_gene_cells__percent"
    "\t1_or_more_genes__count\t1_or_more_genes__percent"
)


def _write_plate_map(base: Path, plate: str, rows: list[tuple[str, int, int, int]]) -> Path:
    d = base / "sbs" / "eval" / "mapping" / plate
    d.mkdir(parents=True, exist_ok=True)
    lines = [_SBS_MAP_HDR]
    for well, tot, single, anyb in rows:
        lines.append(
            f"{well}\t{tot}\t{single}\t{single / tot * 100:.1f}"
            f"\t{anyb}\t{anyb / tot * 100:.1f}\t{single}\t{single / tot * 100:.1f}"
            f"\t{anyb}\t{anyb / tot * 100:.1f}"
        )
    p = d / "mapping_overview.tsv"
    p.write_text("\n".join(lines) + "\n")
    return p


def test_h2_per_plate_sbs_gate_catches_failing_plate_behind_passing_pool(tmp_path):
    """Pooled single_map_rate ~0.51 passes (min 0.25), but plate 4 is 0.19 -> FAIL."""
    out = tmp_path / "brieflow_output"
    p1 = _write_plate_map(out, "1", [("A1", 1000, 620, 800), ("A2", 1000, 620, 800)])
    p2 = _write_plate_map(out, "2", [("A1", 1000, 610, 800), ("A2", 1000, 610, 800)])
    p3 = _write_plate_map(out, "3", [("A1", 1000, 600, 800), ("A2", 1000, 600, 800)])
    p4 = _write_plate_map(out, "4", [("A1", 1000, 220, 400), ("A3", 1000, 160, 350)])

    summary = bqc.build_phase_qc(out, "sbs", generated_at="2026-12-29T00:00:00Z")
    by = {m.name: m for m in summary.metrics}
    assert by["single_map_rate"].status == "pass"
    assert by["plate_4__single_map_rate"].value == pytest.approx(0.19)
    assert by["plate_4__single_map_rate"].status == "fail"
    assert summary.overall_status == "fail"
    verdict = bqc.qc_gate_verdict(summary)
    assert verdict["pass"] is False
    assert "plate_4__single_map_rate" in verdict["failures"]
    # Well-level warnings name the failing wells explicitly
    assert "plate_4_well_A3__single_map_rate" in by
    assert by["plate_4_well_A3__single_map_rate"].status == "warn"
    # Every plate's mapping_overview.tsv appears in provenance
    for pf in (p1, p2, p3, p4):
        assert str(pf) in summary.provenance


def test_h2_cluster_gate_reads_full_panel_not_single_marker(tmp_path):
    """Single-marker KI67 sits closer to 20 genes/cluster with failing recall 0.073,
    while the full 4-channel panel has passing recall 0.097 -> must gate full panel."""
    out = tmp_path / "brieflow_output"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "config.yml").write_text(
        yaml.safe_dump({"phenotype": {"channel_names": ["DAPI", "GFP", "RFP", "KI67"]}})
    )

    def _add(combo: str, res: str, recall: float, gpk: int):
        d = out / "cluster" / combo / "all" / res
        d.mkdir(parents=True)
        (d / "CB-Real__global_metrics.json").write_text(json.dumps({"STRING": {"recall": recall}}))
        (d / "CB-Real__integrated_results.json").write_text(
            json.dumps({"total_clusters_analyzed": 10, "clusters": {str(i): {"size": gpk} for i in range(10)}})
        )

    _add("KI67", "16", recall=0.073, gpk=20)
    _add("DAPI_GFP_RFP_KI67", "18", recall=0.097, gpk=21)

    summary = bqc.build_phase_qc(out, "cluster", generated_at="2026-12-29T00:00:00Z")
    by = {m.name: m for m in summary.metrics}
    assert by["recall_at_target_granularity"].value == pytest.approx(0.097)
    assert "DAPI_GFP_RFP_KI67" in by["recall_at_target_granularity"].source_file
    assert by["recall_at_target_granularity"].status in ("pass", "warn")


# ---------------------------------------------------------------------------
# H3: data-scaled memory capped at node size + gentler high-mem OOM bump
# ---------------------------------------------------------------------------


def test_h3_probe_partition_max_mem_mb(monkeypatch):
    monkeypatch.setattr(bcomp, "_sbatch_available", lambda: True)
    monkeypatch.setattr(bcomp, "_run", lambda cmd: "245760\n491520\n983040\n")
    # 983040 * 0.98 = 963379 -> floor to 1000 = 963000 MB
    assert bcomp.probe_partition_max_mem_mb("u20") == 963000


def test_h3_data_scaled_resolution_and_node_cap(tmp_path):
    ad = tmp_path / "analysis"
    (ad / ".brieflow").mkdir(parents=True)
    (ad / "config").mkdir()
    (ad / "config" / "config.yml").write_text(
        yaml.safe_dump({"phenotype": {"channel_names": ["DAPI", "G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8"]}})
    )
    # Write synthetic merge_final.parquet files so parquet footer probing runs.
    mpq = ad / "brieflow_output" / "merge" / "parquets"
    mpq.mkdir(parents=True)
    df = pd.DataFrame({f"f_{i}": [float(j) for j in range(500)] for i in range(50)})
    df.to_parquet(mpq / "P-1_W-A1__merge_final.parquet")

    geo = bgeo.probe_geometry(ad, ad / "config" / "config.yml")
    assert geo["n_channels_phenotype"] == 9
    assert geo["max_merge_well_mb"] and geo["max_merge_well_mb"] > 0

    # Simulate large screen geometry and verify clamping at node_max_mem_mb.
    (ad / ".brieflow" / "geometry.json").write_text(
        json.dumps(
            {
                "n_tiles_per_well_phenotype": 1600,
                "n_channels_phenotype": 9,
                "well_phenotype_tile_channels": 14400,
                "max_merge_well_mb": 60000,
                "total_merge_mb": 800000,
                "library_n_genes": 20000,
            }
        )
    )
    resolved = bres.resolve(ad, node_max_mem_mb=960000)
    assert resolved["split_datasets"]["source"] == "formula"
    assert resolved["split_datasets"]["mem_mb"] == int(4.5 * 60000 + 16000)
    assert resolved["align"]["mem_mb"] == 960000
    assert resolved["align"]["capped_at_node_max"] is True
    assert resolved["bootstrap_gene"]["mem_mb"] == int(1.2 * 20000 + 8000)


def test_h3_geometry_ignores_tile_level_phenotype_parquets(tmp_path):
    """Well-level phenotype_cp.parquet probing skips zarr tile subdirs and TIFF _T- files."""
    ad = tmp_path / "analysis"
    (ad / "config").mkdir(parents=True)
    (ad / "config" / "config.yml").write_text(yaml.safe_dump({"all": {"root_fp": "brieflow_output"}}))
    ph_pq = ad / "brieflow_output" / "phenotype" / "parquets"

    well_df = pd.DataFrame({f"f_{i}": [float(j) for j in range(400)] for i in range(40)})
    tile_df = pd.DataFrame({f"f_{i}": [float(j) for j in range(1200)] for i in range(40)})

    # Zarr well + two tile subdirectories under it.
    z_well = ph_pq / "1" / "r02" / "c05" / "phenotype_cp.parquet"
    z_well.parent.mkdir(parents=True)
    well_df.to_parquet(z_well)
    z_tiles = []
    for t in ("0", "1"):
        z_tile = ph_pq / "1" / "r02" / "c05" / t / "phenotype_cp.parquet"
        z_tile.parent.mkdir(parents=True)
        tile_df.to_parquet(z_tile)
        z_tiles.append(z_tile)

    # Flat TIFF well + flat TIFF tile file.
    t_well = ph_pq / "P-2_W-A1__phenotype_cp.parquet"
    t_tile = ph_pq / "P-2_W-A1_T-0__phenotype_cp.parquet"
    well_df.to_parquet(t_well)
    tile_df.to_parquet(t_tile)

    assert bgeo._well_level_parquets(ph_pq, "phenotype_cp.parquet") == sorted([z_well, t_well])
    expected_well = bgeo._parquet_stats([z_well, t_well])
    all_including_tiles = bgeo._parquet_stats([z_well, t_well, *z_tiles, t_tile])
    geo = bgeo.probe_geometry(ad, ad / "config" / "config.yml")
    assert geo["total_phenotype_mb"] == expected_well["total_mb"]
    assert geo["total_phenotype_mb"] < all_including_tiles["total_mb"]
    assert geo["max_phenotype_well_mb"] == expected_well["max_mb"]


def test_h3_high_mem_oom_bump_uses_2x_and_clamps_to_node_ceiling():
    # High-mem cap (160 GB) bumps 2x (~321 GB), not 4x (~641 GB).
    new_mem, _ = brec.compute_oom_bump(
        {"max_rss_mb": 160000.0, "req_mem_mb": 160200.0}, None, max_mem_mb=960000
    )
    assert 300000 <= new_mem <= 330000

    # Clamps to node ceiling instead of requesting above it when not yet tried at ceiling.
    clamped, reason = brec.compute_oom_bump(
        {"max_rss_mb": 600000.0, "req_mem_mb": 600000.0}, None, max_mem_mb=960000
    )
    assert clamped == 960000
    assert "node ceiling" in reason

    # Already OOM at node ceiling -> stays above ceiling so caller escalates cleanly.
    over, _ = brec.compute_oom_bump(
        {"max_rss_mb": 950000.0, "req_mem_mb": 960000.0}, None, max_mem_mb=960000
    )
    assert over > 960000


# ---------------------------------------------------------------------------
# H4: Slurm notebook execution + scaling timeout + cluster timeout safety
# ---------------------------------------------------------------------------


def test_h4_scaling_timeout_and_slurm_srun_wrapper(tmp_path, monkeypatch):
    small = brun.notebook_timeout_s("cluster", {"library_n_genes": 500})
    large = brun.notebook_timeout_s("cluster", {"library_n_genes": 21000})
    assert small == 3600
    assert large > 25000

    monkeypatch.setenv("BRIEFLOW_NOTEBOOK_TIMEOUT_S", "7200")
    assert brun.notebook_timeout_s("cluster", {"library_n_genes": 21000}) == 7200
    monkeypatch.delenv("BRIEFLOW_NOTEBOOK_TIMEOUT_S")

    # On Slurm outside an allocation, run_phase_notebook wraps execution in srun.
    (tmp_path / "slurm").mkdir()
    (tmp_path / "slurm" / "config.yaml").write_text(
        yaml.safe_dump({"default-resources": {"slurm_partition": "u20", "slurm_account": "lab"}})
    )
    (tmp_path / "5_aggregate.py").write_text("print('ok')\n")
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    monkeypatch.setattr(brun, "probe_partition_max_mem_mb", lambda p: 960000)

    seen_cmds = []
    seen_timeouts = []

    def fake_run(cmd, **kw):
        seen_cmds.append(cmd)
        seen_timeouts.append(kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    expected_exec_s = brun.notebook_timeout_s("aggregate", {"max_merge_well_mb": 30000})
    expected_mins = (expected_exec_s + 59) // 60
    res = brun.run_phase_notebook(
        tmp_path,
        "aggregate",
        "brieflow_test",
        backend="slurm",
        geometry={"max_merge_well_mb": 30000},
    )
    assert res["ok"] is True
    assert seen_cmds[0][0] == "srun"
    assert "--partition=u20" in seen_cmds[0]
    assert "--account=lab" in seen_cmds[0]
    assert f"--time={expected_mins}" in seen_cmds[0]
    # Outer subprocess timeout includes queue headroom above execution timeout.
    assert seen_timeouts[0] > expected_exec_s


def test_h4_timeout_logged_and_cluster_refuses_truncated_pass(tmp_path, monkeypatch):
    (tmp_path / "6_cluster.py").write_text("print('hi')\n")

    def fake_timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, timeout=10)

    monkeypatch.setattr(subprocess, "run", fake_timeout)
    res = brun.run_phase_notebook(tmp_path, "cluster", "env", timeout_s=10, backend="local")
    assert res["ok"] is False and res["timed_out"] is True
    assert "TimeoutExpired" in res["log"].read_text()

    # resolve_cluster_final must return [] when the notebook pass timed out even if partial rows exist
    log = tmp_path / ".brieflow" / "cluster.notebook.log"
    log.write_text("Resolution 10: 500 clusters, median=20 genes/cluster\n")
    monkeypatch.setattr(
        brun,
        "run_phase_notebook",
        lambda *a, **k: {"ok": False, "timed_out": True, "timeout_s": 10, "log": log},
    )
    assert brun.resolve_cluster_final(tmp_path, "env", {}, {"params": []}, tmp_path / "iv.json") == []


# ---------------------------------------------------------------------------
# H5: .env setup/check, channel descriptions, price gate, honest ending
# ---------------------------------------------------------------------------


def test_h5_env_file_mode_600_gitignore_and_no_secret_leak(tmp_path, monkeypatch):
    repo = tmp_path / "myscreen-analysis"
    (repo / ".git").mkdir(parents=True)
    analysis = repo / "analysis"
    analysis.mkdir()

    init = bef.ensure_env_file(analysis)
    env_fp = Path(init["env_path"])
    assert env_fp.is_file()
    assert stat.S_IMODE(env_fp.stat().st_mode) == 0o600
    assert init["gitignored"] is True
    assert ".env" in (repo / ".gitignore").read_text()

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    bad = bef.check_api_key(analysis, model="claude-sonnet-5")
    assert bad["ok"] is False

    secret = "sk-ant-test-secret-value-1234567890"
    env_fp.write_text(f"ANTHROPIC_API_KEY={secret}\n")
    ok = bef.check_api_key(analysis, model="claude-sonnet-5")
    assert ok["ok"] is True
    assert secret not in json.dumps(ok)


def test_h5_channel_descriptions_check_and_fill(tmp_path):
    sy = tmp_path / "screen.yaml"
    sy.write_text(
        yaml.safe_dump(
            {
                "phenotype": {
                    "channels": [
                        {"biological_name": "DAPI", "description": "nuclear DNA stain"},
                        {"biological_name": "KI67", "description": None},
                    ]
                }
            }
        )
    )
    rep = bsy.check(tmp_path)
    assert rep["missing_channel_descriptions"] == ["KI67"]
    updated = bsy.set_channel_descriptions(tmp_path, {"KI67": "proliferation marker"})
    assert updated == ["KI67"]
    assert bsy.check(tmp_path)["missing_channel_descriptions"] == []


def test_h5_analyze_price_gate_and_honest_skipped_ending(tmp_path, monkeypatch):
    (tmp_path / ".brieflow").mkdir()
    (tmp_path / "brieflow_output").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.yml").write_text(
        yaml.safe_dump(
            {
                "mozzarellm": {
                    "combo_fp": "config/mozzarellm_combo.tsv",
                    "model": "claude-sonnet-5",
                    "mode": "cot",
                    "mcp": True,
                    "run_name": "run1",
                }
            }
        )
    )
    (tmp_path / "config" / "mozzarellm_combo.tsv").write_text(
        "cell_class\tchannel_combo\tleiden_resolution\tscreen_context_fp\n"
        "all\tDAPI_GFP\t18\tconfig/mozzarellm_context/ctx.json\n"
    )
    nb_log = tmp_path / ".brieflow" / "analyze.notebook.log"
    nb_log.write_text("4193 clusters over 4 clusterings, estimated input cost $113.79\n")

    notifies = []
    args = argparse.Namespace(
        analysis_dir=tmp_path,
        tag="run_h5",
        config="config/config.yml",
        backend="local",
        jobs=10,
        array_limit=10,
        use_arrays=False,
        latency_wait=5,
        cpus_per_task=1,
        mem_recs=None,
        max_attempts=3,
        no_aggregate_efficiency=True,
        require_rerun=None,
        forcerun=[],
        oom_cascade_threshold=3,
        oom_poll_seconds=30,
        disk_warn_pct=0.99,
        disk_abort_pct=0.995,
        only="analyze",
        from_phase=None,
        through=None,
        approved=True,
        approve_mozzarellm=False,
    )

    with (
        patch.object(brun, "resolve_all_phases", return_value={"filled": [], "gaps": []}),
        patch.object(brun, "screen_yaml_check", return_value={"parses": True, "missing": []}),
        patch.object(brun, "input_layout_check", return_value=0),
        patch.object(brun, "load_lab_defaults", return_value={"recovery": {"max_attempts": 3}}),
        patch.object(brun, "probe_geometry", return_value={}),
        patch.object(brun, "compute_disk_requirements", return_value={"phase_breakdown": {}}),
        patch.object(brun, "check_disk_available", return_value={"ok": True}),
        patch.object(brun, "load_interview", return_value={"params": []}),
        patch.object(brun, "_conda_env", return_value="env"),
        patch.object(brun, "write_launch_review", return_value={"review_sha256": "x"}),
        patch.object(brun, "launch_approved", return_value=True),
        patch.object(brun, "write_run_manifest", return_value=None),
        patch.object(brun, "notify_selftest"),
        patch.object(brun, "resolve_analyze_selection", return_value=None),
        patch.object(brun, "run_phase_notebook", return_value={"ok": True, "returncode": 0, "log": nb_log}),
        patch.object(brun, "notify", side_effect=lambda *a, **k: notifies.append(a[2])),
    ):
        # First invocation stops at price gate (exit 8) and writes mozzarellm_price_review.json.
        rc = brun.run_screen(args)
        assert rc == brun._RC_AWAITING_LAUNCH
        pr = json.loads((tmp_path / ".brieflow" / brun.PRICE_REVIEW_JSON).read_text())
        assert pr["dry_run_estimate"]["clusters"] == 4193
        assert pr["dry_run_estimate"]["est_input_cost_usd"] == pytest.approx(113.79)
        assert any("MOZZARELLM PRICE GATE" in m for m in notifies)

    # When RUN_ANALYZE=False, runner reports skipped honestly and never claims ALL PHASES COMPLETE.
    notifies.clear()
    iv_skip = {"params": [{"notebook": "analyze", "param_name": "RUN_ANALYZE", "value": False}]}
    with (
        patch.object(brun, "resolve_all_phases", return_value={"filled": [], "gaps": []}),
        patch.object(brun, "screen_yaml_check", return_value={"parses": True, "missing": []}),
        patch.object(brun, "input_layout_check", return_value=0),
        patch.object(brun, "load_lab_defaults", return_value={"recovery": {"max_attempts": 3}}),
        patch.object(brun, "probe_geometry", return_value={}),
        patch.object(brun, "compute_disk_requirements", return_value={"phase_breakdown": {}}),
        patch.object(brun, "check_disk_available", return_value={"ok": True}),
        patch.object(brun, "load_interview", return_value=iv_skip),
        patch.object(brun, "_conda_env", return_value="env"),
        patch.object(brun, "write_launch_review", return_value={"review_sha256": "x"}),
        patch.object(brun, "launch_approved", return_value=True),
        patch.object(brun, "write_run_manifest", return_value=None),
        patch.object(brun, "notify_selftest"),
        patch.object(brun, "notify", side_effect=lambda *a, **k: notifies.append(a[2])),
    ):
        rc2 = brun.run_screen(args)
        assert rc2 == 0
        assert not brun.phase_done(tmp_path, "analyze")
        assert any("SKIPPED" in m for m in notifies)
        assert not any("ALL PHASES COMPLETE" in m for m in notifies)


# ---------------------------------------------------------------------------
# H6: launch review hash stable across None -> auto-probe / tuned-confirmed
# ---------------------------------------------------------------------------


def test_h6_review_hash_stable_across_midrun_resolution_and_memory_edit(tmp_path):
    pre_sbs = {
        "params": [
            {
                "notebook": "sbs",
                "param_name": "THRESHOLD_READS",
                "bucket": "agent-resolved",
                "value": None,
                "value_source": None,
                "active": True,
            },
            {
                "notebook": "sbs",
                "param_name": "TEST_TILE",
                "bucket": "auto-probe",
                "value": None,
                "value_source": None,
                "active": True,
            },
            {
                "notebook": "phenotype",
                "param_name": "ALIGN",
                "bucket": "user",
                "value": True,
                "value_source": "operator",
                "active": True,
            },
        ]
    }
    post_sbs = {
        "params": [
            {
                "notebook": "sbs",
                "param_name": "THRESHOLD_READS",
                "bucket": "agent-resolved",
                "value": 400,
                "value_source": "tuned-confirmed",
                "active": True,
            },
            {
                "notebook": "sbs",
                "param_name": "TEST_TILE",
                "bucket": "auto-probe",
                "value": 188,
                "value_source": "auto-probe",
                "active": True,
            },
            {
                "notebook": "phenotype",
                "param_name": "ALIGN",
                "bucket": "user",
                "value": True,
                "value_source": "operator",
                "active": True,
            },
        ]
    }
    h_pre = blr.review_hash(pre_sbs, ["sbs", "phenotype"], "slurm", "noop")
    h_post = blr.review_hash(post_sbs, ["sbs", "phenotype"], "slurm", "noop")
    assert h_pre == h_post

    # Changing an operator decision still changes the hash and is named by diff_reviews.
    ns = argparse.Namespace(backend="slurm", lifecycle_hooks="noop", screen_id=None, approved=True)
    r1 = blr.write_launch_review(
        tmp_path, ns, "t1", interview=pre_sbs, phases=["sbs", "phenotype"],
        geometry={}, disk={}, disk_check_path=tmp_path, compute={}, lab={}, gaps=[],
    )
    blr.save_approved_review(tmp_path, r1)
    assert (tmp_path / ".brieflow" / blr.REVIEW_APPROVED_JSON).exists()

    changed = json.loads(json.dumps(post_sbs))
    changed["params"][2]["value"] = False
    r2 = blr.write_launch_review(
        tmp_path, ns, "t2", interview=changed, phases=["sbs", "phenotype"],
        geometry={}, disk={}, disk_check_path=tmp_path, compute={}, lab={}, gaps=[],
    )
    assert r2["review_sha256"] != r1["review_sha256"]
    diffs = blr.diff_reviews(r1, r2)
    assert any("phenotype.ALIGN" in d for d in diffs)


# ---------------------------------------------------------------------------
# Opus review regressions: analyze->mozzarellm wiring, QC --phase all,
# .env permission/gitignore enforcement, no issue drafts on operator gaps
# ---------------------------------------------------------------------------


def test_analyze_maps_to_mozzarellm_in_runloop_and_qc_skips_empty_analyze(
    tmp_path, monkeypatch, capsys
):
    assert bph.snakemake_module("analyze") == "mozzarellm"
    assert bph.snakemake_module("sbs") == "sbs"

    ns = argparse.Namespace(
        analysis_dir=tmp_path,
        config="config/config.yml",
        backend="slurm",
        jobs=10,
        array_limit=10,
        use_arrays=False,
        latency_wait=5,
        cpus_per_task=1,
        mem_recs=None,
        max_attempts=3,
        forcerun=[],
    )
    run_cmd = brl.build_run_cmd(ns, ["analyze"], "t1", "", 1)
    rec_cmd = brl.build_recover_cmd(ns, ["analyze"], 1)
    assert run_cmd[run_cmd.index("--modules") + 1] == "mozzarellm"
    assert rec_cmd[rec_cmd.index("--modules") + 1] == "mozzarellm"

    (tmp_path / "brieflow_output").mkdir()
    monkeypatch.setattr(
        sys,
        "argv",
        ["brieflow_qc.py", "--analysis-dir", str(tmp_path), "--phase", "all", "--json"],
    )
    assert bqc.main() == 0
    verdicts = json.loads(capsys.readouterr().out)
    assert "analyze" not in {v["phase"] for v in verdicts}
    assert not (tmp_path / "brieflow_output" / "analyze" / "eval" / "qc_summary.json").exists()


def _make_analyze_args(ad: Path, *, approve_mozzarellm: bool = True) -> argparse.Namespace:
    return argparse.Namespace(
        analysis_dir=ad,
        tag="run_env_guard",
        config="config/config.yml",
        backend="local",
        jobs=10,
        array_limit=10,
        use_arrays=False,
        latency_wait=5,
        cpus_per_task=1,
        mem_recs=None,
        max_attempts=3,
        no_aggregate_efficiency=True,
        require_rerun=None,
        forcerun=[],
        oom_cascade_threshold=3,
        oom_poll_seconds=30,
        disk_warn_pct=0.99,
        disk_abort_pct=0.995,
        only="analyze",
        from_phase=None,
        through=None,
        approved=True,
        approve_mozzarellm=approve_mozzarellm,
    )


def _setup_analyze_screen(tmp_path: Path, *, with_combo_row: bool = True) -> tuple[Path, Path]:
    repo = tmp_path / "screen-analysis"
    (repo / ".git").mkdir(parents=True)
    ad = repo / "analysis"
    (ad / ".brieflow").mkdir(parents=True)
    (ad / "brieflow_output").mkdir()
    (ad / "config").mkdir()
    cfg = {
        "mozzarellm": {
            "combo_fp": "config/mozzarellm_combo.tsv",
            "model": "claude-sonnet-5",
            "mode": "cot",
            "mcp": True,
            "run_name": "run1",
        }
    }
    (ad / "config" / "config.yml").write_text(yaml.safe_dump(cfg))
    header = "cell_class\tchannel_combo\tleiden_resolution\tscreen_context_fp\n"
    row = "all\tDAPI_GFP\t18\tconfig/mozzarellm_context/ctx.json\n" if with_combo_row else ""
    (ad / "config" / "mozzarellm_combo.tsv").write_text(header + row)
    nb_log = ad / ".brieflow" / "analyze.notebook.log"
    nb_log.write_text("42 clusters over 1 clusterings, estimated input cost $2.50\n")
    if with_combo_row:
        # Pre-seed matching price review so --approve-mozzarellm clears the price gate.
        est = brun.parse_mozzarellm_price_estimate(nb_log)
        brun.write_mozzarellm_price_review(ad, cfg, est)
    return repo, ad


def test_h5_env_security_enforced_and_operator_gaps_skip_issue_drafts(tmp_path):
    """World-readable or non-gitignored .env blocks mozzarellm; missing key, insecure .env,
    and unconfigured mozzarellm must never open upstream issue drafts."""
    # Case 1: world-readable .env + not git-ignored -> refused (rc=3), no issue draft.
    repo, ad = _setup_analyze_screen(tmp_path / "case_insecure")
    env_fp = ad / ".env"
    env_fp.write_text("ANTHROPIC_API_KEY=sk-ant-valid-test-key-1234567890\n")
    os.chmod(env_fp, 0o644)
    notifies: list[str] = []
    args = _make_analyze_args(ad, approve_mozzarellm=True)
    with (
        patch.object(brun, "resolve_all_phases", return_value={"filled": [], "gaps": []}),
        patch.object(brun, "screen_yaml_check", return_value={"parses": True, "missing": []}),
        patch.object(brun, "input_layout_check", return_value=0),
        patch.object(brun, "load_lab_defaults", return_value={"recovery": {"max_attempts": 3}}),
        patch.object(brun, "probe_geometry", return_value={}),
        patch.object(brun, "compute_disk_requirements", return_value={"phase_breakdown": {}}),
        patch.object(brun, "check_disk_available", return_value={"ok": True}),
        patch.object(brun, "load_interview", return_value={"params": []}),
        patch.object(brun, "_conda_env", return_value="env"),
        patch.object(brun, "write_launch_review", return_value={"review_sha256": "x"}),
        patch.object(brun, "launch_approved", return_value=True),
        patch.object(brun, "write_run_manifest", return_value=None),
        patch.object(brun, "notify_selftest"),
        patch.object(brun, "resolve_analyze_selection", return_value=None),
        patch.object(
            brun,
            "run_phase_notebook",
            return_value={"ok": True, "returncode": 0, "log": ad / ".brieflow" / "analyze.notebook.log"},
        ),
        patch.object(brun, "run_one_phase") as mock_run_phase,
        patch.object(brun, "notify", side_effect=lambda *a, **k: notifies.append(a[2])),
    ):
        rc = brun.run_screen(args)
        assert rc == brun._RC_TEMPLATE_GAP
        mock_run_phase.assert_not_called()
        assert any("chmod 600" in m and ".gitignore" in m for m in notifies)
        assert not (ad / ".brieflow" / "issue_draft.json").exists()

    # Case 2: missing API key -> refused (rc=3), no issue draft.
    _, ad_missing = _setup_analyze_screen(tmp_path / "case_missing_key")
    with (
        patch.object(brun, "resolve_all_phases", return_value={"filled": [], "gaps": []}),
        patch.object(brun, "screen_yaml_check", return_value={"parses": True, "missing": []}),
        patch.object(brun, "input_layout_check", return_value=0),
        patch.object(brun, "load_lab_defaults", return_value={"recovery": {"max_attempts": 3}}),
        patch.object(brun, "probe_geometry", return_value={}),
        patch.object(brun, "compute_disk_requirements", return_value={"phase_breakdown": {}}),
        patch.object(brun, "check_disk_available", return_value={"ok": True}),
        patch.object(brun, "load_interview", return_value={"params": []}),
        patch.object(brun, "_conda_env", return_value="env"),
        patch.object(brun, "write_launch_review", return_value={"review_sha256": "x"}),
        patch.object(brun, "launch_approved", return_value=True),
        patch.object(brun, "write_run_manifest", return_value=None),
        patch.object(brun, "notify_selftest"),
        patch.object(brun, "resolve_analyze_selection", return_value=None),
        patch.object(
            brun,
            "run_phase_notebook",
            return_value={
                "ok": True,
                "returncode": 0,
                "log": ad_missing / ".brieflow" / "analyze.notebook.log",
            },
        ),
        patch.object(
            brun,
            "check_api_key",
            return_value={
                "ok": False,
                "env_var": "ANTHROPIC_API_KEY",
                "reason": "ANTHROPIC_API_KEY not set",
                "env_exists": False,
                "mode_ok": False,
                "gitignored": False,
            },
        ),
        patch.object(brun, "notify"),
    ):
        rc_missing = brun.run_screen(_make_analyze_args(ad_missing, approve_mozzarellm=True))
        assert rc_missing == brun._RC_TEMPLATE_GAP
        assert not (ad_missing / ".brieflow" / "issue_draft.json").exists()

    # Case 3: mozzarellm not configured (empty combo table, rc=5) -> no issue draft.
    _, ad_empty = _setup_analyze_screen(tmp_path / "case_unconfigured", with_combo_row=False)
    with (
        patch.object(brun, "resolve_all_phases", return_value={"filled": [], "gaps": []}),
        patch.object(brun, "screen_yaml_check", return_value={"parses": True, "missing": []}),
        patch.object(brun, "input_layout_check", return_value=0),
        patch.object(brun, "load_lab_defaults", return_value={"recovery": {"max_attempts": 3}}),
        patch.object(brun, "probe_geometry", return_value={}),
        patch.object(brun, "compute_disk_requirements", return_value={"phase_breakdown": {}}),
        patch.object(brun, "check_disk_available", return_value={"ok": True}),
        patch.object(brun, "load_interview", return_value={"params": []}),
        patch.object(brun, "_conda_env", return_value="env"),
        patch.object(brun, "write_launch_review", return_value={"review_sha256": "x"}),
        patch.object(brun, "launch_approved", return_value=True),
        patch.object(brun, "write_run_manifest", return_value=None),
        patch.object(brun, "notify_selftest"),
        patch.object(brun, "resolve_analyze_selection", return_value=None),
        patch.object(
            brun,
            "run_phase_notebook",
            return_value={
                "ok": True,
                "returncode": 0,
                "log": ad_empty / ".brieflow" / "analyze.notebook.log",
            },
        ),
        patch.object(brun, "notify"),
    ):
        rc_unconf = brun.run_screen(_make_analyze_args(ad_empty, approve_mozzarellm=True))
        assert rc_unconf == brun._RC_NOTEBOOK_FAIL
        assert not (ad_empty / ".brieflow" / "issue_draft.json").exists()
