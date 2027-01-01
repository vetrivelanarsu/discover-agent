import json
import math
import tempfile
import unittest
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import httpx
import psycopg
from google import genai
from google.genai import errors, types

import embed
import ingest
import refresh_support
import scheduled_refresh


def article_rows(count):
    return [(index, f'Title {index}', 'Body evidence') for index in range(1, count + 1)]


def fake_database(rows):
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = rows
    conn.execute.return_value.fetchone.return_value = (1,)
    return conn


class EmbeddingTests(unittest.TestCase):
    def run_embedding(self, rows, **kwargs):
        conn = fake_database(rows)
        client = MagicMock()
        client.__enter__.return_value = client
        factory = Mock(return_value=client)
        batch = Mock(side_effect=lambda client, texts: [[1.0] + [0.0] * 767 for _ in texts])
        with patch('embed.register_vector'), patch('embed.embed_batch', batch):
            result = embed.embed_articles(conn, client_factory=factory, sleep=Mock(), **kwargs)
        return result, conn, factory, batch

    def test_empty_queue_opens_no_model_client(self):
        result, _, factory, batch = self.run_embedding([])
        self.assertEqual(result['requests'], 0)
        self.assertEqual(result['status'], 'complete')
        factory.assert_not_called()
        batch.assert_not_called()

    def test_default_limits_admit_only_ten_articles_and_one_request(self):
        result, conn, _, batch = self.run_embedding(article_rows(11))
        self.assertEqual(result['embedded'], 10)
        self.assertEqual(result['requests'], 1)
        self.assertEqual(result['remaining_at_least'], 1)
        self.assertEqual(result['status'], 'limited')
        self.assertEqual(conn.execute.call_args_list[0].args[1], (11,))
        batch.assert_called_once()
        updates = [call for call in conn.execute.call_args_list if 'UPDATE' in call.args[0]]
        self.assertEqual(len(updates), 10)
        self.assertIn('embedding IS NULL', updates[0].args[0])
        self.assertIn('body IS NOT DISTINCT FROM', updates[0].args[0])

    def test_increasing_article_limit_alone_does_not_raise_request_limit(self):
        result, conn, _, batch = self.run_embedding(article_rows(11), max_articles=100)
        self.assertEqual(result['embedded'], 10)
        self.assertEqual(conn.execute.call_args_list[0].args[1], (11,))
        batch.assert_called_once()

    def test_explicit_multi_batch_allowance_spaces_calls(self):
        conn = fake_database(article_rows(11))
        sleep = Mock()
        client = MagicMock()
        with patch('embed.register_vector'), patch('embed.embed_batch', side_effect=lambda client, texts: [[1.0] * 768 for _ in texts]):
            result = embed.embed_articles(conn, max_articles=11, max_requests=2, client_factory=lambda: client, sleep=sleep)
        self.assertEqual(result['embedded'], 11)
        self.assertEqual(result['requests'], 2)
        sleep.assert_called_once_with(20)

    def test_input_budget_stops_before_spending(self):
        result, _, _, batch = self.run_embedding(article_rows(2), max_input_chars=1)
        self.assertEqual(result['status'], 'limited')
        self.assertEqual(result['requests'], 0)
        self.assertEqual(result['input_chars'], 0)
        self.assertEqual(result['remaining_at_least'], 2)
        batch.assert_not_called()

    def test_oversized_title_preserves_old_representation_without_calling_model(self):
        rows = [(1, 'x' * 1000, 'b' * 2000)]
        result, _, factory, batch = self.run_embedding(rows)
        self.assertEqual(result['status'], 'failed')
        factory.assert_not_called()
        batch.assert_not_called()
        self.assertEqual(embed.build_embedding_text('Title', 'x' * 2000), 'Title\n\n' + 'x' * 1500)

    def test_first_api_failure_stops_later_batches_and_counts_the_attempt(self):
        for code in (429, 503, 504):
            conn = fake_database(article_rows(11))
            with self.subTest(code=code), patch('embed.register_vector'), patch('embed.embed_batch', side_effect=errors.APIError(code, {'error': {'code': code, 'message': 'private-api-key'}})) as batch:
                result = embed.embed_articles(conn, max_articles=11, max_requests=2, client_factory=MagicMock())
            self.assertEqual(result['requests'], 1)
            self.assertEqual(result['embedded'], 0)
            self.assertEqual(result['remaining_at_least'], 11)
            self.assertGreater(result['input_chars'], 0)
            self.assertEqual(result['status'], 'failed')
            self.assertNotIn('private-api-key', result['error'])
            batch.assert_called_once()
            conn.transaction.assert_not_called()

    def test_later_failure_keeps_earlier_batch_counts(self):
        conn = fake_database(article_rows(11))
        with patch('embed.register_vector'), patch('embed.embed_batch', side_effect=[[[1.0] * 768] * 10, TimeoutError('private-key')]):
            result = embed.embed_articles(conn, max_articles=11, max_requests=2, client_factory=MagicMock(), sleep=Mock())
        self.assertEqual((result['embedded'], result['requests'], result['remaining_at_least']), (10, 2, 1))
        self.assertEqual(result['status'], 'failed')
        self.assertNotIn('private-key', result['error'])

    def test_changed_source_aborts_batch_and_does_not_report_it_embedded(self):
        conn = fake_database(article_rows(1))
        conn.execute.return_value.fetchone.return_value = None
        with patch('embed.register_vector'), patch('embed.embed_batch', return_value=[[1.0] * 768]):
            result = embed.embed_articles(conn, client_factory=MagicMock())
        self.assertEqual(result['embedded'], 0)
        self.assertEqual(result['status'], 'failed')
        self.assertIsNotNone(conn.transaction.return_value.__exit__.call_args.args[0])

    def test_lost_lock_prevents_model_attempt(self):
        result, _, _, batch = self.run_embedding(article_rows(1), check_lock=Mock(side_effect=psycopg.OperationalError('secret DSN')))
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['requests'], 0)
        batch.assert_not_called()

    def test_sdk_retries_are_disabled_at_request_level(self):
        for code in (429, 503, 504):
            calls = []
            def handle(request, *, record_call=calls.append, code=code):
                record_call(request)
                return httpx.Response(code, json={'error': {'code': code, 'message': 'Test error'}})
            with self.subTest(code=code), genai.Client(api_key='test-key', vertexai=False, http_options=types.HttpOptions(
                client_args={'transport': httpx.MockTransport(handle)}, retry_options=types.HttpRetryOptions(attempts=5),
            )) as client:
                with self.assertRaises(errors.APIError):
                    embed.embed_batch(client, ['One', 'Two'])
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0].url.path.endswith(':batchEmbedContents'))
            self.assertEqual(len(json.loads(calls[0].content)['requests']), 2)

    def test_valid_sdk_batch_is_normalized_and_preserves_dimensions(self):
        def handle(_request):
            return httpx.Response(200, json={'embeddings': [{'values': [3.0, 4.0] + [0.0] * 766}]})
        with genai.Client(api_key='test-key', vertexai=False, http_options=types.HttpOptions(client_args={'transport': httpx.MockTransport(handle)})) as client:
            vectors = embed.embed_batch(client, ['Example'])
        self.assertEqual(len(vectors[0]), 768)
        self.assertAlmostEqual(math.hypot(*vectors[0]), 1)
        self.assertEqual(vectors[0][:2], [.6, .8])

    def test_malformed_embeddings_are_rejected(self):
        for embeddings in (None, [], [SimpleNamespace(values=None)], [SimpleNamespace(values=[1.0])],
                           [SimpleNamespace(values=[0.0] * 768)], [SimpleNamespace(values=[float('nan')] * 768)]):
            with self.subTest(embeddings=str(embeddings)[:30]):
                client = Mock()
                client.models.embed_content.return_value = SimpleNamespace(embeddings=embeddings)
                with self.assertRaises(ValueError):
                    embed.embed_batch(client, ['Example'])


