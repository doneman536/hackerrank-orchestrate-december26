"""Shared singleton data store for SQLite databases, marketing requests, and campaign briefs."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from markdown_it import MarkdownIt
import pandas as pd

ROOT_PATH = Path(__file__).resolve().parent.parent
DATASET_DIR = ROOT_PATH / "dataset"
CAMPAIGN_BRIEFS_DIR = DATASET_DIR / "campaign_briefs"
SAMPLE_REQUESTS_PATH = DATASET_DIR / "sample_marketing_requests.csv"
REAL_REQUESTS_PATH = DATASET_DIR / "marketing_requests.csv"

# Toggle or point to SAMPLE_REQUESTS_PATH vs REAL_REQUESTS_PATH before initializing Data.
USE_SAMPLE = False
REQUESTS_PATH = SAMPLE_REQUESTS_PATH if USE_SAMPLE else REAL_REQUESTS_PATH


class Data:
    """Singleton container providing shared read access to DB, requests, and campaign briefs."""

    _instance: Data | None = None

    def __new__(cls, *args: Any, **kwargs: Any) -> Data:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self, requests_path: Path | str | None = None) -> None:
        if self._initialized:
            return
        self.root_path: Path = ROOT_PATH
        self.dataset_dir: Path = DATASET_DIR
        self.requests_path: Path = Path(requests_path) if requests_path is not None else REQUESTS_PATH
        self.supported_campaign: list[str] = []

        self.db: sqlite3.Connection = self._load_in_memory_sqlite()
        self.requests: pd.DataFrame = pd.read_csv(self.requests_path)
        self.campaigns: dict[str, dict[str, Any]] = self._load_campaigns()
        self._initialized = True

    @staticmethod
    def _extract_inline_text(token: Any) -> str:
        """Return plain text from a markdown-it inline token."""
        if not token.children:
            return token.content.strip()
        return "".join(child.content for child in token.children).strip()

    @staticmethod
    def _extract_bold_label_and_value(token: Any) -> tuple[str, str]:
        """Split a '**Label** value' inline token into (label, value)."""
        children = token.children or []
        label_parts: list[str] = []
        value_parts: list[str] = []
        in_strong = False
        for child in children:
            if child.type == "strong_open":
                in_strong = True
            elif child.type == "strong_close":
                in_strong = False
            elif in_strong:
                label_parts.append(child.content)
            else:
                value_parts.append(child.content)
        return "".join(label_parts).strip(), "".join(value_parts).strip()

    def _parse_campaign_brief(self, md_path: Path, md: MarkdownIt) -> tuple[str, dict[str, Any]]:
        """Parse one campaign brief markdown file using MarkdownIt into (campaign_id, details)."""
        tokens = md.parse(md_path.read_text(encoding="utf-8"))

        name = ""
        title = ""
        campaign_id = ""
        about_paragraphs: list[str] = []
        success_criteria: dict[str, str] = {}
        budget: dict[str, str] = {}

        current_h2: str | None = None
        in_heading = False
        in_list = False

        for idx, tok in enumerate(tokens):
            if tok.type == "heading_open":
                in_heading = True
                heading_text = self._extract_inline_text(tokens[idx + 1])
                if tok.tag == "h1":
                    parts = [part.strip() for part in heading_text.split("·", 1)]
                    name = parts[0]
                    title = parts[1] if len(parts) > 1 else ""
                elif tok.tag == "h2":
                    current_h2 = heading_text
            elif tok.type == "heading_close":
                in_heading = False
            elif tok.type == "bullet_list_open":
                in_list = True
            elif tok.type == "bullet_list_close":
                in_list = False
            elif tok.type == "inline" and not in_heading:
                if in_list:
                    label, value = self._extract_bold_label_and_value(tok)
                    if current_h2 is None and label == "Campaign ID":
                        campaign_id = value
                    elif current_h2 == "Success criteria":
                        success_criteria[label] = value
                    elif current_h2 == "Budget":
                        budget[label] = value
                elif current_h2 == "What the campaign is about":
                    text = self._extract_inline_text(tok)
                    if text:
                        about_paragraphs.append(text)

        if not campaign_id:
            raise ValueError(f"Missing Campaign ID in {md_path}")

        brief_data: dict[str, Any] = {
            "name": name,
            "title": title,
            "What the campaign is about": "\n".join(about_paragraphs),
            "Success criteria": success_criteria,
            "Budget": budget,
        }
        return campaign_id, brief_data

    def _load_in_memory_sqlite(self) -> sqlite3.Connection:
        """Create a shared :memory: SQLite database and load all dataset tables."""
        conn = sqlite3.connect(":memory:", uri=True)
        conn.row_factory = sqlite3.Row

        sqlite_files = sorted(self.dataset_dir.glob("*.sqlite"))
        if not sqlite_files:
            raise FileNotFoundError(f"No .sqlite files found in {self.dataset_dir}")

        for idx, db_path in enumerate(sqlite_files):
            alias = f"src_{idx}"
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn.execute(f"ATTACH DATABASE ? AS {alias}", (uri,))
            try:
                objects = conn.execute(
                    f"SELECT type, name, sql FROM {alias}.sqlite_master WHERE sql IS NOT NULL"
                ).fetchall()
                tables = [row for row in objects if row["type"] == "table"]
                indexes = [row for row in objects if row["type"] == "index"]

                for tbl in tables:
                    table_name = tbl["name"]
                    conn.execute(tbl["sql"])
                    quoted = table_name.replace('"', '""')
                    conn.execute(f'INSERT INTO main."{quoted}" SELECT * FROM {alias}."{quoted}"')

                for idx_row in indexes:
                    conn.execute(idx_row["sql"])

                conn.commit()
            finally:
                conn.execute(f"DETACH DATABASE {alias}")

        conn.execute("PRAGMA query_only = ON")
        return conn

    def _load_campaigns(self) -> dict[str, dict[str, Any]]:
        """Parse all campaign brief markdown files with MarkdownIt and track campaign names."""
        md = MarkdownIt()
        campaigns: dict[str, dict[str, Any]] = {}

        for md_path in sorted(CAMPAIGN_BRIEFS_DIR.glob("*.md")):
            campaign_id, details = self._parse_campaign_brief(md_path, md)
            campaigns[campaign_id] = details
            if details["name"] and details["name"] not in self.supported_campaign:
                self.supported_campaign.append(details["name"])

        return dict(sorted(campaigns.items(), key=lambda item: item[0]))

    @classmethod
    def reset(cls) -> None:
        """Close the shared connection and clear the singleton (primarily for tests)."""
        if cls._instance is not None and getattr(cls._instance, "_initialized", False):
            try:
                cls._instance.db.close()
            except sqlite3.Error:
                pass
        cls._instance = None

    def get_db(self) -> sqlite3.Connection:
        """Return the shared read-only in-memory SQLite connection."""
        return self.db

    def query_db(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> list[dict[str, Any]]:
        """Execute a read query against the shared in-memory SQLite DB."""
        cursor = self.db.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]

    def get_requests(self) -> pd.DataFrame:
        """Return the loaded marketing requests DataFrame."""
        return self.requests

    def get_campaigns(self) -> dict[str, dict[str, Any]]:
        """Return the parsed campaign briefs dictionary keyed by campaign_id."""
        return self.campaigns

    def get_supported_campaigns(self) -> list[str]:
        """Return the tracked list of supported campaign company names."""
        return list(self.supported_campaign)
