from datetime import date
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('collect', Path(__file__).parents[1] / 'scripts' / 'collect.py')
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)

class CollectorTests(unittest.TestCase):
    def fixture(self):
        return c.demo('tester', 2025, '2025-12-31')

    def test_public_never_leaks_private_repository(self):
        result = c.normalize(self.fixture(), 'tester', 2025, '2025-12-31')
        self.assertEqual(result['metrics']['commits'], 423)
        self.assertTrue(all(not r['private'] for r in result['repositories']))
        self.assertNotIn('mission-control', str(result))
        self.assertEqual(result['monthly'], {})

    def test_private_scope(self):
        result = c.normalize(self.fixture(), 'tester', 2025, '2025-12-31', scope='private')
        self.assertEqual(result['metrics']['commits'], 361)
        self.assertEqual(len(result['repositories']), 1)

    def test_exclude_wins_and_globs_case_insensitive(self):
        result = c.normalize(self.fixture(), 'tester', 2025, '2025-12-31', scope='all', include=['EXAMPLE/*'], exclude=['*/orbit*'], exclude_org=['unrelated'])
        self.assertEqual(result['metrics']['commits'], 645)
        self.assertEqual(result['monthly'], {})

    def test_org_filter_and_forks(self):
        raw = self.fixture()
        raw['data']['user']['contributionsCollection'][c.CATEGORIES['commits']][0]['repository']['isFork'] = True
        result = c.normalize(raw, 'tester', 2025, '2025-12-31', include_org=['example'], exclude_forks=True, categories={'commits'})
        self.assertEqual(result['metrics'], {'commits': 139})

    def test_repository_only_excludes_metric_counts(self):
        result = c.normalize(self.fixture(), 'tester', 2025, '2025-12-31', categories={'repositories'})
        self.assertEqual(result['metrics'], {})
        self.assertEqual(len(result['repositories']), 2)
        self.assertTrue(all(r['commits'] == 0 for r in result['repositories']))

    def test_filtered_restricted_counts_are_not_exported(self):
        raw = self.fixture()
        raw['data']['user']['contributionsCollection']['restrictedContributionsCount'] = 987654
        result = c.normalize(raw, 'tester', 2025, '2025-12-31', scope='all', exclude=['*/orbit*'])
        self.assertNotIn('987654', str(result))
        self.assertTrue(result['coverage']['restricted_details_missing'])
        self.assertTrue(result['coverage']['filtered'])
        self.assertFalse(result['coverage']['calendar_included'])
        self.assertIn('repositories', result['categories'])

    def test_public_coverage_does_not_disclose_restricted_activity(self):
        raw = self.fixture()
        raw['data']['user']['contributionsCollection']['restrictedContributionsCount'] = 987654
        result = c.normalize(raw, 'tester', 2025, '2025-12-31')
        self.assertFalse(result['coverage']['restricted_details_missing'])
        self.assertNotIn('987654', str(result))

    def test_demo_without_username_and_default_categories(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'demo.json'
            c.main(['--demo', '--year', '2025', '--output', str(path)])
            result = json.loads(path.read_text())
            self.assertEqual(result['username'], 'octocat')
            self.assertTrue(result['demo'])
            self.assertIn('repositories', result['categories'])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_default_period_is_2026_and_future_end_clamps(self):
        from datetime import date
        start, end, actual = c.resolve_period(today=date(2027, 4, 1))
        self.assertEqual((str(start), str(end), str(actual)), ('2026-01-01', '2026-12-31', '2026-12-31'))
        start, end, actual = c.resolve_period(from_date='2025-10-01', to_date='2027-01-01', today=date(2026, 11, 12))
        self.assertEqual(str(actual), '2026-11-12')
        self.assertEqual(str(end), '2027-01-01')

    def test_invalid_date_periods_fail(self):
        for kwargs in [dict(from_date='2025-01-01'), dict(to_date='2025-01-01'), dict(from_date='2025-12-31', to_date='2025-01-01'), dict(year=2025, from_date='2025-01-01', to_date='2025-02-01'), dict(as_of='2025-01-02', from_date='2025-01-01', to_date='2025-02-01'), dict(from_date='9999-01-01', to_date='9999-12-31')]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                c.resolve_period(**kwargs)

    def _window_collection(self, commits, *, month=None, day_count=0, restricted=0, extra_repos=0, languages=None, topics=None):
        c_data = {field: [] for field in c.CATEGORIES.values()}
        c_data['restrictedContributionsCount'] = restricted
        c_data['contributionCalendar'] = (
            {'weeks': [{'contributionDays': [{'date': f'{month}-02', 'contributionCount': day_count}]}]}
            if month else {'weeks': []}
        )
        repo = {'nameWithOwner': 'example/constellation', 'isPrivate': False, 'isFork': False}
        if languages is not None:
            repo['languages'] = {'nodes': [{'name': name} for name in languages]}
        if topics is not None:
            repo['repositoryTopics'] = {'nodes': [{'topic': {'name': name}} for name in topics]}
        c_data[c.CATEGORIES['commits']].append({'repository': repo, 'contributions': {'totalCount': commits}})
        for idx in range(extra_repos):
            extra_repo = {'nameWithOwner': f'example/repo-{idx:03d}', 'isPrivate': False, 'isFork': False}
            if languages is not None:
                extra_repo['languages'] = {'nodes': []}
            if topics is not None:
                extra_repo['repositoryTopics'] = {'nodes': []}
            c_data[c.CATEGORIES['commits']].append({
                'repository': extra_repo,
                'contributions': {'totalCount': 1},
            })
        return c_data

    def _batched_reply(self, collections):
        user = {f'y{i}': data for i, data in enumerate(collections)}
        return subprocess.CompletedProcess([], 0, json.dumps({'data': {'user': user}}), '')

    def _single_reply(self, collection):
        return subprocess.CompletedProcess([], 0, json.dumps({'data': {'user': {'contributionsCollection': collection}}}), '')

    def _command_var(self, command, key):
        prefix = f'{key}='
        return next(arg[len(prefix):] for arg in command if arg.startswith(prefix))

    def test_cross_year_collection_windows_and_merge(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'range.json'
            col = self.fixture()['data']['user']['contributionsCollection']
            with patch.object(c.subprocess, 'run', return_value=self._batched_reply([col, col])) as run:
                c.main(['--username', 'tester', '--from', '2024-12-30', '--to', '2025-01-02', '--output', str(path)])
            self.assertEqual(run.call_count, 1)
            command = run.call_args.args[0]
            query = self._command_var(command, 'query')
            self.assertIn('y0: contributionsCollection(from:$from0,to:$to0)', query)
            self.assertIn('y1: contributionsCollection(from:$from1,to:$to1)', query)
            self.assertEqual(self._command_var(command, 'from0'), '2024-12-30T00:00:00Z')
            self.assertEqual(self._command_var(command, 'to0'), '2024-12-31T23:59:59Z')
            self.assertEqual(self._command_var(command, 'from1'), '2025-01-01T00:00:00Z')
            self.assertEqual(self._command_var(command, 'to1'), '2025-01-02T23:59:59Z')
            result = json.loads(path.read_text())
            self.assertEqual(result['metrics']['commits'], 846)
            self.assertEqual(len(result['repositories']), 2)
            self.assertEqual(result['period'], dict(start='2024-12-30', end='2025-01-02', actual_end='2025-01-02', label='2024–2025'))

    def test_single_year_uses_existing_single_window_query(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'single.json'
            col = self._window_collection(42)
            with patch.object(c.subprocess, 'run', return_value=self._single_reply(col)) as run:
                c.main(['--username', 'tester', '--year', '2025', '--output', str(path)])
            self.assertEqual(run.call_count, 1)
            command = run.call_args.args[0]
            query = self._command_var(command, 'query')
            self.assertIn('query($login:String!,$from:DateTime!,$to:DateTime!)', query)
            self.assertNotIn('y0:', query)
            self.assertEqual(self._command_var(command, 'from'), '2025-01-01T00:00:00Z')
            self.assertEqual(self._command_var(command, 'to'), '2025-12-31T23:59:59Z')
            self.assertEqual(json.loads(path.read_text())['metrics']['commits'], 42)

    def test_batch_chunk_counts_default_and_include_context(self):
        windows = list(c.year_windows(date(2017, 1, 1), date(2025, 12, 31)))
        self.assertEqual(len(windows), 9)

        default_sizes = []
        def fake_default(command, capture_output=True, text=True):
            query = self._command_var(command, 'query')
            count = query.count('contributionsCollection(')
            default_sizes.append(count)
            return self._batched_reply([self._window_collection(1) for _ in range(count)])

        with patch.object(c.subprocess, 'run', side_effect=fake_default):
            default_raws = c.collect_windows('tester', windows, include_context=False)
        self.assertEqual(len(default_raws), 9)
        self.assertEqual(default_sizes, [3, 3, 3])

        context_sizes = []
        def fake_context(command, capture_output=True, text=True):
            query = self._command_var(command, 'query')
            count = query.count('contributionsCollection(')
            context_sizes.append(count)
            self.assertIn('languages(first:5)', query)
            self.assertIn('repositoryTopics(first:10)', query)
            if count == 1:
                return self._single_reply(self._window_collection(1, languages=[], topics=[]))
            return self._batched_reply([self._window_collection(1, languages=[], topics=[]) for _ in range(count)])

        with patch.object(c.subprocess, 'run', side_effect=fake_context):
            context_raws = c.collect_windows('tester', windows, include_context=True)
        self.assertEqual(len(context_raws), 9)
        self.assertEqual(context_sizes, [2, 2, 2, 2, 1])

    def test_missing_alias_and_partial_errors_rejected(self):
        windows = list(c.year_windows(date(2023, 1, 1), date(2025, 12, 31)))
        col = self._window_collection(10)
        bad_payloads = [
            json.dumps({'data': {'user': {'y0': col, 'y1': col}}}),
            json.dumps({'data': {'user': {'y0': col, 'y1': None, 'y2': col}}}),
            json.dumps({'data': {'user': {'y0': col, 'y1': 'invalid', 'y2': col}}}),
            json.dumps({'data': {'user': {'y0': col, 'y1': col, 'y2': col}}, 'errors': [{'type': 'INTERNAL', 'message': 'partial failure'}]}),
            json.dumps({'data': {'user': {'y0': col, 'y1': col, 'y2': col}}, 'errors': {}}),
            json.dumps({'data': {'user': {'y0': col, 'y1': col, 'y2': col}}, 'errors': ''}),
            json.dumps({'data': {'user': {'y0': col, 'y1': col, 'y2': col}}, 'errors': 0}),
            json.dumps({'data': {'user': {'y0': col, 'y1': col, 'y2': col}}, 'errors': False}),
            json.dumps({'data': {'user': {'y0': col, 'y1': col, 'y2': col}}, 'errors': 'boom'}),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload[:80]):
                with patch.object(c.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, payload, '')) as run:
                    with self.assertRaises(ValueError):
                        c.collect_windows('tester', windows)
                self.assertEqual(run.call_count, 1)

    def test_malformed_errors_dict_with_empty_collections_preserves_force_output(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'report.json'
            path.write_text('{"preserved": true}\n', encoding='utf-8')
            payload = json.dumps({'data': {'user': {'y0': {}, 'y1': {}}}, 'errors': {}})
            with patch.object(c.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, payload, '')) as run:
                with self.assertRaises(SystemExit) as exc:
                    c.main(['--username', 'tester', '--from', '2024-01-01', '--to', '2025-12-31', '--force', '--output', str(path)])
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(path.read_text(encoding='utf-8'), '{"preserved": true}\n')

    def test_errors_null_with_valid_data_fails_closed_and_preserves_force_output(self):
        col = self._window_collection(10)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'report.json'
            path.write_text('{"preserved": true}\n', encoding='utf-8')
            batched_payload = json.dumps({'data': {'user': {'y0': col, 'y1': col, 'y2': col}}, 'errors': None})
            with patch.object(c.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, batched_payload, '')) as run:
                with self.assertRaises(SystemExit) as exc:
                    c.main(['--username', 'tester', '--from', '2023-01-01', '--to', '2025-12-31', '--force', '--output', str(path)])
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(path.read_text(encoding='utf-8'), '{"preserved": true}\n')

            single_payload = json.dumps({'data': {'user': {'contributionsCollection': col}}, 'errors': None})
            with patch.object(c.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, single_payload, '')) as run:
                with self.assertRaises(SystemExit) as exc:
                    c.main(['--username', 'tester', '--year', '2025', '--force', '--output', str(path)])
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(path.read_text(encoding='utf-8'), '{"preserved": true}\n')

    def test_limit_error_with_400_in_partial_data_still_splits(self):
        windows = list(c.year_windows(date(2023, 1, 1), date(2025, 12, 31)))
        by_start = {
            '2023-01-01T00:00:00Z': self._window_collection(11),
            '2024-01-01T00:00:00Z': self._window_collection(22),
            '2025-01-01T00:00:00Z': self._window_collection(33),
        }
        partial = self._window_collection(400, month='2023-01', day_count=400)
        limit_payload = json.dumps({
            'data': {'user': {'y0': partial}},
            'errors': [{'type': 'MAX_NODE_LIMIT_EXCEEDED', 'message': 'This query requests up to 600000 possible nodes which exceeds the maximum limit of 500000.'}],
        })
        for returncode in (1, 0):
            with self.subTest(returncode=returncode):
                seen_counts = []

                def fake_run(command, capture_output=True, text=True):
                    query = self._command_var(command, 'query')
                    count = query.count('contributionsCollection(')
                    seen_counts.append(count)
                    if count == 3:
                        return subprocess.CompletedProcess([], returncode, limit_payload, '')
                    if count == 2:
                        return self._batched_reply([by_start[self._command_var(command, f'from{i}')] for i in range(count)])
                    return self._single_reply(by_start[self._command_var(command, 'from')])

                with patch.object(c.subprocess, 'run', side_effect=fake_run):
                    raws = c.collect_windows('tester', windows)
                self.assertEqual(seen_counts, [3, 1, 2])
                counts = [r['data']['user']['contributionsCollection'][c.CATEGORIES['commits']][0]['contributions']['totalCount'] for r in raws]
                self.assertEqual(counts, [11, 22, 33])

    def test_include_context_missing_or_invalid_fields_fail_closed(self):
        valid = self._window_collection(10, languages=['Python'], topics=['cli'])
        missing_languages = self._window_collection(10, topics=['cli'])
        missing_topics = self._window_collection(10, languages=['Python'])
        bad_languages_nodes = self._window_collection(10, languages=['Python'], topics=['cli'])
        bad_languages_nodes[c.CATEGORIES['commits']][0]['repository']['languages'] = {'nodes': [None]}
        bad_topics_nodes = self._window_collection(10, languages=['Python'], topics=['cli'])
        bad_topics_nodes[c.CATEGORIES['commits']][0]['repository']['repositoryTopics'] = {'nodes': [{'topic': None}]}
        bad_cases = [
            ('missing_languages', missing_languages),
            ('missing_topics', missing_topics),
            ('bad_languages_nodes', bad_languages_nodes),
            ('bad_topics_nodes', bad_topics_nodes),
        ]
        batched_windows = list(c.year_windows(date(2024, 1, 1), date(2025, 12, 31)))
        single_window = list(c.year_windows(date(2025, 1, 1), date(2025, 12, 31)))
        for name, bad in bad_cases:
            with self.subTest(path='batched', case=name):
                with patch.object(c.subprocess, 'run', return_value=self._batched_reply([valid, bad])) as run:
                    with self.assertRaises(ValueError):
                        c.collect_windows('tester', batched_windows, include_context=True)
                self.assertEqual(run.call_count, 1)
            with self.subTest(path='single', case=name):
                with patch.object(c.subprocess, 'run', return_value=self._single_reply(bad)) as run:
                    with self.assertRaises(ValueError):
                        c.collect_windows('tester', single_window, include_context=True)
                self.assertEqual(run.call_count, 1)

    def test_incomplete_collections_fail_closed(self):
        windows = list(c.year_windows(date(2024, 1, 1), date(2025, 12, 31)))
        col = self._window_collection(10)
        missing_calendar = dict(col)
        del missing_calendar['contributionCalendar']
        missing_weeks = dict(col, contributionCalendar={})
        missing_restricted = dict(col)
        del missing_restricted['restrictedContributionsCount']
        bool_restricted = dict(col, restrictedContributionsCount=True)
        missing_category = dict(col)
        del missing_category[c.CATEGORIES['reviews']]
        missing_fork = dict(col)
        missing_fork[c.CATEGORIES['commits']] = [{'repository': {'nameWithOwner': 'example/a', 'isPrivate': False}, 'contributions': {'totalCount': 1}}]
        batched_cases = [
            ('empty_collections_no_errors', json.dumps({'data': {'user': {'y0': {}, 'y1': {}}}})),
            ('missing_calendar', json.dumps({'data': {'user': {'y0': col, 'y1': missing_calendar}}})),
            ('missing_weeks', json.dumps({'data': {'user': {'y0': col, 'y1': missing_weeks}}})),
            ('missing_restricted', json.dumps({'data': {'user': {'y0': col, 'y1': missing_restricted}}})),
            ('bool_restricted', json.dumps({'data': {'user': {'y0': col, 'y1': bool_restricted}}})),
            ('missing_category', json.dumps({'data': {'user': {'y0': col, 'y1': missing_category}}})),
            ('missing_is_fork', json.dumps({'data': {'user': {'y0': col, 'y1': missing_fork}}})),
        ]
        for name, payload in batched_cases:
            with self.subTest(case=name):
                with patch.object(c.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, payload, '')) as run:
                    with self.assertRaises(ValueError):
                        c.collect_windows('tester', windows)
                self.assertEqual(run.call_count, 1)

        single_window = list(c.year_windows(date(2025, 1, 1), date(2025, 12, 31)))
        for name, bad in [('empty', {}), ('missing_calendar', missing_calendar), ('missing_category', missing_category)]:
            with self.subTest(single=name):
                with patch.object(c.subprocess, 'run', return_value=self._single_reply(bad)) as run:
                    with self.assertRaises(ValueError):
                        c.collect_windows('tester', single_window)
                self.assertEqual(run.call_count, 1)

    def test_resource_limit_splits_recursively_to_single_year_and_discards_partial_data(self):
        windows = list(c.year_windows(date(2023, 1, 1), date(2025, 12, 31)))
        by_start = {
            '2023-01-01T00:00:00Z': self._window_collection(101),
            '2024-01-01T00:00:00Z': self._window_collection(202),
            '2025-01-01T00:00:00Z': self._window_collection(303),
        }
        seen_counts = []

        def fake_run(command, capture_output=True, text=True):
            query = self._command_var(command, 'query')
            count = query.count('contributionsCollection(')
            seen_counts.append(count)
            if count == 3:
                return subprocess.CompletedProcess([], 0, json.dumps({
                    'data': {'user': {'y0': self._window_collection(99999)}},
                    'errors': [{'type': 'MAX_NODE_LIMIT_EXCEEDED', 'message': 'This query requests up to 600000 possible nodes which exceeds the maximum limit of 500000.'}],
                }), '')
            if count == 2:
                return subprocess.CompletedProcess([], 1, '', 'gh: HTTP 504: Gateway Timeout')
            start = self._command_var(command, 'from')
            return self._single_reply(by_start[start])

        with patch.object(c.subprocess, 'run', side_effect=fake_run):
            raws = c.collect_windows('tester', windows)
        self.assertEqual(seen_counts, [3, 1, 2, 1, 1])
        counts = [r['data']['user']['contributionsCollection'][c.CATEGORIES['commits']][0]['contributions']['totalCount'] for r in raws]
        self.assertEqual(counts, [101, 202, 303])

    def test_nonzero_non_json_or_non_dict_stdout_with_504_fails_closed(self):
        windows = list(c.year_windows(date(2023, 1, 1), date(2025, 12, 31)))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'report.json'
            path.write_text('{"preserved": true}\n', encoding='utf-8')
            reply = subprocess.CompletedProcess([], 1, 'not-json', 'gh: HTTP 504: Gateway Timeout')
            with patch.object(c.subprocess, 'run', return_value=reply) as run:
                with self.assertRaises(SystemExit) as exc:
                    c.main(['--username', 'tester', '--from', '2023-01-01', '--to', '2025-12-31', '--force', '--output', str(path)])
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(path.read_text(encoding='utf-8'), '{"preserved": true}\n')

        reply_non_dict = subprocess.CompletedProcess([], 1, '[]', 'gh: HTTP 504: Gateway Timeout')
        with patch.object(c.subprocess, 'run', return_value=reply_non_dict) as run:
            with self.assertRaises(ValueError):
                c.collect_windows('tester', windows)
        self.assertEqual(run.call_count, 1)

    def test_nonzero_whitespace_stdout_with_504_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'report.json'
            path.write_text('{"preserved": true}\n', encoding='utf-8')
            reply = subprocess.CompletedProcess([], 1, '\n', 'gh: HTTP 504: Gateway Timeout')
            with patch.object(c.subprocess, 'run', return_value=reply) as run:
                with self.assertRaises(SystemExit) as exc:
                    c.main(['--username', 'tester', '--from', '2023-01-01', '--to', '2025-12-31', '--force', '--output', str(path)])
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(path.read_text(encoding='utf-8'), '{"preserved": true}\n')

    def test_empty_stdout_with_504_still_splits_and_succeeds(self):
        windows = list(c.year_windows(date(2024, 1, 1), date(2025, 12, 31)))
        by_start = {
            '2024-01-01T00:00:00Z': self._window_collection(24),
            '2025-01-01T00:00:00Z': self._window_collection(25),
        }
        seen_counts = []

        def fake_run(command, capture_output=True, text=True):
            query = self._command_var(command, 'query')
            count = query.count('contributionsCollection(')
            seen_counts.append(count)
            if count == 2:
                return subprocess.CompletedProcess([], 1, '', 'gh: HTTP 504: Gateway Timeout')
            return self._single_reply(by_start[self._command_var(command, 'from')])

        with patch.object(c.subprocess, 'run', side_effect=fake_run):
            raws = c.collect_windows('tester', windows)
        self.assertEqual(seen_counts, [2, 1, 1])
        counts = [r['data']['user']['contributionsCollection'][c.CATEGORIES['commits']][0]['contributions']['totalCount'] for r in raws]
        self.assertEqual(counts, [24, 25])

    def test_non_splittable_errors_fail_closed_without_splitting(self):
        windows = list(c.year_windows(date(2023, 1, 1), date(2025, 12, 31)))
        cases = [
            ('auth_401', subprocess.CompletedProcess([], 1, '', 'gh: HTTP 401: Bad credentials')),
            ('forbidden_403', subprocess.CompletedProcess([], 1, '', 'gh: HTTP 403: Forbidden')),
            ('rate_limit_stderr', subprocess.CompletedProcess([], 1, '', 'gh: API rate limit exceeded')),
            ('rate_limit_429', subprocess.CompletedProcess([], 1, '', 'gh: HTTP 429: Too Many Requests')),
            ('rate_limit_graphql', subprocess.CompletedProcess([], 0, json.dumps({'data': None, 'errors': [{'type': 'RATE_LIMITED', 'message': 'API rate limit exceeded'}]}), '')),
            ('mixed_limit_and_rate', subprocess.CompletedProcess([], 0, json.dumps({'errors': [{'type': 'RESOURCE_LIMITS_EXCEEDED', 'message': 'Resource limits exceeded'}, {'type': 'RATE_LIMITED', 'message': 'API rate limit exceeded'}]}), '')),
            ('unknown_user_null', subprocess.CompletedProcess([], 0, json.dumps({'data': {'user': None}}), '')),
            ('unknown_user_error', subprocess.CompletedProcess([], 0, json.dumps({'data': None, 'errors': [{'type': 'NOT_FOUND', 'message': "Could not resolve to a User with the login of 'nope'."}]}), '')),
            ('malformed_json', subprocess.CompletedProcess([], 0, '{not valid json', '')),
            ('non_dict_json', subprocess.CompletedProcess([], 0, '[]', '')),
            ('missing_data', subprocess.CompletedProcess([], 0, json.dumps({'data': None}), '')),
            ('stderr_403_stdout_limit', subprocess.CompletedProcess([], 1, json.dumps({'errors': [{'type': 'RESOURCE_LIMITS_EXCEEDED', 'message': 'Resource limits exceeded'}]}), 'gh: HTTP 403')),
            ('http_400_malformed_stdout_timeout', subprocess.CompletedProcess([], 1, '{not json timeout', 'gh: HTTP 400: Bad Request')),
            ('http_404_not_found', subprocess.CompletedProcess([], 1, '', 'gh: HTTP 404: Not Found')),
            ('http_422_unprocessable', subprocess.CompletedProcess([], 1, '', 'gh: HTTP 422: Unprocessable Entity')),
            ('connection_reset_port_504', subprocess.CompletedProcess([], 1, '', 'connection reset by peer on 127.0.0.1:504')),
            ('dns_error_with_timeout', subprocess.CompletedProcess([], 1, '', 'Post https://api.github.com/graphql: dial tcp: lookup api.github.com: no such host timeout')),
            ('tls_error_with_timeout', subprocess.CompletedProcess([], 1, '', 'tls: handshake timeout')),
            ('connection_refused_port_504', subprocess.CompletedProcess([], 1, '', 'dial tcp 127.0.0.1:504: connect: connection refused')),
            ('malformed_stdout_timeout_empty_stderr', subprocess.CompletedProcess([], 1, '{corrupt timeout 504 Gateway Timeout', '')),
            ('nonzero_malformed_errors_dict_with_504', subprocess.CompletedProcess([], 1, json.dumps({'errors': {}}), 'gh: HTTP 504: Gateway Timeout')),
            ('non_splittable_type_with_timeout_msg', subprocess.CompletedProcess([], 0, json.dumps({'errors': [{'type': 'INTERNAL', 'message': 'timeout'}]}), '')),
        ]
        for name, reply in cases:
            with self.subTest(case=name):
                with patch.object(c.subprocess, 'run', return_value=reply) as run:
                    with self.assertRaises(ValueError):
                        c.collect_windows('tester', windows)
                self.assertEqual(run.call_count, 1)

    def test_late_chunk_failure_preserves_existing_force_output(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'report.json'
            path.write_text('{"preserved": true}\n', encoding='utf-8')
            calls = []

            def fake_run(command, capture_output=True, text=True):
                calls.append(command)
                if len(calls) == 1:
                    return self._batched_reply([self._window_collection(10) for _ in range(3)])
                return subprocess.CompletedProcess([], 1, '', 'gh: API rate limit exceeded')

            with patch.object(c.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(SystemExit) as exc:
                    c.main(['--username', 'tester', '--from', '2020-01-01', '--to', '2025-12-31', '--force', '--output', str(path)])
            self.assertEqual(exc.exception.code, 1)
            self.assertEqual(len(calls), 2)
            self.assertEqual(path.read_text(encoding='utf-8'), '{"preserved": true}\n')

    def test_batched_output_byte_identical_to_sequential_and_renders_in_node(self):
        per_year = {
            2021: self._window_collection(10, month='2021-03', day_count=12, restricted=2, languages=['Python'], topics=['cli']),
            2022: self._window_collection(20, month='2022-06', day_count=25, extra_repos=99, languages=['TypeScript'], topics=['sdk']),
            2023: self._window_collection(30, month='2023-09', day_count=31, restricted=0, languages=['Python'], topics=['analytics']),
            2024: self._window_collection(40, month='2024-11', day_count=44, restricted=1, languages=['Rust'], topics=['cli']),
            2025: self._window_collection(50, month='2025-02', day_count=55, restricted=0, languages=['Go'], topics=['api']),
        }
        windows = list(c.year_windows(date(2021, 1, 1), date(2025, 12, 31)))
        seq_parts = [
            c.normalize({'data': {'user': {'contributionsCollection': per_year[w_start.year]}}}, 'tester', w_start.year, str(w_end), 'all', categories=set((*c.CATEGORIES, 'repositories')), start_date=str(w_start), include_context=True)
            for w_start, w_end in windows
        ]
        expected_json = json.dumps(c.merge_period(seq_parts, date(2021, 1, 1), date(2026, 6, 30), date(2025, 12, 31)), indent=2) + '\n'

        def fake_run(command, capture_output=True, text=True):
            query = self._command_var(command, 'query')
            count = query.count('contributionsCollection(')
            if count == 1:
                year = int(self._command_var(command, 'from')[:4])
                return self._single_reply(per_year[year])
            cols = [per_year[int(self._command_var(command, f'from{i}')[:4])] for i in range(count)]
            return self._batched_reply(cols)

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'batched.json'
            seq_path = Path(d) / 'sequential.json'
            real_resolve = c.resolve_period
            with patch.object(c, 'resolve_period', side_effect=lambda *args, **kwargs: real_resolve(*args, today=date(2025, 12, 31), **kwargs)):
                with patch.object(c.subprocess, 'run', side_effect=fake_run) as run:
                    c.main(['--username', 'tester', '--from', '2021-01-01', '--to', '2026-06-30', '--scope', 'all', '--include-context', '--output', str(path)])
                with patch.object(c, 'BATCH_SIZE', 1), patch.object(c, 'CONTEXT_BATCH_SIZE', 1):
                    with patch.object(c.subprocess, 'run', side_effect=fake_run) as seq_run:
                        c.main(['--username', 'tester', '--from', '2021-01-01', '--to', '2026-06-30', '--scope', 'all', '--include-context', '--output', str(seq_path)])
            self.assertEqual(run.call_count, 3)
            self.assertEqual(seq_run.call_count, 5)
            actual_json = path.read_text(encoding='utf-8')
            seq_json = seq_path.read_text(encoding='utf-8')
            self.assertEqual(actual_json, expected_json)
            self.assertEqual(actual_json, seq_json)
            parsed = json.loads(actual_json)
            self.assertTrue(parsed['coverage']['repository_limit_reached'])
            self.assertTrue(parsed['coverage']['restricted_details_missing'])
            self.assertTrue(parsed['coverage']['calendar_included'])
            self.assertEqual(parsed['period']['actual_end'], '2025-12-31')
            self.assertIn('Requested period extends beyond today; activity stops at the actual_end date.', parsed['notes'])
            self.assertIn('Range collected in disjoint calendar-year windows; repository limits apply separately to each window.', parsed['notes'])

            render_mjs = Path(__file__).parents[1] / 'scripts' / 'render.mjs'
            if shutil.which('node') and (Path(__file__).parents[1] / 'node_modules' / 'simple-icons').exists():
                script = (
                    f"import fs from 'node:fs'; import assert from 'node:assert/strict';"
                    f"import {{sanitize, buildHtml}} from {json.dumps(render_mjs.as_uri())};"
                    f"const batched = JSON.parse(fs.readFileSync({json.dumps(str(path))}, 'utf8'));"
                    f"const sequential = JSON.parse(fs.readFileSync({json.dumps(str(seq_path))}, 'utf8'));"
                    f"const batchedHtml = buildHtml(sanitize(batched));"
                    f"const sequentialHtml = buildHtml(sanitize(sequential));"
                    f"assert.strictEqual(batchedHtml, sequentialHtml);"
                    f"assert.ok(batchedHtml.includes('2021–2026'));"
                    f"assert.ok(batchedHtml.includes('truncated'));"
                    f"assert.ok(batchedHtml.includes('restricted by GitHub'));"
                    f"assert.ok(batchedHtml.includes('2025-12-31'));"
                )
                proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_api_query_uses_inclusive_custom_window(self):
        import json
        reply = subprocess.CompletedProcess([], 0, json.dumps(self.fixture()), '')
        with patch.object(c.subprocess, 'run', return_value=reply) as run:
            c.query_github('tester', 2024, '2024-12-31', '2024-12-30')
        command = run.call_args.args[0]
        self.assertIn('from=2024-12-30T00:00:00Z', command)
        self.assertIn('to=2024-12-31T23:59:59Z', command)

    def test_context_is_opt_in_and_stays_selected(self):
        raw = self.fixture()
        row = raw['data']['user']['contributionsCollection'][c.CATEGORIES['commits']][0]
        row['repository']['languages'] = {'nodes': [{'name': 'TypeScript'}]}
        row['repository']['repositoryTopics'] = {'nodes': [{'topic': {'name': 'sdk'}}]}
        absent = c.normalize(raw, 'tester', 2025, '2025-12-31')
        included = c.normalize(raw, 'tester', 2025, '2025-12-31', include_context=True)
        self.assertNotIn('languages', absent['repositories'][0])
        repo = next(repo for repo in included['repositories'] if repo['name'] == 'example/constellation')
        self.assertEqual(repo['languages'], ['TypeScript'])
        self.assertEqual(repo['topics'], ['sdk'])

    def test_api_errors_fail_closed(self):
        with patch.object(c.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"errors":[{"message":"bad"}]}', '')):
            with self.assertRaises(ValueError):
                c.query_github('tester', 2025, '2025-12-31')

    def test_output_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'report.json'
            path.write_text('preserve')
            with self.assertRaises(SystemExit):
                c.main(['--username', 'tester', '--year', '2025', '--demo', '--output', str(path)])
            self.assertEqual(path.read_text(), 'preserve')

if __name__ == '__main__':
    unittest.main()