class IngestionTests(unittest.TestCase):
    def run_ingestion(self, urls, statuses=None, existing=None, max_articles=10, body='Evidence ' * 100):
        calls = []
        entries = ''.join(f'<item><title>Test {index}</title><link>{url}</link></item>' for index, url in enumerate(urls))
        feed = f'<rss version="2.0"><channel><title>Test</title>{entries}</channel></rss>'
        def handle(request):
            calls.append(str(request.url))
            if str(request.url) == ingest.FEED_URL:
                return httpx.Response(200, text=feed)
            status = (statuses or {}).get(str(request.url), 200)
            return httpx.Response(status, text='<html>Source</html>')
        conn = Mock()
        def execute(query, params):
            value = (1,) if 'INSERT' in query or params[0] in (existing or set()) else None
            return Mock(fetchone=Mock(return_value=value))
        conn.execute.side_effect = execute
        with httpx.Client(transport=httpx.MockTransport(handle)) as client, patch('ingest.trafilatura.extract', return_value=body), patch('ingest.trafilatura.extract_metadata', return_value=None):
            result = ingest.ingest_articles(conn, client, max_articles=max_articles, sleep=Mock())
        return result, calls, conn

    def test_existing_duplicates_and_unsupported_urls_do_not_spend_download_allowance(self):
        urls = ['https://www.bbc.com/news/a', 'https://www.bbc.com/news/b?tracking=yes',
                'https://www.bbc.com/news/b', 'https://www.bbc.com/videos/c', 'https://elsewhere.test/d']
        result, calls, _ = self.run_ingestion(urls, existing={urls[0]})
        self.assertEqual(result['inserted'], 1)
        self.assertEqual(result['skipped'], 4)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], 'https://www.bbc.com/news/b')

    def test_failed_downloads_count_toward_cap(self):
        urls = [f'https://www.bbc.com/news/{index}' for index in range(4)]
        result, calls, _ = self.run_ingestion(urls, statuses={urls[0]: 404, urls[1]: 503}, max_articles=2)
        self.assertEqual(result['article_requests'], 2)
        self.assertEqual(result['failed'], 2)
        self.assertEqual(len(calls), 3)
        self.assertTrue(result['limited'])

    def test_quota_error_stops_without_downloading_later_articles(self):
        urls = [f'https://www.bbc.com/news/{index}' for index in range(3)]
        result, calls, _ = self.run_ingestion(urls, statuses={urls[1]: 429})
        self.assertEqual(result['inserted'], 1)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(len(calls), 3)

    def test_short_articles_are_not_inserted(self):
        result, _, conn = self.run_ingestion(['https://www.bbc.com/news/a'], body='Short')
        self.assertEqual(result['too_short'], 1)
        self.assertEqual(result['inserted'], 0)
        self.assertFalse(any('INSERT' in call.args[0] for call in conn.execute.call_args_list))

    def test_bad_feed_is_a_failure(self):
        client = Mock()
        client.get.return_value.content = b'<html>Unavailable</html>'
        conn = Mock()
        result = ingest.ingest_articles(conn, client)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['article_requests'], 0)
        conn.execute.assert_not_called()

    def test_body_cleaning_still_removes_callouts_and_footers(self):
        source = 'News\nGet in touch\nDo you have a story?\nEvidence\nMore evidence\nEnd\nRelated topics\nFooter'
        self.assertEqual(ingest.clean_body(source), 'News\nEvidence\nMore evidence\nEnd')


