"""Read-only recursive JSON payload diff diagnostics for mismatched bubbles.

Strictly read-only: reads local DB via CursorDB's temporary-copy mechanism and
never modifies databases, snapshots, or conflict-resolution behavior.

Privacy guarantee: never prints or stores raw message text, prompts, code,
tool arguments, raw differing scalar values, or complete JSON objects. Only
JSON paths, counts, diff categories, safe JSON type names, and up to 5 sample
bubble IDs are reported.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import content, db, importer, paths

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_SAMPLE_BUBBLES = 5
UBIQUITOUS_THRESHOLD = 0.80


def classify_json_type(value: Any) -> str:
    """Return a safe JSON type classification without leaking any value data."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return type(value).__name__


def _child_key_path(parent: str, key: str) -> str:
    if _IDENT_RE.match(key):
        return f"{parent}.{key}"
    escaped = key.replace("\\", "\\\\").replace("'", "\\'")
    return f"{parent}['{escaped}']"


@dataclass(frozen=True)
class FieldDiff:
    """A single privacy-safe structural difference at a JSON path."""

    path: str
    kind: str  # missing_on_local | missing_on_incoming | type_mismatch | scalar_mismatch
    local_type: Optional[str] = None
    incoming_type: Optional[str] = None


def diff_json_structures(
    local: Any,
    incoming: Any,
    path: str = "$",
) -> list[FieldDiff]:
    """Recursively compare two JSON-decoded structures and return FieldDiffs.

    Never captures raw values; only records JSON paths, diff categories, and
    safe JSON type classifications.
    """
    local_type = classify_json_type(local)
    incoming_type = classify_json_type(incoming)

    if local_type != incoming_type:
        return [
            FieldDiff(
                path=path,
                kind="type_mismatch",
                local_type=local_type,
                incoming_type=incoming_type,
            )
        ]

    if local_type == "object":
        diffs: list[FieldDiff] = []
        local_keys = set(local.keys())
        incoming_keys = set(incoming.keys())

        for key in sorted(incoming_keys - local_keys):
            diffs.append(
                FieldDiff(
                    path=_child_key_path(path, str(key)),
                    kind="missing_on_local",
                    local_type=None,
                    incoming_type=classify_json_type(incoming[key]),
                )
            )
        for key in sorted(local_keys - incoming_keys):
            diffs.append(
                FieldDiff(
                    path=_child_key_path(path, str(key)),
                    kind="missing_on_incoming",
                    local_type=classify_json_type(local[key]),
                    incoming_type=None,
                )
            )
        for key in sorted(local_keys & incoming_keys):
            diffs.extend(
                diff_json_structures(
                    local[key],
                    incoming[key],
                    _child_key_path(path, str(key)),
                )
            )
        return diffs

    if local_type == "array":
        diffs = []
        local_len = len(local)
        incoming_len = len(incoming)
        common_len = min(local_len, incoming_len)

        for idx in range(common_len):
            diffs.extend(
                diff_json_structures(local[idx], incoming[idx], f"{path}[{idx}]")
            )
        for idx in range(common_len, incoming_len):
            diffs.append(
                FieldDiff(
                    path=f"{path}[{idx}]",
                    kind="missing_on_local",
                    local_type=None,
                    incoming_type=classify_json_type(incoming[idx]),
                )
            )
        for idx in range(common_len, local_len):
            diffs.append(
                FieldDiff(
                    path=f"{path}[{idx}]",
                    kind="missing_on_incoming",
                    local_type=classify_json_type(local[idx]),
                    incoming_type=None,
                )
            )
        return diffs

    # Same scalar type (string, number, boolean, null)
    if local != incoming:
        return [
            FieldDiff(
                path=path,
                kind="scalar_mismatch",
                local_type=local_type,
                incoming_type=incoming_type,
            )
        ]
    return []


@dataclass
class PathDiffStats:
    """Aggregated counts for a single differing JSON path across bubbles."""

    path: str
    bubble_count: int = 0
    missing_on_local: int = 0
    missing_on_incoming: int = 0
    type_mismatch: int = 0
    scalar_mismatch: int = 0
    type_pairs: Counter = field(default_factory=Counter)


@dataclass
class BubbleSample:
    """Privacy-safe summary of one mismatched bubble (no content/values)."""

    bubble_id: str
    diff_count: int
    sample_diffs: tuple[FieldDiff, ...]


