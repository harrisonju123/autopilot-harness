import json
from pathlib import Path
import sys
from unittest.mock import patch

from .case import SupervisorCase, runner


class DocsOnlyTests(SupervisorCase):
    def docs_candidate(self, code=False):
        git, base, job = self.candidate_repo()
        if not code:
            (self.work / 'src/value.py').unlink()
        paths = ['docs/diagnoses/report.md', 'README.md', 'packages/one/docs/evidence.json', 'packages/one/NOTES.md']
        for path in paths:
            file = self.work / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('Evidence\n')
        raw = json.loads(self.config.read_text())
        raw.update(project='autopilot', game_check=None, checks=[[sys.executable, '-c', 'print("full check")']])
        self.config.write_text(json.dumps(raw))
        self.sup.cfg = runner.Config(self.config)
        self.sup.upd('T1', owned_paths=['docs/', 'README.md', 'packages/'] + (['src/'] if code else []))
        return git, base, job, sorted(paths)

    def test_defaults_keep_existing_projects_opt_in_and_validate_patterns(self):
        raw = json.loads(self.config.read_text())
        for project, expected in (('autopilot', ['docs/', '*.md']), ('game-project', []), ('unit', [])):
            raw['project'] = project
            self.assertEqual(runner.Config(self.config, json.dumps(raw).encode()).docs_only_paths, expected)
        for patterns in ([], ['docs/diagnoses/', 'notes/*.md']):
            raw['docs_only_paths'] = patterns
            self.assertEqual(runner.Config(self.config, json.dumps(raw).encode()).docs_only_paths, patterns)
        for invalid in (None, '*.md', [''], [4], ['/docs/'], ['../docs/'], ['docs//safe/']):
            raw['docs_only_paths'] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(runner.SupervisorError):
                runner.Config(self.config, json.dumps(raw).encode())

    def test_docs_candidate_validates_and_integrates_without_check_jobs_even_when_slots_are_full(self):
        git, base, job, paths = self.docs_candidate()
        with patch.object(self.sup, 'spawn_check') as spawn, \
                patch.object(self.sup, 'running_checks', return_value=[{}, {}]):
            self.sup.reconcile_jobs()
            task = self.sup.task('T1')
            self.assertEqual(task['state'], 'review_pending')
            self.assertEqual(task['check_evidence'][0]['paths'], paths)
            self.assertEqual(task['check_evidence'][0]['rc'], 0)
            sha = task['candidate_sha']
            self.sup.upd('T1', state='approved', approved_sha=sha, reviewed_sha=sha,
                         last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
            self.sup.cfg.repo = self.work
            git('update-ref', 'refs/remotes/origin/main', base)
            pr = {'number': 1, 'state': 'OPEN', 'headRefOid': sha, 'baseRefName': 'main',
                  'mergeCommit': {'oid': sha}, 'url': 'https://example.invalid/pr/1'}
            def gh(*args):
                if args[:2] == ('repo', 'view'):
                    return 0, json.dumps({'isPrivate': True}), ''
                if args[:2] == ('pr', 'merge'):
                    pr['state'] = 'MERGED'
                    git('update-ref', 'refs/remotes/origin/main', sha)
                return 0, json.dumps(pr), ''
            real_git = self.sup.git
            def local_git(wt, *args, **kwargs):
                return '' if args[0] == 'push' else real_git(wt, *args, **kwargs)
            with patch.object(self.sup, 'find_pr', return_value=pr), patch.object(self.sup, 'gh', side_effect=gh), \
                    patch.object(self.sup, 'fetch', side_effect=lambda: git('rev-parse', 'origin/main')), \
                    patch.object(self.sup, 'git', side_effect=local_git), patch.object(self.sup, 'guard_finish'), \
                    patch.object(self.sup, 'integration_tree') as tree:
                self.sup.integrate_one()
                tree.assert_not_called()
            spawn.assert_not_called()
        task = self.sup.task('T1')
        self.assertEqual(task['state'], 'done')
        self.assertEqual(task['check_evidence'][0]['paths'], paths)
        events = [row[0] for row in self.sup.db.execute('SELECT message FROM events')]
        for kind in ('validate', 'integration'):
            self.assertTrue(any(message.startswith(kind + ' checks skipped: docs-only diff (4 paths)') for message in events))
        self.assertEqual(self.sup.db.execute('SELECT COUNT(*) FROM checks').fetchone()[0], 0)

    def test_one_code_file_runs_all_configured_checks(self):
        git, base, job, paths = self.docs_candidate(code=True)
        git('add', '-A')
        git('commit', '-qm', 'candidate with code')
        sha = git('rev-parse', 'HEAD')
        self.sup.upd('T1', candidate_sha=sha)
        for kind, key in (('validate', 'job:1'), ('carry', base + ':' + sha), ('integration', sha)):
            with self.subTest(kind=kind), patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
                self.assertIsNone(self.sup.run_checks(self.sup.task('T1'), kind, key, str(self.work)))
                spawn.assert_called_once()
                row = self.sup.active_check('T1')
                meta = runner.read_json(Path(row['check_dir']) / 'meta.json')
                self.assertEqual(meta['commands'], self.sup.cfg.checks)
                self.sup.check_upd(row['id'], state='abandoned')
        self.assertFalse(any('checks skipped' in row[0] for row in self.sup.db.execute('SELECT message FROM events')))

    def test_narrow_patterns_and_all_working_changes_are_classified(self):
        git, base, job, paths = self.docs_candidate()
        task = self.sup.task('T1')
        self.assertEqual(self.sup.docs_check_paths(task, 'validate', 'build'), paths)
        self.sup.cfg.docs_only_paths = ['docs/diagnoses/']
        self.assertIsNone(self.sup.docs_check_paths(task, 'validate', 'build'))
        self.sup.cfg.docs_only_paths = ['docs/', '*.md']
        for staged in (False, True):
            with self.subTest(staged=staged):
                (self.work / 'src/value.py').write_text('VALUE = 2\n')
                if staged:
                    git('add', 'src/value.py')
                self.assertIsNone(self.sup.docs_check_paths(task, 'validate', 'build'))
                if staged:
                    git('reset', '-q', 'HEAD', '--', 'src/value.py')
                (self.work / 'src/value.py').unlink()
        git('add', '-A')
        git('commit', '-qm', 'documents')
        git('mv', 'README.md', 'README.py')
        self.assertIsNone(self.sup.docs_check_paths(task, 'validate', 'build'))
        git('commit', '-qm', 'code on base')
        self.sup.upd('T1', base_sha=git('rev-parse', 'HEAD'))
        git('mv', 'README.py', 'RENAMED.md')
        self.assertIsNone(self.sup.docs_check_paths(self.sup.task('T1'), 'validate', 'build'))

    def test_empty_or_unavailable_diff_runs_checks(self):
        git, base, job, paths = self.docs_candidate()
        git('add', '-A')
        git('commit', '-qm', 'documents')
        sha = git('rev-parse', 'HEAD')
        for base in (sha, 'f' * 40):
            self.sup.upd('T1', base_sha=base, candidate_sha=sha)
            with self.subTest(base=base), patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
                self.assertIsNone(self.sup.run_checks(self.sup.task('T1'), 'validate', 'build', str(self.work)))
                spawn.assert_called_once()
                self.sup.check_upd(self.sup.active_check('T1')['id'], state='abandoned')

    def test_docs_skips_preserve_ownership_and_protected_path_gates(self):
        git, base, job, paths = self.docs_candidate()
        for owned, protected in ((['docs/'], []), (['docs/', 'README.md', 'packages/'], ['README.md'])):
            self.sup.upd('T1', owned_paths=owned)
            self.sup.cfg.protected = protected
            with self.subTest(owned=owned, protected=protected), patch.object(self.sup, 'spawn_check') as spawn:
                result = self.sup.validate_and_commit(self.sup.task('T1'), Path(job['job_dir']), job['id'])
                self.assertEqual(result[:2], (False, 'ownership'))
                spawn.assert_not_called()
        self.assertFalse(any('checks skipped' in row[0] for row in self.sup.db.execute('SELECT message FROM events')))

    def merged_docs(self, original_code=False, merged_code=False):
        git, base, job, paths = self.docs_candidate(code=original_code)
        git('add', '-A')
        git('commit', '-qm', 'candidate')
        candidate = git('rev-parse', 'HEAD')
        git('checkout', '-q', '-b', 'new-main', base)
        (self.work / 'src').mkdir(exist_ok=True)
        (self.work / 'src/main.py').write_text('MAIN = 2\n')
        if original_code:
            (self.work / 'src/value.py').write_text('VALUE = 1\n')
        git('add', '-A')
        git('commit', '-qm', 'main code changes')
        main = git('rev-parse', 'HEAD')
        git('checkout', '-q', 'main')
        git('merge', '-q', '--no-ff', '--no-edit', main)
        if merged_code:
            (self.work / 'src/resolution.py').write_text('RESOLUTION = True\n')
            git('add', '-A')
            git('commit', '-qm', 'resolution adds code')
        merged = git('rev-parse', 'HEAD')
        self.sup.upd('T1', candidate_sha=candidate, approved_sha=candidate)
        self.sup.set_setting('build_refresh:T1', json.dumps({
            'base': base, 'head': candidate, 'main': main, 'commit': merged}))
        return git, base, candidate, main, merged, paths

    def test_carry_skips_upstream_code_and_records_passing_evidence(self):
        git, base, candidate, main, merged, paths = self.merged_docs()
        self.sup.upd('T1', state='integrating', reviewed_sha=candidate,
                     last_review_result={'verdict': 'approve', 'reviewed_sha': candidate})
        task = self.sup.task('T1')
        with patch.object(self.sup, 'spawn_check') as spawn:
            result = self.sup.run_checks(task, 'carry', main + ':' + merged, str(self.work))
            self.assertTrue(result[0])
            self.sup.finish_carry(task, main, merged, [], *result)
            spawn.assert_not_called()
        self.assertEqual(self.sup.task('T1')['approved_sha'], merged)
        self.assertEqual(self.sup.task('T1')['check_evidence'][0]['paths'], paths)
        self.assertTrue(any(row[0].startswith('carry checks skipped: docs-only diff (4 paths)')
                            for row in self.sup.db.execute('SELECT message FROM events')))

    def test_code_in_original_diff_still_requires_checks_when_main_already_contains_it(self):
        self.merged_docs(original_code=True)
        self.assert_original_and_merged_require_checks()

    def test_code_introduced_by_merge_still_requires_checks(self):
        self.merged_docs(merged_code=True)
        self.assert_original_and_merged_require_checks()

    def assert_original_and_merged_require_checks(self):
        intent = json.loads(self.sup.setting('build_refresh:T1'))
        task = self.sup.task('T1')
        for kind, key in (('carry', intent['main'] + ':' + intent['commit']), ('main_sync_checks', intent['commit'])):
            with self.subTest(kind=kind):
                self.assertIsNone(self.sup.docs_check_paths(task, kind, key))
                with patch.object(self.sup, 'spawn_check', return_value=123) as spawn:
                    self.sup.run_checks(task, kind, key, str(self.work))
                    spawn.assert_called_once()
                row = self.sup.active_check('T1')
                self.assertEqual(json.loads(row['commands']), self.sup.cfg.checks)
                self.sup.check_upd(row['id'], state='abandoned')

    def test_main_sync_skip_records_evidence_and_still_validates_the_merge(self):
        git, base, candidate, main, merged, paths = self.merged_docs()
        tree = git('rev-parse', 'HEAD^{tree}')
        self.sup.upd('T1', state='approved', reviewed_sha=candidate,
                     last_review_result={'verdict': 'approve', 'reviewed_sha': candidate})
        task = self.sup.task('T1')
        intent = dict(json.loads(self.sup.setting('build_refresh:T1')), continuous=True, candidate=candidate,
                      worktree=str(self.work), tree=tree, working={'diff': '', 'untracked': {}}, task=task)
        self.sup.set_setting('build_refresh:T1', json.dumps(intent))
        with patch.object(self.sup, 'start_check') as start, \
                patch.object(self.sup, 'running_checks', return_value=[{}, {}]):
            self.sup.finish_main_sync(task, intent)
            start.assert_not_called()
        current = self.sup.task('T1')
        self.assertEqual((current['base_sha'], current['approved_sha']), (main, merged))
        self.assertEqual(current['check_evidence'][0]['paths'], paths)
        self.assertTrue(any(row[0].startswith('main_sync_checks checks skipped: docs-only diff (4 paths)')
                            for row in self.sup.db.execute('SELECT message FROM events')))
