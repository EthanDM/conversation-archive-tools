from __future__ import annotations

import io
import sqlite3
import shutil
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

SOURCE_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCE_DIR))

from conversation_archive.chatgpt.audit import audit_export
from conversation_archive.chatgpt.handoff import export_handoff
from conversation_archive.chatgpt.index import index_export
from conversation_archive.chatgpt.refresh import validate_database
from conversation_archive.chatgpt.search import search


FIXTURE_EXPORT = Path(__file__).parent / "fixtures" / "chatgpt_export"


class ChatGPTExportIndexTests(unittest.TestCase):
    def test_indexes_and_searches_a_synthetic_official_export(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            db_path = Path(temporary) / "export.sqlite"
            index_export(
                FIXTURE_EXPORT,
                db_path,
                include_hidden=False,
                write_markdown_dir=None,
                limit=None,
                progress_every=0,
                reset=True,
                all_nodes=False,
                incremental=False,
            )
            with sqlite3.connect(db_path) as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM conversations").fetchone()[0], 1)
                self.assertEqual(connection.execute("SELECT count(*) FROM messages").fetchone()[0], 2)
            self.assertEqual(validate_database(db_path), (1, 2))

            index_export(
                FIXTURE_EXPORT,
                db_path,
                include_hidden=False,
                write_markdown_dir=None,
                limit=None,
                progress_every=0,
                reset=False,
                all_nodes=False,
                incremental=False,
            )
            self.assertEqual(validate_database(db_path), (1, 2))

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    search(
                        db_path,
                        '"local archive"',
                        limit=5,
                        include_text=True,
                        context=1,
                        width=80,
                        snippet_lines=3,
                    ),
                    0,
                )
            self.assertIn("Fixture planning conversation", output.getvalue())
            self.assertIn("SQLite FTS index", output.getvalue())
            handoff_path = Path(temporary) / "handoff.md"
            self.assertEqual(export_handoff(db_path, ["fixture-conversation"], handoff_path, output_format="markdown", redactions=["SQLite"]), 1)
            self.assertIn("[REDACTED] FTS index", handoff_path.read_text(encoding="utf-8"))

    def test_audits_and_indexes_a_zip_export(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive_path = root / "export.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.write(FIXTURE_EXPORT / "conversations.json", "export/conversations.json")
            self.assertEqual(audit_export(archive_path)["conversations"], 1)
            db_path = root / "export.sqlite"
            index_export(archive_path, db_path, include_hidden=False, write_markdown_dir=None, limit=None, progress_every=0, reset=True, all_nodes=False, incremental=False)
            with sqlite3.connect(db_path) as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM conversations").fetchone()[0], 1)

    def test_indexes_a_sharded_export(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copy(FIXTURE_EXPORT / "conversations.json", root / "conversations-001.json")
            db_path = root / "export.sqlite"
            index_export(root, db_path, include_hidden=False, write_markdown_dir=None, limit=None, progress_every=0, reset=True, all_nodes=False, incremental=False)
            with sqlite3.connect(db_path) as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM conversations").fetchone()[0], 1)

    def test_rebuilds_a_legacy_external_content_fts_index(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            db_path = Path(temporary) / "export.sqlite"
            index_export(FIXTURE_EXPORT, db_path, include_hidden=False, write_markdown_dir=None, limit=None, progress_every=0, reset=True, all_nodes=False, incremental=False)
            with sqlite3.connect(db_path) as connection:
                connection.executescript(
                    """
                    DROP TRIGGER messages_ai;
                    DROP TRIGGER messages_ad;
                    DROP TRIGGER messages_au;
                    DROP TABLE messages_fts;
                    CREATE VIRTUAL TABLE messages_fts USING fts5(
                      text,
                      conversation_id UNINDEXED,
                      title,
                      role UNINDEXED,
                      create_time_iso UNINDEXED,
                      content='messages',
                      content_rowid='id'
                    );
                    """
                )
            index_export(FIXTURE_EXPORT, db_path, include_hidden=False, write_markdown_dir=None, limit=0, progress_every=0, reset=False, all_nodes=False, incremental=True)
            self.assertEqual(validate_database(db_path), (1, 2))

    def test_records_project_ids_and_migrates_older_indexes(self) -> None:
        import json
        base = json.loads((FIXTURE_EXPORT / "conversations.json").read_text(encoding="utf-8"))[0]
        variants = [("first", "g-p-synthetic"), ("second", "g-p-synthetic"), ("custom-gpt", "g-synthetic"), ("plain", None)]
        export = []
        for conversation_id, template_id in variants:
            conversation = dict(base, conversation_id=conversation_id, id=conversation_id)
            conversation["conversation_template_id"] = template_id
            export.append(conversation)
        expected = {"first": "g-p-synthetic", "second": "g-p-synthetic", "custom-gpt": None, "plain": None}

        def run(root: Path, db_path: Path, limit: int | None) -> None:
            index_export(root, db_path, include_hidden=False, write_markdown_dir=None, limit=limit, progress_every=0, reset=False, all_nodes=False, incremental=True)

        def state(db_path: Path) -> tuple[dict, str]:
            with sqlite3.connect(db_path) as connection:
                projects = dict(connection.execute("SELECT conversation_id, project_id FROM conversations"))
                version = connection.execute("SELECT value FROM index_meta WHERE key='indexer_version_applied'").fetchone()[0]
            return projects, version

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "conversations.json").write_text(json.dumps(export), encoding="utf-8")
            db_path = root / "export.sqlite"
            run(root, db_path, None)
            self.assertEqual(state(db_path), (expected, "6"))
            # Make it a populated version-5 index with unchanged timestamps: no column, version 5.
            with sqlite3.connect(db_path) as connection:
                connection.executescript(
                    "CREATE TABLE old (conversation_id TEXT PRIMARY KEY, title TEXT, create_time REAL, update_time REAL, create_time_iso TEXT, update_time_iso TEXT);"
                    "INSERT INTO old SELECT conversation_id, title, create_time, update_time, create_time_iso, update_time_iso FROM conversations;"
                    "PRAGMA legacy_alter_table=ON; DROP TABLE conversations; ALTER TABLE old RENAME TO conversations;"
                    "UPDATE index_meta SET value='5' WHERE key='indexer_version_applied';"
                )
            # Neither a zero-row nor a limited upgrade records version 6.
            run(root, db_path, 0)
            self.assertEqual(state(db_path), (dict.fromkeys(expected), "5"))
            run(root, db_path, 1)
            self.assertEqual(state(db_path)[1], "5")
            run(root, db_path, None)
            self.assertEqual(state(db_path), (expected, "6"))


if __name__ == "__main__":
    unittest.main()