@dataclass
class BubblePayloadDiagnosticReport:
    """Aggregated read-only diagnostic report for one conversation."""

    composer_id: str
    chat_name: str
    source_project_path: str
    target_project_path: str
    total_local_bubbles: int
    total_incoming_bubbles: int
    total_shared_bubbles: int
    mismatched_bubbles: int
    matches_raw_incoming_count: int
    path_stats: dict[str, PathDiffStats]
    ubiquitous_paths: list[str]
    subset_paths: list[str]
    rewrite_changed_bubbles: int
    rewrite_path_counts: dict[str, int]
    rewrite_overlap_paths: dict[str, int]
    sample_bubbles: list[BubbleSample]


def diagnose_snapshot_bubble_payloads(
    snapshot_path: Path,
    target_project_path: str,
    global_db_path: Optional[Path] = None,
) -> BubblePayloadDiagnosticReport:
    """Perform read-only recursive JSON diff diagnostics for a snapshot vs local DB.

    Compares local bubbles (read via CursorDB's temporary copy) against
    rewritten incoming bubbles, and separately compares raw incoming bubbles
    against rewritten incoming bubbles to isolate path-rewriting effects.
    """
    snapshot = importer.read_snapshot_file(snapshot_path)
    composer_id = snapshot.get("composerId", "")
    cd = snapshot.get("composerData") or {}
    chat_name = cd.get("name") or "Untitled"
    source_path = snapshot.get("sourceProjectPath") or ""
    target_path = os.path.normpath(target_project_path)
    raw_bubbles: dict[str, Any] = snapshot.get("bubbleEntries") or {}

    if global_db_path is None:
        global_db_path = paths.get_global_db_path()

    # Path rewriting comparison (raw incoming vs rewritten incoming)
    needs_rewrite = bool(source_path and source_path != target_path)
    rewritten_bubbles: dict[str, Any] = {}
    rewrite_path_counts: Counter = Counter()
    rewrite_changed_bubbles = 0

    for bid, raw_b in raw_bubbles.items():
        if needs_rewrite:
            rew_b = importer.rewrite_paths(raw_b, source_path, target_path)
            rew_diffs = diff_json_structures(raw_b, rew_b)
            if rew_diffs:
                rewrite_changed_bubbles += 1
                for p in {d.path for d in rew_diffs}:
                    rewrite_path_counts[p] += 1
            rewritten_bubbles[bid] = rew_b
        else:
            rewritten_bubbles[bid] = raw_b

    # Read local bubbles via CursorDB's read-only temporary copy
    local_bubble_ids: set[str] = set()
    path_stats: dict[str, PathDiffStats] = {}
    mismatched_bubbles = 0
    matches_raw_incoming_count = 0
    sample_bubbles: list[BubbleSample] = []

    incoming_bubble_ids = set(rewritten_bubbles.keys())

    if global_db_path.exists():
        with db.CursorDB(global_db_path) as cdb:
            prefix = f"bubbleId:{composer_id}:"
            local_keys = cdb.list_keys(prefix)
            local_bubble_ids = {k[len(prefix):] for k in local_keys}
            shared_ids = sorted(local_bubble_ids & incoming_bubble_ids)

            for bid in shared_ids:
                local_b = cdb.get_json(f"{prefix}{bid}")
                rew_b = rewritten_bubbles[bid]

                if content.canonical_json_hash(local_b) == content.canonical_json_hash(rew_b):
                    continue

                mismatched_bubbles += 1
                if needs_rewrite and content.canonical_json_hash(local_b) == content.canonical_json_hash(
                    raw_bubbles[bid]
                ):
                    matches_raw_incoming_count += 1

                diffs = diff_json_structures(local_b, rew_b)
                seen_paths_in_bubble: set[str] = set()
                for d in diffs:
                    st = path_stats.get(d.path)
                    if st is None:
                        st = PathDiffStats(path=d.path)
                        path_stats[d.path] = st
                    if d.path not in seen_paths_in_bubble:
                        st.bubble_count += 1
                        seen_paths_in_bubble.add(d.path)
                    if d.kind == "missing_on_local":
                        st.missing_on_local += 1
                    elif d.kind == "missing_on_incoming":
                        st.missing_on_incoming += 1
                    elif d.kind == "type_mismatch":
                        st.type_mismatch += 1
                    elif d.kind == "scalar_mismatch":
                        st.scalar_mismatch += 1
                    st.type_pairs[(d.local_type, d.incoming_type)] += 1

                if len(sample_bubbles) < MAX_SAMPLE_BUBBLES:
                    sample_bubbles.append(
                        BubbleSample(
                            bubble_id=bid,
                            diff_count=len(diffs),
                            sample_diffs=tuple(diffs[:10]),
                        )
                    )
    else:
        shared_ids = []

    # Partition into ubiquitous (>= 80% of mismatched bubbles) vs subset
    sorted_paths = sorted(
        path_stats.keys(),
        key=lambda p: (-path_stats[p].bubble_count, p),
    )
    ubiquitous_paths: list[str] = []
    subset_paths: list[str] = []
    for p in sorted_paths:
        ratio = (path_stats[p].bubble_count / mismatched_bubbles) if mismatched_bubbles else 0.0
        if ratio >= UBIQUITOUS_THRESHOLD:
            ubiquitous_paths.append(p)
        else:
            subset_paths.append(p)

    rewrite_overlap_paths = {
        p: rewrite_path_counts[p]
        for p in sorted_paths
        if p in rewrite_path_counts
    }

    return BubblePayloadDiagnosticReport(
        composer_id=composer_id,
        chat_name=chat_name,
        source_project_path=source_path,
        target_project_path=target_path,
        total_local_bubbles=len(local_bubble_ids),
        total_incoming_bubbles=len(incoming_bubble_ids),
        total_shared_bubbles=len(shared_ids),
        mismatched_bubbles=mismatched_bubbles,
        matches_raw_incoming_count=matches_raw_incoming_count,
        path_stats=path_stats,
        ubiquitous_paths=ubiquitous_paths,
        subset_paths=subset_paths,
        rewrite_changed_bubbles=rewrite_changed_bubbles,
        rewrite_path_counts=dict(rewrite_path_counts),
        rewrite_overlap_paths=rewrite_overlap_paths,
        sample_bubbles=sample_bubbles,
    )


