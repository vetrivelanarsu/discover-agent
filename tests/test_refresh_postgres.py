"""Optional scheduler integration tests against the isolated local test database."""

import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg
from psycopg.conninfo import conninfo_to_dict

import embed
import refresh_support


TEST_DSN = os.getenv('DISCOVER_TEST_DATABASE_URL')


@unittest.skipUnless(TEST_DSN, 'Set DISCOVER_TEST_DATABASE_URL for isolated Postgres tests')
class RefreshPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        settings = conninfo_to_dict(TEST_DSN)
        if settings.get('host') not in {'127.0.0.1', 'localhost', '::1'} or settings.get('dbname') != 'discover_agent_task10':
            raise RuntimeError('Use only the isolated localhost discover_agent_task10 database.')
        root = Path(__file__).resolve().parents[1]
        with psycopg.connect(TEST_DSN, autocommit=True) as conn:
            for name in ('001_create_articles.sql', '002_add_embeddings.sql'):
                conn.execute((root / 'sql' / name).read_text(), prepare=False)

    def setUp(self):
        self.conn = psycopg.connect(TEST_DSN)
        self.conn.execute('CREATE TEMP TABLE articles (id bigint PRIMARY KEY, title text, body text, embedding vector(768), embedded_at timestamptz)')
        self.factory = MagicMock()

    def tearDown(self):
        self.conn.rollback()
        self.conn.close()

    def seed(self, count):
        for index in range(1, count + 1):
            self.conn.execute('INSERT INTO articles (id, title, body) VALUES (%s, %s, %s)', (index, f'Title {index}', 'Source evidence'))

    def count_embedded(self):
        return self.conn.execute('SELECT count(*) FROM articles WHERE embedding IS NOT NULL').fetchone()[0]

    def test_second_run_embeds_nothing_after_first_success(self):
        self.seed(2)
        with patch('embed.embed_batch', return_value=[[1.0] + [0.0] * 767] * 2) as batch:
            first = embed.embed_articles(self.conn, client_factory=self.factory)
            second = embed.embed_articles(self.conn, client_factory=self.factory)
        self.assertEqual(first['embedded'], 2)
        self.assertEqual(second['requests'], 0)
        self.assertEqual(self.count_embedded(), 2)
        batch.assert_called_once()
        self.factory.assert_called_once()

    def test_later_failed_call_retains_completed_batch(self):
        self.seed(11)
        with patch('embed.embed_batch', side_effect=[[[1.0] + [0.0] * 767] * 10, TimeoutError()]):
            result = embed.embed_articles(self.conn, max_articles=11, max_requests=2, client_factory=self.factory, sleep=lambda _: None)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['embedded'], 10)
        self.assertEqual(self.count_embedded(), 10)

    def test_source_change_rolls_back_every_write_in_that_batch(self):
        self.seed(2)
        def changed(_client, _texts):
            self.conn.execute("UPDATE articles SET body = 'Changed source' WHERE id = 2")
            return [[1.0] + [0.0] * 767] * 2
        with patch('embed.embed_batch', side_effect=changed):
            result = embed.embed_articles(self.conn, client_factory=self.factory)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['embedded'], 0)
        self.assertEqual(self.count_embedded(), 0)

    def test_lock_blocks_other_connections_and_releases_after_success(self):
        with patch('refresh_support.load_dotenv'), patch.dict('os.environ', DATABASE_URL='test'), patch('refresh_support.connect_database', side_effect=lambda: psycopg.connect(TEST_DSN, autocommit=True)):
            with refresh_support.job_database() as (_, check_lock):
                check_lock()
                with self.assertRaises(refresh_support.JobAlreadyRunning):
                    with refresh_support.job_database():
                        self.fail('Overlap should have been blocked')
            with refresh_support.job_database() as (_, check_lock):
                check_lock()

    def test_lock_is_released_when_the_job_fails(self):
        with patch('refresh_support.load_dotenv'), patch.dict('os.environ', DATABASE_URL='test'), patch('refresh_support.connect_database', side_effect=lambda: psycopg.connect(TEST_DSN, autocommit=True)):
            with self.assertRaises(ValueError):
                with refresh_support.job_database():
                    raise ValueError('Simulated job failure')
            with refresh_support.job_database() as (_, check_lock):
                check_lock()


if __name__ == '__main__':
    unittest.main()
