"""旧群翻译开关、投递快照不能因正文卡片升级而丢失。"""
import importlib.util
from pathlib import Path
import unittest

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


class RSSCardMigrationTests(unittest.TestCase):
    def test_original_link_defaults_off_on_upgrade_and_for_new_groups(self):
        path = Path(__file__).resolve().parents[1] / "nsy/plugins/rssget/migrations/ab37209e84cf_optional_original_link.py"
        spec = importlib.util.spec_from_file_location("rss_original_link_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        self.assertEqual(migration.down_revision, "f61c5ea109be")
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            db.execute(text("CREATE TABLE Group_config (group_id TEXT PRIMARY KEY, include_original BOOLEAN NOT NULL)"))
            db.execute(text("INSERT INTO Group_config VALUES ('a', 1), ('b', 0)"))
            migration.upgrade("other-bind")
            self.assertEqual(len(inspect(db).get_columns("Group_config")), 2)
            migration.upgrade()
            db.execute(text("INSERT INTO Group_config (group_id, include_original) VALUES ('c', 1)"))
            self.assertEqual(db.execute(text("SELECT * FROM Group_config ORDER BY group_id")).all(),
                             [("a", 1, 0), ("b", 0, 0), ("c", 1, 0)])
            db.execute(text("UPDATE Group_config SET show_original_link=1 WHERE group_id='a'"))
            migration.downgrade("other-bind")
            self.assertEqual(db.scalar(text("SELECT show_original_link FROM Group_config WHERE group_id='a'")), 1)
            migration.downgrade()
            self.assertEqual(db.execute(text("SELECT * FROM Group_config ORDER BY group_id")).all(),
                             [("a", 1), ("b", 0), ("c", 1)])

    def test_existing_group_modes_and_feed_survive_round_trip(self):
        path = Path(__file__).resolve().parents[1] / "nsy/plugins/rssget/migrations/c7d6a584bf12_rss_cards.py"
        spec = importlib.util.spec_from_file_location("rss_cards_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        self.assertEqual(migration.down_revision, "f690a3d4b125")
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            db.execute(text("CREATE TABLE Group_config (group_id TEXT PRIMARY KEY, if_need_translate BOOLEAN NOT NULL)"))
            db.execute(text("INSERT INTO Group_config VALUES ('a', 1), ('b', 0)"))
            db.execute(text("CREATE TABLE rss_feed_cache (account_id TEXT PRIMARY KEY, entries TEXT NOT NULL)"))
            db.execute(text("INSERT INTO rss_feed_cache VALUES ('user', 'untouched')"))
            migration.upgrade("other-bind")
            self.assertEqual(len(inspect(db).get_columns("Group_config")), 2)
            migration.upgrade()
            db.execute(text("INSERT INTO Group_config (group_id, if_need_translate) VALUES ('c', 1)"))
            self.assertEqual(db.execute(text("SELECT * FROM Group_config ORDER BY group_id")).all(),
                             [("a", 1, 0), ("b", 0, 0), ("c", 1, 0)])
            self.assertEqual(db.execute(text("SELECT entries, avatar_url FROM rss_feed_cache")).one(),
                             ("untouched", None))
            migration.downgrade("other-bind")
            self.assertEqual(len(inspect(db).get_columns("Group_config")), 3)
            migration.downgrade()
            self.assertEqual(db.execute(text("SELECT * FROM Group_config ORDER BY group_id")).all(),
                             [("a", 1), ("b", 0), ("c", 1)])
            self.assertEqual(db.execute(text("SELECT * FROM rss_feed_cache")).one(), ("user", "untouched"))

    def test_avatar_migration_roundtrip_isolated_from_existing_feed(self):
        path = Path(__file__).resolve().parents[1] / "nsy/plugins/rssget/migrations/f61c5ea109be_rss_avatar_cache.py"
        spec = importlib.util.spec_from_file_location("rss_avatar_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        self.assertEqual(migration.down_revision, "c7d6a584bf12")
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            db.execute(text("CREATE TABLE rss_feed_cache (account_id TEXT PRIMARY KEY, avatar_url TEXT)"))
            db.execute(text("INSERT INTO rss_feed_cache VALUES ('user', 'original')"))
            migration.upgrade("other-bind")
            self.assertFalse(inspect(db).has_table("rss_avatar_cache"))
            migration.upgrade()
            self.assertEqual(inspect(db).get_pk_constraint("rss_avatar_cache")["constrained_columns"],
                             ["account_id", "platform"])
            migration.downgrade("other-bind")
            self.assertTrue(inspect(db).has_table("rss_avatar_cache"))
            migration.downgrade()
            self.assertFalse(inspect(db).has_table("rss_avatar_cache"))
            self.assertEqual(db.execute(text("SELECT * FROM rss_feed_cache")).one(), ("user", "original"))
