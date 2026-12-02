import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from .case import SupervisorCase, WAIT, build_result, runner


class IntegrationTests(SupervisorCase):
    def test_hold_and_approval_delay_prevent_integration_and_survive_restart(self):
        sha = 'a' * 40
        self.sup.cfg.integration_hold = 60
        self.sup.upd('T1', state='approved', approved_at=runner.now(), candidate_sha=sha, reviewed_sha=sha,
                     approved_sha=sha, last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
        with patch.object(self.sup, 'find_pr') as find:
            self.sup.integrate_one()
            self.sup.integrate(self.sup.task('T1'))
            find.assert_not_called()
        self.sup.upd('T1', approved_at=runner.now() - 120)
        stale = self.sup.task('T1')
        self.sup.operator_task('hold', 'T1', 'inspect approval')
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        self.sup.cfg.integration_hold = 60
        with patch.object(self.sup, 'find_pr') as find:
            self.sup.integrate_one()
            self.sup.integrate(stale)
            find.assert_not_called()
        self.assertEqual(self.sup.task('T1')['state'], 'approved')
        self.sup.operator_task('release', 'T1')
        with patch.object(self.sup, 'find_pr', return_value={'state': 'MERGED', 'headRefOid': sha}), \
                patch.object(self.sup, 'verify_and_done') as done:
            self.sup.integrate_one()
            done.assert_called_once()
        self.assertEqual(self.sup.task('T1')['state'], 'integrating')
        self.sup.close()
        self.sup = runner.Supervisor(self.config).open_db()
        with patch.object(self.sup, 'find_pr', return_value={'state': 'MERGED', 'headRefOid': sha}), \
                patch.object(self.sup, 'verify_and_done') as done:
            self.sup.integrate_one()
            done.assert_called_once()

    def test_operator_block_between_approval_read_and_claim_prevents_integration(self):
        self.sup.upd('T1', state='approved')
        task = self.sup.task('T1')
        self.sup.operator_task('block', 'T1', 'inspect approval')
        with patch.object(self.sup, 'find_pr') as find:
            self.sup.integrate(task)
            find.assert_not_called()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')

    def test_hold_during_integration_checks_prevents_push_and_merge(self):
        sha, base = 'a' * 40, 'b' * 40
        self.sup.upd('T1', state='approved', candidate_sha=sha, reviewed_sha=sha, approved_sha=sha,
                     base_sha=base, build_worktree=str(self.work), branch='candidate',
                     last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
        operator = runner.Supervisor(self.config).open_db()
        def checks(*args):
            operator.operator_task('hold', 'T1', 'inspect checks')
            return True, []
        try:
            with patch.object(self.sup, 'find_pr', return_value=None), \
                    patch.object(self.sup, 'fetch', return_value=base), \
                    patch.object(self.sup, 'git', side_effect=lambda cwd, *a, **k: sha if a[0] == 'rev-parse' else '') as git, \
                    patch.object(self.sup, 'gh', return_value=(0, json.dumps({'isPrivate': True}), '')) as gh, \
                    patch.object(self.sup, 'integration_checks', side_effect=checks):
                self.sup.integrate_one()
            self.assertFalse(any(c.args[1] == 'push' for c in git.call_args_list))
            self.assertFalse(any(c.args[:2] == ('pr', 'merge') for c in gh.call_args_list))
            self.assertEqual(self.sup.task('T1')['hold_reason'], 'inspect checks')
        finally:
            operator.close()

    def test_integration_toolchain_probe_does_not_hold_a_write_lock(self):
        sha, base = 'a' * 40, 'b' * 40
        self.sup.upd('T1', state='approved', approved_at=runner.now(), candidate_sha=sha, reviewed_sha=sha,
                     approved_sha=sha, base_sha=base, build_worktree=str(self.work), branch='candidate',
                     last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
        operator = runner.Supervisor(self.config).open_db()
        operator.db.execute('PRAGMA busy_timeout=0')
        def probe(evidence):
            self.assertFalse(self.sup.db.in_transaction)
            operator.operator_task('hold', 'T1', 'inspect toolchain')
            return True
        try:
            with patch.object(self.sup, 'find_pr', return_value=None), patch.object(self.sup, 'fetch', return_value=base), \
                    patch.object(self.sup, 'git', side_effect=lambda cwd, *a: sha if a[0] == 'rev-parse' else '') as git, \
                    patch.object(self.sup, 'gh', return_value=(0, json.dumps({'isPrivate': True}), '')), \
                    patch.object(self.sup, 'integration_checks', return_value=(False, [{'rc': 127}])), \
                    patch.object(self.sup, 'environment_failure', side_effect=probe) as toolchain:
                self.sup.integrate_one()
            toolchain.assert_called_once()
            self.assertEqual(self.sup.task('T1')['hold_reason'], 'inspect toolchain')
            self.assertFalse(any(c.args[1] == 'push' for c in git.call_args_list))
        finally:
            operator.close()

    def test_retry_keeps_uncertain_merge_marker_until_the_outcome_is_known(self):
        sha, base = 'a' * 40, 'b' * 40
        self.sup.upd('T1', state='integrating', approved_at=runner.now(), candidate_sha=sha, reviewed_sha=sha,
                     approved_sha=sha, base_sha=base, build_worktree=str(self.work), branch='candidate',
                     integration_phase='merge_requested', last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
        operator = runner.Supervisor(self.config).open_db()
        operator.db.execute('PRAGMA busy_timeout=0')
        pr = {'number': 1, 'state': 'OPEN', 'headRefOid': sha, 'baseRefName': 'main'}
        def fetch():
            if self.sup.task('T1')['pr_number']:
                with self.assertRaisesRegex(runner.SupervisorError, 'already requested a merge'):
                    operator.operator_task('hold', 'T1', 'inspect retry')
                raise runner.SupervisorError('connection interrupted before merge retry')
            return base
        try:
            with patch.object(self.sup, 'find_pr', return_value=pr), patch.object(self.sup, 'fetch', side_effect=fetch), \
                    patch.object(self.sup, 'git', side_effect=lambda cwd, *a: sha if a[0] == 'rev-parse' else ''), \
                    patch.object(self.sup, 'gh', return_value=(0, json.dumps({'isPrivate': True}), '')):
                self.sup.integrate_one()
            self.assertEqual(self.sup.task('T1')['integration_phase'], 'merge_requested')
            self.sup.close()
            self.sup = runner.Supervisor(self.config).open_db()
            with self.assertRaisesRegex(runner.SupervisorError, 'already requested a merge'):
                self.sup.operator_task('hold', 'T1', 'inspect after restart')
            self.sup.upd('T1', cooldown_until=0)
            with patch.object(self.sup, 'find_pr', return_value=pr), \
                    patch.object(self.sup, 'fetch', return_value='c' * 40), \
                    patch.object(self.sup, 'reconcile_stale') as reconcile:
                self.sup.integrate_one()
            reconcile.assert_not_called()
            self.assertEqual(self.sup.task('T1')['state'], 'blocked')
            self.assertEqual(self.sup.task('T1')['integration_phase'], 'merge_requested')
            self.assertIn('uncertain outcome', self.sup.task('T1')['question'])
        finally:
            operator.close()

    def test_hold_during_main_reconciliation_retains_the_resulting_candidate(self):
        old, base, main, new = 'a' * 40, 'b' * 40, 'c' * 40, 'd' * 40
        for survives in (True, False):
            with self.subTest(survives=survives):
                self.sup.upd('T1', state='integrating', hold_reason=None, candidate_sha=old, reviewed_sha=old,
                             approved_sha=old, base_sha=base, build_worktree=str(self.work),
                             last_review_result={'verdict': 'approve', 'reviewed_sha': old})
                operator = runner.Supervisor(self.config).open_db()
                operator.db.execute('PRAGMA busy_timeout=0')
                def checks(*args):
                    self.assertFalse(self.sup.db.in_transaction)
                    operator.operator_task('hold', 'T1', 'inspect new main')
                    return True, [{'command': 'check', 'rc': 0}]
                try:
                    with patch.object(self.sup, 'git', side_effect=[(0, '', ''), new, 'src/change.py\0']), \
                            patch.object(self.sup, 'run_checks', side_effect=checks), \
                            patch.object(self.sup, 'approval_survives', return_value=survives):
                        self.sup.reconcile_stale(self.sup.task('T1'), main)
                    task = self.sup.task('T1')
                    self.assertEqual(task['state'], 'approved' if survives else 'review_pending')
                    self.assertEqual(task['hold_reason'], 'inspect new main')
                    self.assertEqual(task['candidate_sha'], new)
                    self.assertEqual(task['base_sha'], main)
                    self.assertIsNone(task['question'])
                    with patch.object(self.sup, 'find_pr') as lookup, patch.object(self.sup, 'verify_login') as login:
                        self.sup.integrate_one()
                        self.sup.dispatch()
                    lookup.assert_not_called()
                    login.assert_not_called()
                finally:
                    operator.close()

    def test_different_processing_failures_keep_retrying(self):
        job, directory = self.job()
        with patch.object(self.sup, 'validate_and_commit', side_effect=[
                runner.SupervisorError('git commit failed (1): no changes added to commit'),
                runner.SupervisorError('git commit failed (1): unable to write index')]):
            self.sup.reconcile_jobs()
            self.sup.reconcile_jobs()
        self.assertEqual(self.sup.task('T1')['state'], 'building')
        self.assertIsNone(self.sup.task('T1')['question'])
        self.assertEqual(self.sup.job_row(job['id'])['process_errors'], 2)

    def test_network_failure_during_integration_retries_without_using_integration_attempts(self):
        detail = 'gh pr list failed: Post "https://api.github.com/graphql": dial tcp 140.82.113.5:443: connect: operation timed out'
        for _ in range(self.sup.cfg.max_attempts + 1):
            self.sup.upd('T1', state='integrating', approved_sha='a' * 40, integration_phase=None, cooldown_until=0, hold_reason=None)
            with patch.object(self.sup, 'integrate', side_effect=runner.SupervisorError(detail)):
                self.sup.integrate_one()
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['integration_attempt'] or 0), ('integrating', 0))
        self.assertGreater(task['cooldown_until'], runner.now())
        self.sup.upd('T1', cooldown_until=0)
        with patch.object(self.sup, 'integrate', side_effect=runner.SupervisorError('gh pr merge failed: not mergeable')):
            self.sup.integrate_one()
        self.assertEqual(self.sup.task('T1')['integration_attempt'], 1)

    def test_existing_pr_is_reread_after_push_before_head_check(self):
        sha, old, base = 'c' * 40, 'd' * 40, 'b' * 40
        self.sup.upd('T1', state='approved', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha, base_sha=base,
                     branch='autopilot/t1-b1', build_worktree=str(self.work), integration_phase='checked',
                     check_evidence=[], last_review_result={'verdict': 'approve', 'reviewed_sha': sha,
                                                            'findings': [], 'checks': []})
        self.sup.cfg.pr_head_poll = 0
        stale = {'number': 7, 'state': 'OPEN', 'headRefOid': old, 'url': 'u', 'baseRefName': 'main'}
        fresh = dict(stale, headRefOid=sha)
        def gh(*args):
            if args[0] == 'repo':
                return 0, json.dumps({'isPrivate': True}), ''
            return 0, '', ''
        with patch.object(self.sup, 'find_pr', side_effect=[stale, stale, fresh]),\
                patch.object(self.sup, 'fetch', return_value=base),\
                patch.object(self.sup, 'git', side_effect=lambda cwd, *a, **k: sha if a[0] == 'rev-parse' else ''),\
                patch.object(self.sup, 'gh', side_effect=gh) as calls,\
                patch.object(self.sup, 'verify_and_done') as done:
            self.sup.integrate(self.sup.task('T1'))
        merges = [c.args for c in calls.call_args_list if c.args[:2] == ('pr', 'merge')]
        self.assertEqual(len(merges), 1)
        self.assertIn(sha, merges[0])
        done.assert_called_once()

    def test_finished_integration_check_from_before_a_main_advance_does_not_stall_integration(self):
        base, candidate, main = self.repair_repo()
        self.sup.upd('T1', state='approved', branch='candidate', findings=[],
                     last_review_result={'verdict': 'approve', 'reviewed_sha': candidate, 'findings': [], 'checks': []})
        self.sup.db.execute("INSERT INTO checks(task_id, kind, key, state, worktree, created_at, finished_at, outcome) "
                            "VALUES ('T1', 'integration', ?, 'finished', ?, ?, ?, ?)",
                            (candidate, str(self.work), runner.now(), runner.now(), json.dumps({'ok': True, 'evidence': []})))
        self.sup.db.commit()
        with patch.object(self.sup, 'find_pr', return_value=None):
            self.assertEqual(self.sup.integrate(self.sup.task('T1')), 'checking')
        self.assertEqual(self.sup.active_check('T1')['kind'], 'main_sync')
        self.drain_main_sync()
        self.assertEqual(self.sup.task('T1')['base_sha'], main)

    def test_main_sync_discards_a_finished_integration_check_from_before_a_main_advance(self):
        base, candidate, main = self.repair_repo()
        self.sup.fetch()
        self.sup.upd('T1', state='integrating', branch='candidate', findings=[],
                     last_review_result={'verdict': 'approve', 'reviewed_sha': candidate, 'findings': [], 'checks': []})
        self.sup.db.execute("INSERT INTO checks(task_id, kind, key, state, worktree, created_at, finished_at, outcome) "
                            "VALUES ('T1', 'integration', ?, 'finished', ?, ?, ?, ?)",
                            (candidate, str(self.work), runner.now(), runner.now(), json.dumps({'ok': True, 'evidence': []})))
        self.sup.db.commit()
        self.sup.sync_task_trees()
        self.assertEqual(self.sup.active_check('T1')['kind'], 'main_sync')
        self.drain_main_sync()
        self.assertEqual(self.sup.task('T1')['base_sha'], main)

    def test_main_advance_at_integration_also_uses_a_short_sync_job(self):
        base, candidate, main = self.repair_repo()
        self.sup.upd('T1', state='approved', branch='candidate', findings=[],
                     last_review_result={'verdict': 'approve', 'reviewed_sha': candidate, 'findings': [], 'checks': []})
        with patch.object(self.sup, 'find_pr', return_value=None):
            self.assertEqual(self.sup.integrate(self.sup.task('T1')), 'checking')
        self.assertEqual(self.sup.active_check('T1')['kind'], 'main_sync')
        self.drain_main_sync()
        self.assertEqual(self.sup.task('T1')['base_sha'], main)
        self.assertEqual(self.sup.task('T1')['state'], 'approved')

    def test_base_broken_approved_tasks_wait_then_reconcile_without_rebuilding(self):
        sha, base, main = 'a' * 40, 'b' * 40, 'c' * 40
        command = ['required-unit']
        evidence = [{'rc': 1, 'attribution': 'base_broken'}]
        self.sup.cfg.checks = [command]
        for kind in ('carry', 'integration'):
            with self.subTest(kind=kind):
                self.sup.save_check_record('broken_check:test', {'active': False, 'command': command})
                self.sup.upd('T1', state='integrating', base_sha=base, candidate_sha=sha, reviewed_sha=sha,
                             approved_sha=sha, attempt=2, review_attempt=1, integration_attempt=0,
                             build_worktree=str(self.work), last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
                with patch.object(self.sup, 'find_pr', return_value=None), patch.object(self.sup, 'fetch', return_value=base), \
                        patch.object(self.sup, 'git', side_effect=lambda cwd, *a, **kw: sha if a[0] == 'rev-parse' else ''), \
                        patch.object(self.sup, 'gh', return_value=(0, '{"isPrivate":true}', '')), \
                        patch.object(self.sup, 'integration_checks', return_value=(False, evidence)):
                    if kind == 'carry':
                        self.sup.finish_carry(self.sup.task('T1'), main, 'd' * 40, [], False, evidence)
                    else:
                        self.sup.integrate_one()
                task = self.sup.task('T1')
                self.assertEqual([task[k] for k in ('state', 'base_sha', 'candidate_sha', 'approved_sha', 'reviewed_sha')],
                                 ['integrating', base, sha, sha, sha])
                self.sup.save_check_record('broken_check:test', {'active': True, 'command': command})
                with patch.object(self.sup, 'integrate') as integrate:
                    self.sup.integrate_one()
                    integrate.assert_not_called()
                self.sup.save_check_record('broken_check:test', {'active': False, 'command': command})
                with patch.object(self.sup, 'find_pr', return_value=None), patch.object(self.sup, 'fetch', return_value=main), \
                        patch.object(self.sup, 'git', return_value=sha), \
                        patch.object(self.sup, 'refresh_build_base', return_value=False) as refresh:
                    self.sup.integrate_one()
                    refresh.assert_called_once_with(self.sup.task('T1'), main, background=True)
                task = self.sup.task('T1')
                self.assertEqual((task['attempt'], task['review_attempt'], task['integration_attempt']), (2, 1, 0))
                self.assertNotIn('T1', [t['id'] for t in self.sup.build_candidates('codex')])

    def ready_lease_candidate(self, tid='T1'):
        sha, base = 'a' * 40, 'b' * 40
        self.sup.upd(tid, state='approved', depends_on=[], approved_at=0, candidate_sha=sha, reviewed_sha=sha,
                     approved_sha=sha, base_sha=base, build_worktree=str(self.work), branch='b-' + tid,
                     integration_phase='checked', last_review_result={'verdict': 'approve', 'reviewed_sha': sha})
        return sha, base

    def test_paused_lease_lets_another_checked_task_merge_during_review(self):
        with patch.object(runner, 'now', return_value=1000) as clock:
            sha, base = self.ready_lease_candidate()
            self.ready_lease_candidate('T2')
            self.sup.grant_integration_lease(self.sup.task('T1'), 2)
            clock.return_value = 1010
            with patch.object(self.sup, 'approval_survives', return_value=False):
                self.sup.finish_carry(self.sup.task('T1'), base, 'c' * 40, [], True, [])
            self.assertEqual(self.sup.task('T1')['state'], 'review_pending')
            self.assertIsNone(self.sup.active_lease())
            clock.return_value = 1800
            status = self.sup.integration_lease_status()
            self.assertEqual((status['task'], status['active_seconds'], status['paused_seconds']), ('T1', 10, 790))
            self.assertEqual(status['pause_reason'], 'task review_pending')
            self.assertIn('other merges proceed', self.sup.integration_lease_text(status))
            pr = {'number': 2, 'state': 'OPEN', 'headRefOid': sha, 'url': 'u'}
            with patch.object(self.sup, 'find_pr', return_value=pr), patch.object(self.sup, 'fetch', return_value=base), \
                    patch.object(self.sup, 'git', side_effect=lambda cwd, *a, **k: sha if a[0] == 'rev-parse' else ''), \
                    patch.object(self.sup, 'gh', return_value=(0, '{"isPrivate":true}', '')) as gh, \
                    patch.object(self.sup, 'verify_and_done', side_effect=lambda task, pr: self.sup.upd(task['id'], state='done')):
                self.sup.integrate_one()
                self.assertEqual(self.sup.task('T2')['state'], 'done')
                self.assertEqual(sum(c.args[:2] == ('pr', 'merge') for c in gh.call_args_list), 1)
            self.assertEqual(self.sup.lease_record()['task'], 'T1')
            self.sup.upd('T1', state='approved', candidate_sha=sha, reviewed_sha=sha, approved_sha=sha,
                         integration_phase=None)
            self.assertIsNone(self.sup.active_lease())
            self.assertEqual(self.sup.integration_lease_status()['pause_reason'], 'passing integration check pending')
            clock.return_value = 1810
            self.sup.upd('T1', integration_phase='checked')
            self.assertEqual(self.sup.active_lease()['active_seconds'], 10)

    def test_lease_active_time_limit_survives_multiple_pauses_and_restart(self):
        with patch.object(runner, 'now', return_value=1000) as clock:
            self.ready_lease_candidate()
            self.sup.cfg.integration_lease = 60
            self.sup.grant_integration_lease(self.sup.task('T1'), 2)
            clock.return_value = 1020
            self.sup.upd('T1', state='review_pending')
            clock.return_value = 10020
            self.sup.upd('T1', state='approved')
            self.assertEqual(self.sup.active_lease()['active_seconds'], 20)
            clock.return_value = 10035
            self.sup.set_setting('build_refresh:T1', json.dumps({'continuous': True}))
            clock.return_value = 20035
            self.sup.close()
            self.sup = runner.Supervisor(self.config).open_db()
            stored = self.sup.lease_record()
            status = self.sup.integration_lease_status()
            self.assertEqual(self.sup.lease_record(), stored)
            self.assertEqual((status['active_seconds'], status['paused_seconds']), (35, 19000))
            self.assertEqual(status['pause_reason'], 'main sync pending')
            self.sup.set_setting('build_refresh:T1', '')
            clock.return_value = 20059
            self.sup.settle_integration_lease()
            self.assertEqual(self.sup.active_lease()['active_seconds'], 59)
            clock.return_value = 20060
            self.sup.settle_integration_lease()
            self.assertIsNone(self.sup.lease_record())
            self.assertEqual(self.sup.task('T1')['state'], 'approved')
            self.assertIn('expired after 60 s active time', self.last_event())
            self.assertEqual(json.loads(self.sup.setting('integration_rounds:T1'))['count'], 0)

    def test_legacy_lease_migrates_without_refunding_elapsed_time(self):
        with patch.object(runner, 'now', return_value=1020) as clock:
            self.ready_lease_candidate()
            self.sup.set_setting('integration_lease', json.dumps({'task': 'T1', 'granted_at': 1000,
                                                                 'until': 1060, 'rounds': 2}))
            self.sup.upd('T1', state='review_pending')
            self.assertEqual(self.sup.lease_record()['active_seconds'], 20)
            clock.return_value = 2000
            self.sup.upd('T1', state='approved')
            self.assertEqual(self.sup.active_lease()['until'], 2040)
            clock.return_value = 2040
            self.sup.settle_integration_lease()
            self.assertIsNone(self.sup.lease_record())

    def test_network_merge_failures_retry_next_tick_without_pausing_or_releasing(self):
        failures = [('push', 'connection reset by peer'), ('create', 'net/http: TLS handshake timeout'),
                    ('merge', 'HTTP 502: Bad Gateway'), ('view', 'HTTP 429: Too Many Requests'),
                    ('repo', 'error connecting to api.github.com')]
        with patch.object(runner, 'now', return_value=1000) as clock:
            self.sup.cfg.max_attempts = 1
            for step, detail in failures:
                with self.subTest(step=step):
                    sha, base = self.ready_lease_candidate()
                    self.sup.grant_integration_lease(self.sup.task('T1'), 2)
                    pr = {'number': 1, 'state': 'OPEN', 'headRefOid': sha, 'url': 'u'}
                    failed = True
                    def git(cwd, *args, **kwargs):
                        if args[0] == 'push' and step == 'push' and failed:
                            raise runner.SupervisorError(detail)
                        return sha if args[0] == 'rev-parse' else ''
                    def github(*args):
                        action = args[1] if args[0] == 'pr' else 'repo'
                        if action == step and failed:
                            return 1, '', detail
                        return 0, '{"isPrivate":true}', ''
                    def find(branch):
                        return None if step == 'create' and failed else pr
                    def done(task, pr):
                        if step == 'view' and failed:
                            raise runner.SupervisorError('gh pr view failed: ' + detail)
                        self.sup.upd(task['id'], state='done')
                    with patch.object(self.sup, 'git', side_effect=git), patch.object(self.sup, 'gh', side_effect=github), \
                            patch.object(self.sup, 'find_pr', side_effect=find), patch.object(self.sup, 'fetch', return_value=base), \
                            patch.object(self.sup, 'verify_and_done', side_effect=done):
                        for _ in range(2):
                            clock.return_value += 1
                            self.sup.integrate_one()
                            task = self.sup.task('T1')
                            self.assertEqual((task['state'], task['integration_attempt'], task['cooldown_until']),
                                             ('integrating', 0, 0))
                            self.assertIsNotNone(self.sup.active_lease())
                            self.assertEqual(self.sup.active_lease()['paused_seconds'], 0)
                        failed = False
                        self.sup.integrate_one()
                        self.assertEqual(self.sup.task('T1')['state'], 'done')
                        self.assertIsNone(self.sup.lease_record())

    def test_network_merge_failure_outside_active_holder_cools_down_and_allows_another_merge(self):
        for lease_state in ('absent', 'other_paused', 'expired', 'expires_during_failure'):
            for phase in ('checked', 'pr_open', 'merge_requested'):
                with self.subTest(lease=lease_state, phase=phase), patch.object(runner, 'now', return_value=1000) as clock:
                    self.sup.end_integration_lease('T2', 'fixture reset')
                    sha, base = self.ready_lease_candidate()
                    self.ready_lease_candidate('T2')
                    self.sup.upd('T1', integration_phase=phase, cooldown_until=0)
                    self.sup.cfg.integration_lease = 10
                    if lease_state == 'other_paused':
                        self.sup.grant_integration_lease(self.sup.task('T2'), 2)
                        self.sup.upd('T2', state='review_pending')
                    elif lease_state != 'absent':
                        self.sup.grant_integration_lease(self.sup.task('T1'), 2)
                        if lease_state == 'expired':
                            clock.return_value = 1010
                    pr = {'number': 2, 'state': 'OPEN', 'headRefOid': sha, 'url': 'u'}
                    def git(cwd, *args, **kwargs):
                        if args[0] == 'push' and args[-1].endswith('b-T1'):
                            if lease_state == 'expires_during_failure':
                                clock.return_value = 1010
                            raise runner.SupervisorError('connection reset by peer')
                        return sha if args[0] == 'rev-parse' else ''
                    with patch.object(self.sup, 'git', side_effect=git), \
                            patch.object(self.sup, 'find_pr', return_value=pr), \
                            patch.object(self.sup, 'fetch', return_value=base), \
                            patch.object(self.sup, 'gh', return_value=(0, '{"isPrivate":true}', '')) as gh, \
                            patch.object(self.sup, 'verify_and_done', side_effect=lambda task, pr: self.sup.upd(task['id'], state='done')):
                        self.sup.integrate_one()
                        task = self.sup.task('T1')
                        self.assertEqual(task['state'], 'integrating')
                        self.assertEqual(task['cooldown_until'], clock.return_value + self.sup.cfg.infra_cooldown)
                        self.assertEqual(task['integration_phase'], phase)
                        if lease_state in ('expired', 'expires_during_failure'):
                            self.assertIsNone(self.sup.lease_record())
                        if lease_state == 'other_paused':
                            self.ready_lease_candidate('T2')
                        clock.return_value += 1
                        self.sup.integrate_one()
                        self.assertEqual(self.sup.task('T2')['state'], 'done')
                        self.assertEqual(sum(c.args[:2] == ('pr', 'merge') for c in gh.call_args_list), 1)

    def test_checked_task_behind_merge_front_waits_without_sync_when_main_advances(self):
        sha, base = self.ready_lease_candidate()
        self.ready_lease_candidate('T2')
        self.sup.upd('T1', cooldown_until=runner.now() + 60)
        with patch.object(self.sup, 'find_pr', return_value=None), \
                patch.object(self.sup, 'fetch', return_value='c' * 40), \
                patch.object(self.sup, 'refresh_build_base') as refresh, \
                patch.object(self.sup, 'integration_checks') as checks:
            self.sup.integrate_one()
        refresh.assert_not_called()
        checks.assert_not_called()
        task = self.sup.task('T2')
        self.assertEqual((task['state'], task['integration_phase'], task['base_sha'], task['approved_sha']),
                         ('integrating', 'checked', base, sha))

    def test_non_network_merge_failure_ends_lease(self):
        sha, base = self.ready_lease_candidate()
        self.sup.grant_integration_lease(self.sup.task('T1'), 2)
        pr = {'number': 1, 'state': 'OPEN', 'headRefOid': sha, 'url': 'u'}
        def github(*args):
            return (1, '', 'Pull request is not mergeable') if args[:2] == ('pr', 'merge') else (0, '{"isPrivate":true}', '')
        with patch.object(self.sup, 'find_pr', return_value=pr), patch.object(self.sup, 'fetch', return_value=base), \
                patch.object(self.sup, 'git', side_effect=lambda cwd, *a, **k: sha if a[0] == 'rev-parse' else ''), \
                patch.object(self.sup, 'gh', side_effect=github):
            self.sup.integrate_one()
        self.assertIsNone(self.sup.lease_record())
        self.assertEqual(self.sup.task('T1')['integration_attempt'], 1)
        self.assertTrue(any('merge step failed' in r[0] for r in self.sup.db.execute('SELECT message FROM events')))

    def test_integration_lease_releases_on_block_hold_and_supersession(self):
        self.sup.upd('T2', depends_on=[])
        for outcome in ('blocked', 'hold', 'supersede'):
            with self.subTest(outcome=outcome):
                self.sup.upd('T1', state='approved', hold_reason=None, approved_sha='a' * 40,
                             candidate_sha='a' * 40, reviewed_sha='a' * 40)
                self.sup.grant_integration_lease(self.sup.task('T1'), 2)
                if outcome == 'blocked':
                    self.sup.block(self.sup.task('T1'), 'Failed to recover')
                elif outcome in ('hold', 'supersede'):
                    self.sup.operator_task(outcome, 'T1', 'Inspect', ['T2'])
                self.assertIsNone(self.sup.active_lease())
                self.sup.settle_integration_lease()
                self.assertIsNone(self.sup.lease_record())
                self.assertTrue(any('other merges resume' in r[0] for r in self.sup.db.execute(
                    "SELECT message FROM events WHERE task_id='T1'")))

    def test_rebuild_and_retry_pause_the_lease_without_reassigning_it(self):
        with patch.object(runner, 'now', return_value=1000) as clock:
            self.ready_lease_candidate()
            self.ready_lease_candidate('T2')
            self.sup.upd('T2', depends_on=['T1'])
            self.assertIsNone(self.sup.grant_integration_lease(self.sup.task('T2'), 2))
            self.sup.grant_integration_lease(self.sup.task('T1'), 2)
            clock.return_value = 1010
            with patch.object(self.sup, 'approval_survives', return_value=False):
                self.sup.finish_carry(self.sup.task('T1'), 'b' * 40, 'c' * 40, [], False,
                                      [{'command': 'unit', 'rc': 1, 'tail': 'meaningful failure'}])
            for state in ('queued', 'building', 'review_pending', 'reviewing'):
                self.sup.upd('T1', state=state)
                clock.return_value += 1000
                self.assertIsNone(self.sup.active_lease())
                self.assertEqual(self.sup.integration_lease_status()['active_seconds'], 10)
            self.ready_lease_candidate()
            self.sup.upd('T1', cooldown_until=clock.return_value + 300)
            self.assertEqual(self.sup.integration_lease_status()['pause_reason'], 'waiting on retry')
            self.sup.upd('T2', depends_on=[])
            self.assertEqual(self.sup.grant_integration_lease(self.sup.task('T2'), 2)['task'], 'T1')
            self.assertFalse(self.sup.lease_blocks(self.sup.task('T2')))
            clock.return_value += 300
            self.sup.settle_integration_lease()
            self.assertIsNotNone(self.sup.active_lease())
            self.assertEqual(self.sup.active_lease()['active_seconds'], 10)

    def test_integration_lease_keeps_exact_review_and_required_check_gates(self):
        sha, base = 'a' * 40, 'b' * 40
        job, directory = self.job(kind='review', sha=sha)
        self.assertNotEqual(job['provider'], self.sup.task('T1')['provider'])
        self.sup.upd('T1', base_sha=base, branch='candidate')
        runner.write_json(directory / 'baseline.json', {'head': sha, 'status': ''})
        review = {'verdict': 'approve', 'reviewed_sha': sha, 'summary': 'Reviewed', 'checks': [], 'findings': []}
        with patch.object(self.sup, 'git', return_value=sha), patch.object(self.sup, 'tree_status', return_value=''), \
                patch.object(self.sup, 'guard_finish'):
            self.sup.finish_review(job, self.sup.task('T1'), {'kind': 'ok', 'result': review}, directory)
        self.assertEqual(self.sup.task('T1')['state'], 'approved')
        self.sup.grant_integration_lease(self.sup.task('T1'), 2)
        self.sup.upd('T1', reviewed_sha='c' * 40)
        with patch.object(self.sup, 'find_pr') as find:
            self.sup.integrate(self.sup.task('T1'))
            find.assert_not_called()
        self.assertEqual(self.sup.task('T1')['state'], 'blocked')
        self.sup.settle_integration_lease()
        self.sup.upd('T1', state='approved', reviewed_sha=sha)
        self.sup.grant_integration_lease(self.sup.task('T1'), 2)
        evidence = [{'command': 'required-unit', 'rc': 1, 'tail': 'regression'}]
        with patch.object(self.sup, 'find_pr', return_value=None), patch.object(self.sup, 'fetch', return_value=base), \
                patch.object(self.sup, 'git', side_effect=lambda cwd, *a, **kw: sha if a[0] == 'rev-parse' else '') as git, \
                patch.object(self.sup, 'gh', return_value=(0, json.dumps({'isPrivate': True}), '')) as gh, \
                patch.object(self.sup, 'integration_checks', return_value=(False, evidence)) as checks:
            self.sup.integrate_one()
            checks.assert_called_once()
            self.assertFalse(any(c.args[1] == 'push' for c in git.call_args_list))
            self.assertFalse(any(c.args[:2] == ('pr', 'merge') for c in gh.call_args_list))
        self.assertEqual(self.sup.task('T1')['state'], 'queued')
        self.assertIsNone(self.sup.task('T1')['approved_sha'])
        self.assertIsNone(self.sup.active_lease())

    def test_failed_carry_limit_preserves_the_failed_candidate_and_releases_the_lease(self):
        self.sup.upd('T1', state='approved', approved_sha='a' * 40, candidate_sha='a' * 40,
                     reviewed_sha='a' * 40, integration_attempt=self.sup.cfg.max_attempts)
        self.sup.grant_integration_lease(self.sup.task('T1'), 2)
        self.sup.finish_carry(self.sup.task('T1'), 'b' * 40, 'c' * 40, [], False,
                              [{'command': 'required-unit', 'rc': 1, 'tail': 'failed carry'}])
        task = self.sup.task('T1')
        self.assertEqual((task['state'], task['candidate_sha'], task['base_sha'], task['approved_sha']),
                         ('blocked', 'c' * 40, 'b' * 40, None))
        self.assertIsNone(self.sup.active_lease())
        self.assertIn('failed carry rounds', task['question'])

    def test_integration_lease_lets_a_starving_task_merge_while_other_merges_wait(self):
        sha, base = 'a' * 40, 'b' * 40
        for tid in ('T1', 'T2'):
            self.sup.upd(tid, state='approved', depends_on=[], approved_at=0, candidate_sha=sha, reviewed_sha=sha,
                         approved_sha=sha, base_sha=base, build_worktree=str(self.work), branch='b-' + tid,
                         integration_phase='checked' if tid == 'T2' else None,
                         last_review_result={'verdict': 'approve', 'reviewed_sha': sha})

        def stale_git(cwd, *args, **kwargs):
            if args[0] == 'merge':
                return 0, '', ''
            return 'src/x.py' if args[0] == 'diff' else sha
        with patch.object(self.sup, 'git', side_effect=stale_git), patch.object(self.sup, 'run_checks', return_value=None):
            for main in ('1' * 40, '1' * 40):
                self.assertEqual(self.sup.reconcile_stale(self.sup.task('T2'), main), 'checking')
            self.assertIsNone(self.sup.integration_lease_status())
        with patch.object(self.sup, 'git', side_effect=stale_git), patch.object(self.sup, 'run_checks', return_value=(True, [])), \
                patch.object(self.sup, 'approval_survives', return_value=False):
            for main in ('1' * 40, '2' * 40, '3' * 40, '4' * 40, '5' * 40):
                self.sup.reconcile_stale(self.sup.task('T2'), main)
                task = self.sup.task('T2')
                self.assertEqual((task['state'], task['integration_attempt']), ('review_pending', 0))
                self.sup.upd('T2', state='approved', reviewed_sha=sha, approved_sha=sha)
        lease = self.sup.integration_lease_status()
        self.assertEqual((lease['task'], lease['rounds']), ('T2', 2))
        self.assertEqual(sum('integration lease granted' in r[0] for r in self.sup.db.execute('SELECT message FROM events')), 1)
        self.sup.upd('T2', base_sha=base, integration_phase='checked')

        merged = []
        def gh(*args):
            if args[:2] == ('repo', 'view'):
                return 0, json.dumps({'isPrivate': True}), ''
            if args[:2] == ('pr', 'merge'):
                merged.append(args[2])
            return 0, '', ''
        def done(task, pr):
            self.sup.upd(task['id'], state='done')
        pr = lambda branch: {'number': int(branch[-1]), 'state': 'OPEN', 'headRefOid': sha, 'url': 'u'}
        with patch.object(self.sup, 'find_pr', side_effect=pr), patch.object(self.sup, 'fetch', return_value=base), \
                patch.object(self.sup, 'git', side_effect=lambda cwd, *a, **k: sha if a[0] == 'rev-parse' else '') as git, \
                patch.object(self.sup, 'gh', side_effect=gh), \
                patch.object(self.sup, 'integration_checks', return_value=(True, [])) as checks, \
                patch.object(self.sup, 'verify_and_done', side_effect=done):
            self.sup.integrate_one()
            self.assertEqual(merged, ['2'])
            checks.assert_called_once()
            t1 = self.sup.task('T1')
            self.assertEqual((t1['state'], t1['integration_phase']), ('integrating', 'checked'))
            self.assertFalse(any(c.args[1] == 'push' and 'b-T1' in c.args[3] for c in git.call_args_list))
            waits = [r[0] for r in self.sup.db.execute("SELECT message FROM events WHERE task_id='T1'")]
            self.assertEqual(sum('merge waits for the integration lease of T2' in m for m in waits), 1)
            self.sup.integrate_one()
            self.assertIn('integration lease ended (merged); other merges resume', [r[0] for r in self.sup.db.execute(
                "SELECT message FROM events WHERE task_id='T2'")])
            self.assertEqual(merged, ['2', '1'])
        self.assertIsNone(self.sup.active_lease())

        self.sup.upd('T1', state='approved', integration_phase=None, base_sha=base)
        with patch.object(self.sup, 'git', side_effect=stale_git), patch.object(self.sup, 'run_checks', return_value=None):
            for main in ('3' * 40, '4' * 40):
                self.sup.reconcile_stale(self.sup.task('T1'), main)
            self.assertEqual(self.sup.integration_lease_status()['task'], 'T1')
            self.sup.db.execute("UPDATE settings SET value=json_set(value, '$.active_seconds', 3600) WHERE key='integration_lease'")
            self.sup.db.commit()
            self.sup.settle_integration_lease()
            self.assertIsNone(self.sup.active_lease())
            self.assertIn('integration lease ended (expired', self.last_event())
        with patch.object(self.sup, 'git', side_effect=stale_git), patch.object(self.sup, 'run_checks', return_value=(True, [])), \
                patch.object(self.sup, 'approval_survives', return_value=True):
            for main in ('5' * 40, '6' * 40, '7' * 40):
                self.sup.reconcile_stale(self.sup.task('T1'), main)
                task = self.sup.task('T1')
                self.assertEqual((task['state'], task['integration_attempt'], task['approved_sha']), ('approved', 0, sha))
                if main == '5' * 40:
                    self.assertIsNone(self.sup.integration_lease_status())
        self.assertEqual(self.sup.integration_lease_status()['task'], 'T1')

    def test_protected_and_project_config_paths_are_refused_in_both_modes(self):
        git, base, job = self.candidate_repo()
        (self.work / 'tools').mkdir()
        (self.work / 'tools/autopilot.py').write_text('changed\n')
        claim = [{'path': 'tools/autopilot.py', 'reason': 'Needed.'}]
        directory = Path(job['job_dir'])
        def validate(extensions):
            runner.write_json(directory / 'schema.json', runner.BUILD_SCHEMA if extensions is None else runner.DECLARED_BUILD_SCHEMA)
            runner.write_json(directory / 'scope-extensions.json', extensions or [])
            return self.sup.validate_and_commit(self.sup.task('T1'), directory, job['id'])
        for mode, extensions in (('strict', None), ('declared', claim)):
            self.sup.cfg.ownership_mode = mode
            ok, kind, detail, _ = validate(extensions)
            self.assertEqual((ok, kind), (False, 'ownership'), mode)
            self.assertIn('tools/autopilot.py: protected path', detail)
        (self.work / 'tools/autopilot.py').unlink()
        (self.work / 'autopilot').mkdir()
        (self.work / 'autopilot/config.json').write_text('{}\n')
        with patch.object(self.sup, 'project_config_paths', return_value=['autopilot/config.json']):
            ok, kind, detail, _ = validate([{'path': 'autopilot/config.json', 'reason': 'Wire it.'}])
        self.assertEqual((ok, kind), (False, 'ownership'))
        self.assertIn('autopilot/config.json: the project config is never a scope extension', detail)
        (self.work / 'autopilot/config.json').unlink()
        (self.work / 'lib').mkdir()
        (self.work / 'lib/caller.py').write_text('x = 1\n')
        self.sup.upd('T2', owned_paths=['lib/'])
        ok, kind, detail, _ = validate([{'path': 'lib/caller.py', 'reason': 'Caller.'}])
        self.assertEqual((ok, kind), (False, 'ownership'))
        self.assertIn('lib/caller.py: owned by unfinished task T2', detail)
        self.assertEqual(git('rev-parse', 'HEAD'), base)

    def test_candidate_adding_a_worker_secret_value_is_not_pushed(self):
        _, value = self.configure_worker_secrets()
        repo = self.root / 'secret-repo'
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Unit Test')
        git('config', 'user.email', 'unit@example.invalid')
        (repo / 'a.txt').write_text('clean\n')
        git('add', '.')
        git('commit', '-qm', 'base')
        base = git('rev-parse', 'HEAD')
        (repo / 'a.txt').write_text('clean\nstill clean\n')
        git('commit', '-qam', 'clean change')
        clean = git('rev-parse', 'HEAD')
        (repo / 'fixture.env').write_text('KEY=%s\n' % value)
        git('add', '.')
        git('commit', '-qm', 'leak')
        self.assertFalse(self.sup.pushes_worker_secret(str(repo), base, clean))
        self.assertTrue(self.sup.pushes_worker_secret(str(repo), base, git('rev-parse', 'HEAD')))

    def test_find_pr_ignores_pull_requests_from_forks(self):
        prs = [{'number': 9, 'state': 'OPEN', 'headRefOid': 'f' * 40, 'isCrossRepository': True},
               {'number': 3, 'state': 'MERGED', 'headRefOid': 'a' * 40, 'isCrossRepository': False}]
        with patch.object(self.sup, 'gh', return_value=(0, json.dumps(prs), '')):
            self.assertEqual(self.sup.find_pr('autopilot/T1-b1')['number'], 3)
