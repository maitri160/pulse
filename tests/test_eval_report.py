from evals.clustering.run_eval import build_report
from evals.report import replace_section


def test_adds_a_missing_section():
    doc = replace_section("# Results\n", "clustering", "body")
    assert "<!-- clustering:start -->\nbody\n<!-- clustering:end -->" in doc


def test_replaces_only_its_own_section():
    doc = replace_section("# R\n", "clustering", "old")
    doc = replace_section(doc, "summaries", "keep me")
    doc = replace_section(doc, "clustering", "new")
    assert "new" in doc and "old" not in doc and "keep me" in doc


def _row(pid, sim, system_same, label):
    return {"pair_id": str(pid), "similarity": sim, "system_same": system_same, "label": label,
            "labelled_by": "claude", "a_title": "A", "b_title": "B"}  # fmt: skip


def test_report_counts_wrong_merges_and_splits():
    rows = [
        _row(1, "0.90", "1", "same"),
        _row(2, "0.78", "1", "different"),  # wrong merge
        _row(3, "0.72", "0", "same"),  # wrong split
        _row(4, "0.65", "0", "different"),
    ]
    report = build_report(rows)
    assert "| 50% | 50% | 50% | 1 | 1 | 1 |" in report
    assert "### Wrong merges (1)" in report and "#2 (0.78)" in report
    assert "### Wrong splits (1)" in report and "#3 (0.72)" in report
