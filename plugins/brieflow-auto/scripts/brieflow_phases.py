"""brieflow_phases.py — canonical pipeline phase order (single source of truth).

Phases are data. The full dependency order lives here once, as (phase, notebook)
pairs; every other view is derived from it so they cannot drift:

  * ``PIPELINE_PHASES`` — full order incl. the optional ``classify`` slot.
    Consumed by the end-to-end run chain.
  * ``PHASE_ORDER`` — just the ordered phase names (dry-run / rule mapping).
  * ``PHASES`` — active phases that ship a canonical notebook / interview / QC
    (``PIPELINE_PHASES`` minus the not-yet-built slots).
  * ``NOTEBOOK_ONLY_PHASES`` — phases whose notebook writes config but that
    have no snakemake module, so their pipeline-run step is a no-op.
  * ``PHASE_NOTEBOOKS`` — phase -> notebook filename.

Add or reorder a stage by editing ``PIPELINE_PHASES``; the run chain, dry-run
order, QC, interview review, and the runner loop all follow.
"""

from __future__ import annotations

import re

#: Full dependency order as (phase, phase-notebook filename). preprocess writes
#: the combo TSVs later phases reference, so order is load-bearing.
PIPELINE_PHASES: list[tuple[str, str]] = [
    ("preprocess", "0_preprocess.py"),
    ("sbs", "1_sbs.py"),
    ("phenotype", "2_phenotype.py"),
    ("merge", "3_merge.py"),
    ("classify", "4_classify.py"),
    ("aggregate", "5_aggregate.py"),
    ("cluster", "6_cluster.py"),
    ("analyze", "7_analyze.py"),
]

#: Phases present in the chain but not yet shipping a canonical notebook —
#: skipped silently when their notebook is absent.
NOT_YET_BUILT: frozenset[str] = frozenset()

#: Phases configured by a notebook that writes config.yml but backed by no
#: snakemake module of their own name. Their notebook still runs; the
#: pipeline-run, dry-run and QC steps are no-ops.
NOTEBOOK_ONLY_PHASES: frozenset[str] = frozenset({"classify"})

#: Phases whose snakemake module name differs from the phase name.
PHASE_SNAKEMAKE_MODULE: dict[str, str] = {"analyze": "mozzarellm"}


def snakemake_module(phase: str) -> str:
    """Snakemake/flow.sh module name for a pipeline phase."""
    return PHASE_SNAKEMAKE_MODULE.get(phase, phase)


#: Ordered phase names, including optional slots.
PHASE_ORDER: tuple[str, ...] = tuple(phase for phase, _ in PIPELINE_PHASES)

#: Active phases with a canonical notebook / interview / QC.
PHASES: list[str] = [phase for phase, _ in PIPELINE_PHASES if phase not in NOT_YET_BUILT]

#: phase -> notebook filename.
PHASE_NOTEBOOKS: dict[str, str] = dict(PIPELINE_PHASES)


def phase_notebook(analysis_dir, phase: str):
    """Path of the phase's notebook in a screen: the current name, else any ``<n>_<phase>.py``
    (screens created before the 0-7 renumbering keep their old numbers)."""
    from pathlib import Path

    analysis_dir = Path(analysis_dir)
    current = analysis_dir / PHASE_NOTEBOOKS.get(phase, f"{phase}.py")
    if current.exists():
        return current
    older = sorted(analysis_dir.glob(f"[0-9]*_{phase}.py"))
    return older[0] if older else current


def notebook_phase(nb_path) -> str | None:
    """Phase of a notebook path from its ``<n>_<phase>.py`` name, whatever the number."""
    from pathlib import Path

    stem = Path(nb_path).stem
    phase = stem.split("_", 1)[1] if "_" in stem and stem.split("_", 1)[0].isdigit() else None
    return phase if phase in PHASE_NOTEBOOKS else None


#: Canonical well -> (row, col) patterns matching brieflow's WELL_ROWCOL_PATTERNS.
_WELL_ROWCOL_PATTERNS = (
    re.compile(r"^([A-Za-z]+)(\d+)$"),
    re.compile(r"^([Rr]\d+)([Cc]\d+)$"),
)


def _split_well_row_col(well: str) -> tuple[str, str] | None:
    """Split a plate well ('A1' -> ('A', '1')) or Phenix well ('r02c05' -> ('r02', 'c05'))."""
    s = str(well).strip()
    for pat in _WELL_ROWCOL_PATTERNS:
        m = pat.match(s)
        if m:
            return (m.group(1), m.group(2))
    return None


def _well_file_exists(base_dir, plate: str, well: str, suffix: str) -> bool:
    """Check a per-(plate, well) output in either zarr nested or TIFF prefix layout."""
    from pathlib import Path

    base = Path(base_dir)
    if not base.exists():
        return False
    if (base / f"P-{plate}_W-{well}__{suffix}").exists():
        return True
    rc = _split_well_row_col(well)
    if rc and (base / plate / rc[0] / rc[1] / suffix).exists():
        return True
    if (base / plate / well / suffix).exists():
        return True
    return False


