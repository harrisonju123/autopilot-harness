import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'harness'))
import continuous
import intake

PLANNER = {
    'milestones': ['match-laboratory'],
    'allowed_roots': ['apps/web/', 'packages/engine/'],
    'brief': 'Propose the next bounded milestone from verified evidence.',
}
DIRECTION = 'Make the phase labs playable in the browser.\nKeep the factory automation running.'


def assignment(tid='D0001-01'):
    return {'id': tid, 'title': 'Render the phase lab in the browser', 'provider': 'codex', 'depends_on': [],
            'owned_paths': ['apps/web/labs/'],
            'acceptance': ['Riley: "Make the phase labs playable in the browser." The lab renders and plays.']}


def proposal(records=('D1',), tasks=None, question='', default='', assumed=False, answers=()):
    return {'records': list(records), 'direction': 'Phase labs become playable browser screens next.',
            'question': question, 'default': default, 'assumed': assumed, 'answers': list(answers),
            'tasks': [assignment()] if tasks is None else tasks}


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autopilot-intake-test-')
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {'AUTOPILOT_HOME': str(self.root / 'home')})
        self.env.start()
        self.config = self.root / 'config.json'
        self.write_config()
        (self.root / 'tasks.json').write_text(json.dumps([dict(assignment('F001'), owned_paths=['packages/engine/'])]))
        self.sup = continuous.ContinuousSupervisor(self.config)
        self.sup.init()
        self.inbox = self.root / 'home/inbox/test'

    def tearDown(self):
        self.sup.close()
        self.env.stop()
        self.tmp.cleanup()

    def write_config(self, **extra):
        self.config.write_text(json.dumps(dict({
            'project': 'test', 'repo': str(self.root / 'repo'), 'github_repo': 'owner/test', 'base_branch': 'main',
            'worktree_root': str(self.root / 'trees'), 'state_dir': str(self.root / 'state'), 'guard': '/bin/true',
            'providers': {'codex': {'executable': '/bin/true'}, 'claude': {'executable': '/bin/true'}},
            'checks': [], 'billing': 'subscription-login-only', 'api_fallback': False, 'mac_notifications': True,
            'protected_paths': ['docs/PRODUCT.md'], 'planner': PLANNER,
        }, **extra)))

    def directions(self):
        return [dict(r) for r in self.sup.db.execute('SELECT * FROM directions ORDER BY id')]

    def drop(self, name, text):
        self.inbox.mkdir(parents=True, exist_ok=True)
        path = self.inbox / name
        path.write_text(text)
        os.utime(path, (1, 1))
        return path

    def import_record(self, value, tid='DIR-0001'):
        sha = 'a' * 40
        self.sup.upd(tid, state='done', approved_sha=sha, reviewed_sha=sha, candidate_sha=sha)
        with patch.object(self.sup, 'fetch', return_value='b' * 40), \
                patch.object(self.sup, 'git', return_value=json.dumps(value)):
            self.sup.import_direction_records()

    def test_cli_tell_records_once_and_queues_a_receipt_notification(self):
        for _ in range(2):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(continuous.main(['--config', str(self.config), 'tell', DIRECTION]), 0)
        self.assertIn('already recorded as D1', out.getvalue())
        rows = self.directions()
        self.assertEqual([(r['source'], r['text'], r['state']) for r in rows], [('tell', DIRECTION, 'received')])
        notices = [r[0] for r in self.sup.db.execute("SELECT value FROM settings WHERE key LIKE 'notice_pending:%'")]
        self.assertEqual(len(notices), 1)
        self.assertTrue(notices[0].startswith('DIRECTION: received D1 via tell'))

    def test_inbox_files_record_once_and_move_to_processed(self):
        self.drop('note.md', DIRECTION)
        self.drop('phone.txt', 'Prioritize the weekly loop.')
        self.drop('lab-feedback.json', json.dumps({'lab': 'passing', 'fun': 2}))
        self.drop('photo.png', 'not a direction')
        self.drop('.note.md.icloud', 'placeholder')
        fresh = self.inbox / 'still-syncing.txt'
        fresh.write_text('half written')
        intake.scan_inbox(self.sup)
        intake.scan_inbox(self.sup)
        rows = self.directions()
        self.assertEqual(sorted((r['origin'], r['source']) for r in rows),
                         [('lab-feedback.json', 'lab_export'), ('note.md', 'file'), ('phone.txt', 'file')])
        self.assertEqual(sorted(p.name for p in self.inbox.iterdir()),
                         ['.note.md.icloud', 'photo.png', 'processed', 'processing', 'still-syncing.txt'])
        self.assertEqual(len(list((self.inbox / 'processed').iterdir())), 3)
        self.drop('note.md', DIRECTION)
        intake.scan_inbox(self.sup)
        self.assertEqual(len(self.directions()), 3)
        self.assertEqual(len(list((self.inbox / 'processed').iterdir())), 4)
        self.assertFalse((self.inbox / 'note.md').exists())

    def test_work_request_yields_a_record_task_and_an_imported_proposal(self):
        intake.tell(self.sup, DIRECTION)
        self.sup.intake_directions()
        self.sup.intake_directions()
        record = self.sup.task('DIR-0001')
        self.assertEqual(record['state'], 'queued')
        self.assertEqual(record['owned_paths'], ['docs/FEEDBACK.md', 'docs/plans/direction-0001.json'])
        self.assertTrue(any(DIRECTION in a for a in record['acceptance']))
        self.assertEqual(self.sup.reviewer_for(record), 'claude')
        self.assertNotIn('DIR-0001', [t['id'] for t in self.sup.planning_backlog(self.sup.tasks())])
        self.assertEqual(self.sup.build_candidates('codex')[0]['id'], 'DIR-0001')

        intake.tell(self.sup, 'Second direction while the first is being recorded.')
        self.sup.intake_directions()
        self.assertIsNone(self.sup.task('DIR-0002'))

        tree = self.root / 'tree'
        (tree / 'docs/plans').mkdir(parents=True)
        (tree / 'docs/plans/direction-0001.json').write_text(json.dumps(proposal()))
        (tree / 'docs/FEEDBACK.md').write_text('## Operator direction (D1)\n\n> Make the phase labs playable in the browser.\n')
        self.sup.upd('DIR-0001', build_worktree=str(tree))
        with patch.object(continuous.core.Supervisor, 'validate_and_commit', return_value=(True, None, None, {})) as commit:
            result = self.sup.validate_and_commit(self.sup.task('DIR-0001'), tree)
            self.assertEqual(result[1], 'direction_validation')
            self.assertIn('first: Keep the factory automation running.', result[2])
            commit.assert_not_called()
            (tree / 'docs/FEEDBACK.md').write_text('## Operator direction (D1)\n\n> ' + DIRECTION.replace('\n', '\n> ') + '\n')
            self.assertTrue(self.sup.validate_and_commit(self.sup.task('DIR-0001'), tree)[0])

        self.import_record(proposal())
        self.import_record(proposal())
        self.assertEqual(self.sup.task('D0001-01')['state'], 'queued')
        self.assertEqual([r['state'] for r in self.directions()], ['recorded', 'received'])
        events = [r[0] for r in self.sup.db.execute("SELECT message FROM events WHERE message LIKE 'DIRECTION: recorded%'")]
        self.assertEqual(events, ['DIRECTION: recorded D1 in docs/FEEDBACK.md; queued D0001-01'])
        self.sup.intake_directions()
        self.assertEqual([r['task_id'] for r in self.directions()], ['DIR-0001', 'DIR-0002'])

    def test_ambiguous_direction_asks_once_and_the_answer_clears_it(self):
        intake.tell(self.sup, 'Make it feel better.')
        self.sup.intake_directions()
        ask = proposal(question='Which screen should feel better first?', default='The weekly loop match screen.')
        with self.assertRaisesRegex(ValueError, 'cannot queue work'):
            intake.validate_proposal(ask, ['D1'], set(), False, lambda tasks: tasks)
        with self.assertRaisesRegex(ValueError, 'not enabled'):
            intake.validate_proposal(dict(ask, assumed=True), ['D1'], set(), False, lambda tasks: tasks)
        self.import_record(dict(ask, tasks=[]))
        questions = self.sup.status_data()['questions']
        self.assertIn({'task': 'DIR-0001', 'question': 'Which screen should feel better first? '
                       'Recommended default: The weekly loop match screen.'}, questions)
        self.assertIsNone(self.sup.task('D0001-01'))

        intake.tell(self.sup, 'The weekly loop match screen, yes.')
        self.sup.intake_directions()
        self.import_record(proposal(records=['D2'], tasks=[assignment('D0002-01')], answers=['DIR-0001']), 'DIR-0002')
        self.assertEqual(self.sup.task('D0002-01')['state'], 'queued')
        self.assertEqual(intake.open_questions(self.sup), {})

    def test_assume_low_risk_decisions_applies_the_default_provisionally(self):
        self.write_config(assume_low_risk_decisions=True)
        self.sup.close()
        self.sup = continuous.ContinuousSupervisor(self.config)
        self.sup.open_db()
        intake.tell(self.sup, 'Make it feel better.')
        self.sup.intake_directions()
        self.import_record(proposal(question='Which screen first?', default='The weekly loop match screen.', assumed=True))
        self.assertEqual(self.sup.task('D0001-01')['state'], 'queued')
        self.assertIn('assumed, revisit: Which screen first?',
                      [q['question'] for q in self.sup.status_data()['questions']][-1])

    def test_superseded_record_task_releases_its_directions(self):
        intake.tell(self.sup, DIRECTION)
        self.sup.intake_directions()
        self.sup.operator_task('supersede', 'DIR-0001', 'Rewording the direction', ['F001'])
        self.sup.intake_directions()
        self.assertEqual(self.directions()[0]['task_id'], 'DIR-0002')

    def test_protected_decision_file_asks_once_and_queues_nothing(self):
        self.sup.cfg.raw['decision_file'] = 'docs/PRODUCT.md'
        intake.tell(self.sup, DIRECTION)
        self.sup.intake_directions()
        self.sup.intake_directions()
        self.assertIsNone(self.sup.task('DIR-0001'))
        blocked = self.sup.db.execute("SELECT COUNT(*) FROM events WHERE message LIKE 'BLOCKED: directions%'").fetchone()[0]
        self.assertEqual(blocked, 1)

    def test_project_without_planner_proposes_unprotected_work(self):
        del self.sup.cfg.raw['planner']
        intake.tell(self.sup, DIRECTION)
        self.sup.intake_directions()
        self.assertTrue(any('outside the protected paths docs/PRODUCT.md' in a
                            for a in self.sup.task('DIR-0001')['acceptance']))
        protected = dict(assignment(), owned_paths=['docs/PRODUCT.md'])
        with self.assertRaisesRegex(ValueError, 'protected'):
            self.sup.direction_validator(self.sup.tasks(), 1)([protected])
        self.import_record(proposal())
        self.assertEqual(self.sup.task('D0001-01')['state'], 'queued')

    def test_inbox_write_during_recording_stays_discoverable(self):
        self.drop('note.md', 'First version.')
        original = intake.record

        def replace_source(*args):
            (self.inbox / 'note.md').write_text('Second version.')
            return original(*args)
        with patch.object(intake, 'record', side_effect=replace_source):
            intake.scan_inbox(self.sup)
        self.assertEqual((self.inbox / 'note.md').read_text(), 'Second version.')
        self.assertEqual([p.read_text() for p in (self.inbox / 'processed').iterdir()], ['First version.'])
        os.utime(self.inbox / 'note.md', (1, 1))
        intake.scan_inbox(self.sup)
        self.assertEqual([r['text'] for r in self.directions()], ['First version.', 'Second version.'])

    def test_claimed_file_changed_while_recording_is_recorded_again(self):
        self.drop('note.md', 'First version.')
        original = intake.record

        def append_to_claim(*args):
            claim = next((self.inbox / intake.CLAIM_DIR).iterdir())
            with open(claim, 'a') as handle:
                handle.write(' And more.')
            os.utime(claim, (1, 2))
            return original(*args)
        with patch.object(intake, 'record', side_effect=append_to_claim):
            intake.scan_inbox(self.sup)
        intake.scan_inbox(self.sup)
        self.assertEqual([r['text'] for r in self.directions()], ['First version.', 'First version. And more.'])
        self.assertEqual(sorted(p.read_text() for p in (self.inbox / 'processed').iterdir()),
                         ['First version. And more.'])
        self.assertEqual(list((self.inbox / intake.CLAIM_DIR).iterdir()), [])

    def test_same_size_rewrite_with_restored_mtime_is_recorded_again(self):
        claimed = self.drop('note.md', 'Ship phase labs.')
        original = intake.record

        def rewrite_claim(*args):
            claim = next((self.inbox / intake.CLAIM_DIR).iterdir())
            info = claim.stat()
            with open(claim, 'r+') as handle:
                handle.write('Stop phase labs.')
            os.utime(claim, ns=(info.st_atime_ns, info.st_mtime_ns))
            return original(*args)
        with patch.object(intake, 'record', side_effect=rewrite_claim):
            intake.scan_inbox(self.sup)
        intake.scan_inbox(self.sup)
        self.assertFalse(claimed.exists())
        self.assertEqual([r['text'] for r in self.directions()], ['Ship phase labs.', 'Stop phase labs.'])
        self.assertEqual([p.read_text() for p in (self.inbox / 'processed').iterdir()], ['Stop phase labs.'])

    def test_processed_file_written_after_recording_is_recorded_again(self):
        self.drop('note.md', 'First version.')
        intake.scan_inbox(self.sup)
        processed = next((self.inbox / 'processed').iterdir())
        with open(processed, 'a') as handle:
            handle.write(' Late sync.')
        os.utime(processed, (1, 1))
        intake.scan_inbox(self.sup)
        intake.scan_inbox(self.sup)
        self.assertEqual([r['text'] for r in self.directions()], ['First version.', 'First version. Late sync.'])
        self.assertEqual([p.read_text() for p in (self.inbox / 'processed').iterdir()], ['First version. Late sync.'])
        self.assertEqual(list((self.inbox / intake.CLAIM_DIR).iterdir()), [])

    def test_every_direction_is_quoted_in_full(self):
        long_text = '\n'.join('Line %d of a long direction about the phase labs.' % n for n in range(90))
        self.assertGreater(len(long_text), 4000)
        rows = [{'id': 1, 'at': 0, 'source': 'tell', 'origin': None, 'text': long_text},
                {'id': 2, 'at': 0, 'source': 'lab_export', 'origin': 'lab.json', 'text': json.dumps({'lab': 'passing', 'fun': 2})}]
        problems = intake.verbatim_problems('## Operator direction (D1)\n## Lab (D2)\n' + long_text, rows)
        self.assertEqual(len(problems), 2)
        quoted = '(D1) (D2)\n' + '\n'.join('> ' + line for line in long_text.splitlines()) + '\n> ' + rows[1]['text']
        self.assertEqual(intake.verbatim_problems(quoted, rows), [])
        self.assertIn(long_text, intake.record_acceptance('Riley', 1, rows, 'docs/FEEDBACK.md', False, 'anywhere',
                                                          ['codex'], {}, '{}')[-2])

    def test_oversized_directions_are_rejected_not_truncated(self):
        with self.assertRaisesRegex(continuous.core.SupervisorError, 'Split it'):
            intake.tell(self.sup, 'x' * (intake.MAX_DIRECTION_CHARS + 1))
        self.drop('long.md', 'x' * (intake.MAX_DIRECTION_CHARS + 1))
        intake.scan_inbox(self.sup)
        self.assertEqual(self.directions(), [])
        self.assertEqual([p.name for p in (self.inbox / 'rejected').iterdir()], ['long.md'])


if __name__ == '__main__':
    unittest.main()
