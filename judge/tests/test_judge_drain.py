from django.test import SimpleTestCase

from judge.bridge.judge_handler import JudgeHandler
from judge.bridge.judge_list import JudgeList
from judge.judge_priority import DEFAULT_PRIORITY
from judge.tests.test_judge_list import MockJudge


class DrainableJudge(MockJudge):
    on_drain = JudgeHandler.on_drain

    def __init__(self, name, judges):
        super().__init__(name)
        self.judges = judges
        self.sent = []

    def send(self, data):
        self.sent.append(data)


class JudgeDrainTestCase(SimpleTestCase):
    def setUp(self):
        self.judges = JudgeList()
        self.draining = DrainableJudge('draining', self.judges)
        self.other = MockJudge('other')
        self.judges.register(self.draining)
        self.judges.register(self.other)

    def submit(self, id):
        self.judges.judge(id, 'problem', 'storage', 'lang', 'source', None, DEFAULT_PRIORITY)

    def test_drain_is_acknowledged(self):
        self.draining.on_drain({'name': 'drain'})

        self.assertTrue(self.draining.is_disabled)
        self.assertEqual(self.draining.sent, [{'name': 'drain-acknowledged'}])

    def test_drained_judge_gets_no_new_submissions(self):
        self.draining.on_drain({'name': 'drain'})

        self.submit(1)
        self.submit(2)

        self.assertEqual(self.draining.submissions, [])
        self.assertEqual(self.other.submissions, [1])
        self.assertIn(2, self.judges.node_map)

    def test_drained_judge_finishing_its_submission_gets_no_queued_work(self):
        self.draining._working = 1
        self.judges.submission_map[1] = self.draining
        self.other._working = 2
        self.judges.submission_map[2] = self.other
        self.draining.on_drain({'name': 'drain'})
        self.submit(3)

        self.judges.on_judge_free(self.draining, 1)

        self.assertEqual(self.draining.submissions, [])
        self.assertIn(3, self.judges.node_map)

        self.judges.on_judge_free(self.other, 2)

        self.assertEqual(self.other.submissions, [3])