class RefreshRunnerTests(unittest.TestCase):
    def test_ingestion_failure_preserves_summary_and_skips_embedding(self):
        result = {'failed': 1, 'inserted': 2, 'limited': False}
        with patch('scheduled_refresh.job_database', return_value=nullcontext((Mock(), Mock()))), patch('scheduled_refresh.httpx.Client'), patch('scheduled_refresh.ingest.ingest_articles', return_value=result), patch('scheduled_refresh.embed.embed_articles') as embeddings:
            report = scheduled_refresh.run_refresh()
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['ingestion'], result)
        self.assertIsNone(report['embedding'])
        embeddings.assert_not_called()

    def test_order_and_budgets_are_shared_with_both_steps(self):
        events = []
        def ingest_step(*_args, **kwargs):
            events.append('ingest')
            self.assertEqual(kwargs['max_articles'], 3)
            return {'failed': 0, 'limited': False}
        def embed_step(*_args, **kwargs):
            events.append('embed')
            self.assertEqual((kwargs['max_articles'], kwargs['max_requests'], kwargs['max_input_chars']), (4, 1, 5000))
            return {'status': 'limited'}
        with patch('scheduled_refresh.job_database', return_value=nullcontext((Mock(), Mock()))), patch('scheduled_refresh.httpx.Client'), patch('scheduled_refresh.ingest.ingest_articles', side_effect=ingest_step), patch('scheduled_refresh.embed.embed_articles', side_effect=embed_step):
            report = scheduled_refresh.run_refresh(max_new_articles=3, max_articles=4, max_requests=1, max_input_chars=5000)
        self.assertEqual(events, ['ingest', 'embed'])
        self.assertEqual(report['status'], 'limited')

    def test_busy_job_does_not_open_http_or_model_clients(self):
        with patch('scheduled_refresh.job_database', side_effect=refresh_support.JobAlreadyRunning), patch('scheduled_refresh.httpx.Client') as http, patch('scheduled_refresh.embed.embed_articles') as embeddings:
            report = scheduled_refresh.run_refresh()
        self.assertEqual(report['status'], 'skipped')
        http.assert_not_called()
        embeddings.assert_not_called()

    def test_dry_run_does_not_open_database_or_write_reports(self):
        with patch('scheduled_refresh.run_refresh') as run, patch('scheduled_refresh.write_report') as save, patch('sys.stdout', new_callable=StringIO) as output:
            self.assertEqual(scheduled_refresh.main(['--dry-run']), 0)
        self.assertEqual(json.loads(output.getvalue())['automatic_retries'], 0)
        run.assert_not_called()
        save.assert_not_called()

    def test_bad_limits_fail_before_work(self):
        for field in ('--max-new-articles', '--max-articles', '--max-requests', '--max-input-chars'):
            with self.subTest(field=field), patch('scheduled_refresh.run_refresh') as run, patch('sys.stderr', new_callable=StringIO), self.assertRaises(SystemExit):
                scheduled_refresh.main([field, '0'])
            run.assert_not_called()

    def test_safe_errors_exclude_secrets(self):
        for exc in (ValueError('secret DSN'), psycopg.OperationalError('secret DSN'), TimeoutError('secret DSN')):
            self.assertNotIn('secret DSN', refresh_support.safe_error(exc))

    def test_reports_are_atomic_and_busy_runs_do_not_replace_latest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            report = {'status': 'complete', 'embedding': {'requests': 1}}
            scheduled_refresh.write_report(report, path)
            scheduled_refresh.write_report({'status': 'skipped'}, path)
            self.assertEqual(json.loads((path / 'latest.json').read_text()), report)
            self.assertEqual(len((path / 'refresh.log').read_text().splitlines()), 2)
            self.assertEqual(set(item.name for item in path.iterdir()), {'latest.json', 'refresh.log', '.log.lock'})

    def test_busy_database_lock_never_opens_work_connection(self):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.return_value = (False,)
        with patch('refresh_support.load_dotenv'), patch.dict('os.environ', DATABASE_URL='test'), patch('refresh_support.connect_database', return_value=conn) as connect:
            with self.assertRaises(refresh_support.JobAlreadyRunning):
                with refresh_support.job_database():
                    self.fail('Should not acquire lock')
        connect.assert_called_once()
        self.assertEqual(conn.execute.call_args.args[1], (refresh_support.LOCK_NAMESPACE, refresh_support.LOCK_ID))
        conn.transaction.return_value.__exit__.assert_called_once()


if __name__ == '__main__':
    unittest.main()