def format_diagnostic_report(
    report: BubblePayloadDiagnosticReport,
    top_n: int = 30,
) -> str:
    """Format a BubblePayloadDiagnosticReport as privacy-safe human-readable text."""
    lines = [
        f"=== Bubble Payload Diagnostics: \"{report.chat_name}\" ({report.composer_id}) ===",
        f"  Source path:          {report.source_project_path or '(none)'}",
        f"  Target path:          {report.target_project_path}",
        (
            f"  Bubbles:              local={report.total_local_bubbles}, "
            f"incoming={report.total_incoming_bubbles}, "
            f"shared={report.total_shared_bubbles}, "
            f"mismatched={report.mismatched_bubbles}"
        ),
        (
            f"  Path rewriting:       modified {report.rewrite_changed_bubbles} incoming bubble(s) "
            f"across {len(report.rewrite_path_counts)} JSON path(s); "
            f"{report.matches_raw_incoming_count} mismatched bubble(s) match unrewritten incoming"
        ),
    ]

    if report.mismatched_bubbles == 0:
        lines.append("  No mismatched shared bubbles found.")
        return "\n".join(lines)

    def _format_type_pairs(pairs: Counter) -> str:
        items = []
        for (lt, it), cnt in pairs.most_common(3):
            items.append(f"{lt or 'absent'}->{it or 'absent'}({cnt})")
        return ", ".join(items)

    sorted_paths = sorted(
        report.path_stats.keys(),
        key=lambda p: (-report.path_stats[p].bubble_count, p),
    )

    lines.append(f"\n  Top differing JSON paths (showing up to {top_n} of {len(sorted_paths)}):")
    lines.append(
        f"  {'Path':<44} {'Bubbles':>8} {'%':>6}  "
        f"{'MissLoc':>7} {'MissInc':>7} {'Type':>5} {'Scalar':>6}  Types (local->incoming)"
    )
    lines.append("  " + "-" * 116)
    for p in sorted_paths[:top_n]:
        st = report.path_stats[p]
        pct = 100.0 * st.bubble_count / report.mismatched_bubbles
        disp_p = p if len(p) <= 44 else "..." + p[-41:]
        lines.append(
            f"  {disp_p:<44} {st.bubble_count:>8} {pct:>5.1f}%  "
            f"{st.missing_on_local:>7} {st.missing_on_incoming:>7} "
            f"{st.type_mismatch:>5} {st.scalar_mismatch:>6}  "
            f"{_format_type_pairs(st.type_pairs)}"
        )

    lines.append(
        f"\n  Ubiquitous differing fields (>= {int(UBIQUITOUS_THRESHOLD * 100)}% of mismatched bubbles): "
        f"{len(report.ubiquitous_paths)}"
    )
    for p in report.ubiquitous_paths[:15]:
        st = report.path_stats[p]
        pct = 100.0 * st.bubble_count / report.mismatched_bubbles
        lines.append(f"    - {p} ({st.bubble_count}/{report.mismatched_bubbles}, {pct:.1f}%)")

    lines.append(
        f"  Subset differing fields (< {int(UBIQUITOUS_THRESHOLD * 100)}% of mismatched bubbles): "
        f"{len(report.subset_paths)}"
    )
    for p in report.subset_paths[:15]:
        st = report.path_stats[p]
        pct = 100.0 * st.bubble_count / report.mismatched_bubbles
        lines.append(f"    - {p} ({st.bubble_count}/{report.mismatched_bubbles}, {pct:.1f}%)")

    if report.rewrite_path_counts:
        lines.append("\n  Path-rewriting impact:")
        if report.rewrite_overlap_paths:
            lines.append(
                f"    Paths BOTH rewritten by rewrite_paths() AND differing vs local "
                f"({len(report.rewrite_overlap_paths)}):"
            )
            for p, rew_cnt in sorted(
                report.rewrite_overlap_paths.items(), key=lambda kv: (-kv[1], kv[0])
            )[:15]:
                mis_cnt = report.path_stats[p].bubble_count
                lines.append(
                    f"      - {p}: rewritten in {rew_cnt} bubble(s), mismatched vs local in {mis_cnt} bubble(s)"
                )
        else:
            lines.append("    No overlap between rewrite_paths()-modified fields and local-vs-incoming mismatches.")
        top_rew = sorted(report.rewrite_path_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        lines.append("    Top paths modified by rewrite_paths() on incoming snapshot:")
        for p, cnt in top_rew:
            lines.append(f"      - {p}: {cnt} bubble(s)")

    if report.sample_bubbles:
        lines.append(
            f"\n  Sample mismatched bubble IDs (showing {len(report.sample_bubbles)} of {report.mismatched_bubbles}; no content printed):"
        )
        for sample in report.sample_bubbles:
            diff_summary = ", ".join(
                f"{d.path}[{d.kind}:{d.local_type or 'absent'}->{d.incoming_type or 'absent'}]"
                for d in sample.sample_diffs
            )
            more = f" (+{sample.diff_count - len(sample.sample_diffs)} more)" if sample.diff_count > len(sample.sample_diffs) else ""
            lines.append(f"    - {sample.bubble_id} ({sample.diff_count} diff(s)): {diff_summary}{more}")

    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m cursor_saves.diagnostics",
        description=(
            "Read-only recursive JSON payload diff diagnostic for mismatched "
            "conversation bubbles (never modifies DBs or prints message content)."
        ),
    )
    parser.add_argument(
        "--target-project",
        "-p",
        required=True,
        help="Target local project path (e.g. /Users/you/Projects/my-app)",
    )
    parser.add_argument(
        "--snapshot",
        "-f",
        action="append",
        default=[],
        help="Path to a specific snapshot file (.json or .json.gz). Repeatable.",
    )
    parser.add_argument(
        "--snapshot-dir",
        help="Directory containing snapshots (default: auto-detected for --target-project)",
    )
    parser.add_argument(
        "--composer-id",
        action="append",
        default=[],
        help="Filter to specific composer ID(s) or prefix(es). Repeatable.",
    )
    parser.add_argument(
        "--global-db",
        help="Optional override path to global state.vscdb (read-only via temp copy)",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=30,
        help="Number of top differing JSON paths to display (default: 30)",
    )
    args = parser.parse_args(argv)

    snapshot_files: list[Path] = []
    if args.snapshot:
        snapshot_files = [Path(s) for s in args.snapshot]
    else:
        snap_dir = (
            Path(args.snapshot_dir)
            if args.snapshot_dir
            else importer.find_snapshot_dir_for_project(args.target_project)
        )
        if not snap_dir or not snap_dir.exists():
            print(
                f"Error: Could not find snapshot directory for '{args.target_project}'. "
                "Specify --snapshot or --snapshot-dir.",
                file=sys.stderr,
            )
            return 1
        snapshot_files = importer.list_snapshot_files(snap_dir)

    if args.composer_id:
        prefixes = tuple(args.composer_id)
        filtered = []
        for sf in snapshot_files:
            stem = sf.name
            if stem.endswith(".json.gz"):
                stem = stem[:-8]
            elif stem.endswith(".json"):
                stem = stem[:-5]
            if stem.startswith(prefixes):
                filtered.append(sf)
        snapshot_files = filtered

    if not snapshot_files:
        print("No matching snapshot files found.", file=sys.stderr)
        return 1

    global_db_path = Path(args.global_db) if args.global_db else paths.get_global_db_path()

    for sf in snapshot_files:
        report = diagnose_snapshot_bubble_payloads(
            sf,
            target_project_path=args.target_project,
            global_db_path=global_db_path,
        )
        if report.mismatched_bubbles > 0 or args.snapshot or args.composer_id:
            print(format_diagnostic_report(report, top_n=args.top))
            print()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
