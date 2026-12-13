"""Verification test1 for singleton Data store and markdown-it-py campaign brief extraction."""

from __future__ import annotations

from pathlib import Path
import sys

from markdown_it import MarkdownIt

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data import CAMPAIGN_BRIEFS_DIR, Data


def test_data_singleton_and_campaigns() -> None:
    data1 = Data()
    data2 = Data()

    assert data1 is data2, "Data must be a singleton instance"
    assert data1.root_path == CODE_DIR.parent
    assert (data1.root_path / "dataset" / "media").is_dir()

    # 1. Verify shared in-memory SQLite DB tables
    tables = data1.query_db(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    )
    table_names = [row["name"] for row in tables]
    expected_tables = [
        "ab_tests",
        "ad_limits",
        "ads",
        "case_scopes",
        "delivery_report",
        "outcome_reports",
        "secondary_reports",
        "video_segment_metrics",
    ]
    assert table_names == expected_tables, f"Unexpected tables: {table_names}"
    assert data1.get_db() is data1.db

    expected_counts = {
        "ab_tests": 210,
        "ad_limits": 792,
        "ads": 221,
        "case_scopes": 1239,
        "delivery_report": 2155,
        "outcome_reports": 4571,
        "secondary_reports": 2193,
        "video_segment_metrics": 594,
    }
    for tbl, expected_count in expected_counts.items():
        actual = data1.query_db(f'SELECT COUNT(*) AS n FROM "{tbl}"')[0]["n"]
        assert actual == expected_count, f"{tbl}: expected {expected_count}, got {actual}"

    # 2. Verify pandas marketing requests loading
    requests_df = data1.get_requests()
    assert len(requests_df) == 500, f"Expected 500 requests, got {len(requests_df)}"
    assert "case_id" in requests_df.columns
    assert "campaign_id" in requests_df.columns

    # 3. Verify markdown-it-py campaign extraction logic matches Data.get_campaigns()
    md = MarkdownIt()
    extracted: dict[str, dict] = {}
    for md_path in sorted(CAMPAIGN_BRIEFS_DIR.glob("*.md")):
        cid, details = data1._parse_campaign_brief(md_path, md)
        extracted[cid] = details

    campaigns = data1.get_campaigns()
    assert len(campaigns) == len(extracted) == 30
    assert campaigns == extracted

    for cid, details in campaigns.items():
        assert set(details.keys()) == {
            "name",
            "title",
            "What the campaign is about",
            "Success criteria",
            "Budget",
        }, f"Unexpected keys for {cid}: {details.keys()}"
        assert set(details["Success criteria"].keys()) == {
            "Primary metric",
            "Qualifying outcome",
        }, f"Unexpected Success criteria keys for {cid}"
        assert set(details["Budget"].keys()) == {
            "Total budget",
            "Testing allowance",
            "Decision deadline",
        }, f"Unexpected Budget keys for {cid}"
        assert details["name"] in data1.supported_campaign

    print(f"Total campaigns: {len(campaigns)}")
    for cid, details in campaigns.items():
        print(f"{cid} : {details['name']} : {details['title']}")


if __name__ == "__main__":
    test_data_singleton_and_campaigns()