def _plate_file_exists(base_dir, plate: str, suffix: str, *, glob_pattern: bool = False) -> bool:
    """Check a per-plate output in either zarr subdir or TIFF prefix layout."""
    from pathlib import Path

    base = Path(base_dir)
    if not base.exists():
        return False
    if glob_pattern:
        return bool(list((base / plate).glob(suffix))) or bool(
            list(base.glob(f"P-{plate}__{suffix}"))
        )
    return (base / plate / suffix).exists() or (base / f"P-{plate}__{suffix}").exists()


def _read_combo_plate_wells(tsv_path, only_plate=None) -> dict[str, set[str]]:
    """Read {plate_str: {well_str, ...}} from a brieflow combo TSV."""
    import csv
    from pathlib import Path

    p = Path(tsv_path)
    if not p.is_file():
        return {}
    out: dict[str, set[str]] = {}
    with open(p, newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            plate = str(row.get("plate", "")).strip()
            well = str(row.get("well", "")).strip()
            if not plate:
                continue
            if only_plate is not None and plate != str(only_plate):
                continue
            s = out.setdefault(plate, set())
            if well:
                s.add(well)
    return out


def verify_phase_plates(
    analysis_dir,
    phase: str,
    config_rel: str = "config/config.yml",
    only_plate=None,
) -> dict:
    """Verify every expected plate has its required phase outputs before reporting PASS.

    Prevents plate-sequential false successes where earlier plates finished and left
    terminal markers while a later plate OOM'd or never started. Returns
    ``{"ok", "expected_plates", "complete_plates", "missing_plates", "missing_details", "skipped"}``.
    When no combo table exists for the phase, returns ``ok=True`` with ``skipped`` set.
    """
    import csv
    from pathlib import Path

    import yaml

    ad = Path(analysis_dir)
    cfg_path = ad / config_rel
    cfg: dict = {}
    if cfg_path.is_file():
        try:
            cfg = yaml.safe_load(cfg_path.read_text()) or {}
        except (OSError, yaml.YAMLError):
            cfg = {}
    root_fp_raw = (cfg.get("all") or {}).get("root_fp") or "brieflow_output"
    root_fp = Path(root_fp_raw)
    if not root_fp.is_absolute():
        root_fp = ad / root_fp

    def _resolve_fp(rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else ad / p

    if phase in ("mozzarellm", "analyze"):
        mz = cfg.get("mozzarellm") or {}
        combo_rel = mz.get("combo_fp")
        if not combo_rel:
            return {
                "ok": True,
                "expected_plates": [],
                "complete_plates": [],
                "missing_plates": [],
                "missing_details": {},
                "skipped": "no mozzarellm combo table",
            }
        combo_fp = _resolve_fp(combo_rel)
        if not combo_fp.is_file():
            return {
                "ok": False,
                "expected_plates": [],
                "complete_plates": [],
                "missing_plates": ["mozzarellm_combo"],
                "missing_details": {"mozzarellm_combo": [f"missing {combo_fp}"]},
                "skipped": None,
            }
        run_name = mz.get("run_name") or "run1"
        split_comp = bool((cfg.get("aggregate") or {}).get("split_by_compartment", False))
        expected_views: list[str] = []
        complete_views: list[str] = []
        missing_views: list[str] = []
        missing_details: dict[str, list[str]] = {}
        with open(combo_fp, newline="") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                cc = row.get("channel_combo", "")
                cls = row.get("cell_class", "")
                res = str(row.get("leiden_resolution", ""))
                comp = row.get("compartment_combo") if split_comp else None
                view_id = f"{cc}/{cls}/{res}"
                expected_views.append(view_id)
                base = root_fp / "cluster" / cc
                if split_comp and comp:
                    base = base / comp
                run_dir = base / cls / res / "mozzarellm" / run_name
                if run_dir.is_dir() and any(run_dir.iterdir()):
                    complete_views.append(view_id)
                else:
                    missing_views.append(view_id)
                    missing_details[view_id] = [f"missing annotation outputs in {run_dir}"]
        return {
            "ok": not missing_views and bool(expected_views),
            "expected_plates": expected_views,
            "complete_plates": complete_views,
            "missing_plates": missing_views,
            "missing_details": missing_details,
            "skipped": None,
        }

    pp = cfg.get("preprocess") or {}
    if phase == "preprocess":
        sbs_pw = _read_combo_plate_wells(
            _resolve_fp(pp.get("sbs_combo_fp") or "config/sbs_combo.tsv"), only_plate
        )
        ph_pw = _read_combo_plate_wells(
            _resolve_fp(pp.get("phenotype_combo_fp") or "config/phenotype_combo.tsv"), only_plate
        )
        plates = sorted(set(sbs_pw) | set(ph_pw))
        if not plates:
            return {
                "ok": True,
                "expected_plates": [],
                "complete_plates": [],
                "missing_plates": [],
                "missing_details": {},
                "skipped": "no combo table",
            }
        complete, missing, details = [], [], {}
        for pl in plates:
            errs = []
            for well in sorted(sbs_pw.get(pl, set())):
                if not _well_file_exists(
                    root_fp / "preprocess" / "metadata" / "sbs", pl, well, "combined_metadata.parquet"
                ):
                    errs.append(f"sbs combined_metadata missing for well {well}")
            for well in sorted(ph_pw.get(pl, set())):
                if not _well_file_exists(
                    root_fp / "preprocess" / "metadata" / "phenotype",
                    pl,
                    well,
                    "combined_metadata.parquet",
                ):
                    errs.append(f"phenotype combined_metadata missing for well {well}")
            if errs:
                missing.append(pl)
                details[pl] = errs
            else:
                complete.append(pl)
        return {
            "ok": not missing,
            "expected_plates": plates,
            "complete_plates": complete,
            "missing_plates": missing,
            "missing_details": details,
            "skipped": None,
        }

    if phase == "sbs":
        pw = _read_combo_plate_wells(
            _resolve_fp(pp.get("sbs_combo_fp") or "config/sbs_combo.tsv"), only_plate
        )
        plates = sorted(pw)
        if not plates:
            return {
                "ok": True,
                "expected_plates": [],
                "complete_plates": [],
                "missing_plates": [],
                "missing_details": {},
                "skipped": "no combo table",
            }
        sbs_fp = root_fp / "sbs"
        complete, missing, details = [], [], {}
        for pl in plates:
            errs = []
            if not _plate_file_exists(sbs_fp / "eval" / "mapping", pl, "mapping_overview.tsv"):
                errs.append("missing eval/mapping/mapping_overview.tsv")
            if not _plate_file_exists(
                sbs_fp / "eval" / "segmentation", pl, "segmentation_overview.tsv"
            ):
                errs.append("missing eval/segmentation/segmentation_overview.tsv")
            for well in sorted(pw[pl]):
                if not _well_file_exists(sbs_fp / "parquets", pl, well, "cells.parquet"):
                    errs.append(f"missing parquets cells.parquet for well {well}")
            if errs:
                missing.append(pl)
                details[pl] = errs
            else:
                complete.append(pl)
        return {
            "ok": not missing,
            "expected_plates": plates,
            "complete_plates": complete,
            "missing_plates": missing,
            "missing_details": details,
            "skipped": None,
        }

    if phase == "phenotype":
        pw = _read_combo_plate_wells(
            _resolve_fp(pp.get("phenotype_combo_fp") or "config/phenotype_combo.tsv"), only_plate
        )
        plates = sorted(pw)
        if not plates:
            return {
                "ok": True,
                "expected_plates": [],
                "complete_plates": [],
                "missing_plates": [],
                "missing_details": {},
                "skipped": "no combo table",
            }
        ph_fp = root_fp / "phenotype"
        complete, missing, details = [], [], {}
        for pl in plates:
            errs = []
            if not _plate_file_exists(
                ph_fp / "eval" / "segmentation", pl, "segmentation_overview.tsv"
            ):
                errs.append("missing eval/segmentation/segmentation_overview.tsv")
            if not _plate_file_exists(
                ph_fp / "eval" / "features", pl, "*_heatmap.tsv", glob_pattern=True
            ):
                errs.append("missing eval/features/*_heatmap.tsv")
            for well in sorted(pw[pl]):
                if not _well_file_exists(ph_fp / "parquets", pl, well, "phenotype_cp.parquet"):
                    errs.append(f"missing parquets phenotype_cp.parquet for well {well}")
            if errs:
                missing.append(pl)
                details[pl] = errs
            else:
                complete.append(pl)
        return {
            "ok": not missing,
            "expected_plates": plates,
            "complete_plates": complete,
            "missing_plates": missing,
            "missing_details": details,
            "skipped": None,
        }

    if phase == "merge":
        merge_combo = (cfg.get("merge") or {}).get("merge_combo_fp") or "config/merge_combo.tsv"
        pw = _read_combo_plate_wells(_resolve_fp(merge_combo), only_plate)
        plates = sorted(pw)
        if not plates:
            return {
                "ok": True,
                "expected_plates": [],
                "complete_plates": [],
                "missing_plates": [],
                "missing_details": {},
                "skipped": "no combo table",
            }
        m_fp = root_fp / "merge"
        complete, missing, details = [], [], {}
        for pl in plates:
            errs = []
            if not _plate_file_exists(m_fp / "eval", pl, "merge_summary.tsv"):
                errs.append("missing eval/merge_summary.tsv")
            for well in sorted(pw[pl]):
                if not _well_file_exists(m_fp / "parquets", pl, well, "merge_final.parquet"):
                    errs.append(f"missing parquets merge_final.parquet for well {well}")
            if errs:
                missing.append(pl)
                details[pl] = errs
            else:
                complete.append(pl)
        return {
            "ok": not missing,
            "expected_plates": plates,
            "complete_plates": complete,
            "missing_plates": missing,
            "missing_details": details,
            "skipped": None,
        }

    return {
        "ok": True,
        "expected_plates": [],
        "complete_plates": [],
        "missing_plates": [],
        "missing_details": {},
        "skipped": f"phase {phase} is not plate-sharded",
    }
