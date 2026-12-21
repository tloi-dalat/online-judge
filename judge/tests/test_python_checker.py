from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from judge.bridge.judge_handler import JudgeHandler
from judge.models import Language, Problem, ProblemData, ProblemGroup, ProblemTestCase, Profile, Submission
from judge.utils.problem_data import ProblemDataCompiler, ProblemDataError
from judge.views.problem_data import ProblemDataForm


PYTHON_ARGS = '{"files": "checker.py", "lang": "PY", "type": "python"}'


class PythonCheckerTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.superuser = user_model.objects.create_superuser(username='root', password='pw')
        cls.editor = user_model.objects.create_user(username='editor', password='pw')
        group = ProblemGroup.objects.create(name='group', full_name='Group')
        cls.problem = Problem.objects.create(code='pychk', name='Python checker', description='', group=group,
                                             time_limit=1, memory_limit=65536, points=1)

    def make_form(self, user, data, files=None, instance=None):
        form_data = {
            'problem-data-grader': 'standard',
            'problem-data-checker': 'standard',
            'problem-data-checker_args': '',
            'problem-data-checker_type': 'default',
        }
        form_data.update({'problem-data-' + key: value for key, value in data.items()})
        form_files = {'problem-data-' + key: value for key, value in (files or {}).items()}
        return ProblemDataForm(data=form_data, files=form_files, prefix='problem-data', user=user,
                               instance=instance or ProblemData.objects.get_or_create(problem=self.problem)[0])

    def checker_file(self, name='checker.py'):
        return {'custom_checker': SimpleUploadedFile(name, b'def check(*args, **kwargs):\n    return True\n')}

    def python_data(self, checker_file='pychk/checker.py'):
        return ProblemData.objects.create(problem=self.problem, checker='bridged', custom_checker=checker_file,
                                          checker_args=PYTHON_ARGS)

    def python_form_data(self, **kwargs):
        return {'checker': 'bridged', 'checker_type': 'python', 'checker_args': PYTHON_ARGS, **kwargs}

    def test_python_is_last_custom_checker_type(self):
        form = self.make_form(self.superuser, {})
        self.assertEqual(form.fields['checker_type'].choices[-1][0], 'python')

    def test_superuser_can_set_python_checker(self):
        form = self.make_form(self.superuser, self.python_form_data(), self.checker_file())
        self.assertTrue(form.is_valid(), form.errors)

    def test_editor_does_not_see_python_checker_type(self):
        form = self.make_form(self.editor, self.python_form_data(), self.checker_file())
        self.assertFalse(form.is_valid())
        self.assertIn('checker_type', form.errors)

    def test_editor_cannot_upload_python_file_as_custom_checker(self):
        form = self.make_form(self.editor, {'checker': 'bridged'}, self.checker_file())
        self.assertFalse(form.is_valid())

    def test_editor_can_edit_other_fields_of_python_checker_problem(self):
        form = self.make_form(self.editor, self.python_form_data(output_limit='100'), instance=self.python_data())
        self.assertTrue(form.is_valid(), form.errors)

    def test_editor_cannot_change_python_checker_args(self):
        form = self.make_form(self.editor, self.python_form_data(checker_args='{"type": "python", "x": 1}'),
                              instance=self.python_data())
        self.assertFalse(form.is_valid())

    def test_editor_cannot_replace_python_checker_file(self):
        form = self.make_form(self.editor, self.python_form_data(), self.checker_file('other.py'),
                              instance=self.python_data())
        self.assertFalse(form.is_valid())

    def test_editor_can_switch_away_from_python_checker(self):
        form = self.make_form(self.editor, {'checker': 'standard'}, instance=self.python_data())
        self.assertTrue(form.is_valid(), form.errors)

    def test_zip_must_end_with_zip(self):
        form = self.make_form(self.superuser, {}, {'zipfile': SimpleUploadedFile('init.yml', b'PK')})
        self.assertFalse(form.is_valid())
        self.assertIn('zipfile', form.errors)

    def make_init(self, data):
        ProblemTestCase.objects.create(dataset=self.problem, order=1, type='C', input_file='1.in',
                                       output_file='1.out', points=1, is_pretest=False)
        return ProblemDataCompiler(self.problem, data, self.problem.cases.order_by('order'),
                                   ['1.in', '1.out']).make_init()

    def test_init_uses_python_checker_file(self):
        self.assertEqual(self.make_init(self.python_data())['checker'], 'checker.py')

    def test_init_rejects_python_type_without_py_file(self):
        with self.assertRaises(ProblemDataError):
            self.make_init(self.python_data('pychk/checker.cpp'))

    def test_init_rejects_py_file_without_python_type(self):
        data = ProblemData.objects.create(problem=self.problem, checker='bridged', custom_checker='pychk/checker.py',
                                          checker_args='{"files": "checker.py", "type": "testlib"}')
        with self.assertRaises(ProblemDataError):
            self.make_init(data)


class SubmissionMetaTestCase(TestCase):
    @mock.patch('judge.bridge.judge_handler._ensure_connection')
    def test_meta_has_submission_details(self, _):
        user = get_user_model().objects.create_user(username='alice', password='pw')
        profile = Profile.objects.create(user=user)
        group = ProblemGroup.objects.create(name='group', full_name='Group')
        problem = Problem.objects.create(code='meta', name='Meta', description='', group=group, time_limit=1,
                                         memory_limit=65536, points=1)
        language = Language.objects.create(key='PY', name='Python', short_name='PY', common_name='Python',
                                           ace='python', pygments='python', extension='py')
        submission = Submission.objects.create(user=profile, problem=problem, language=language)

        handler = JudgeHandler.__new__(JudgeHandler)
        handler.send = mock.Mock()
        handler.submit(submission.id, 'meta', 'PY', 'print(1)')

        meta = handler.send.call_args[0][0]['meta']
        self.assertEqual(meta['submission-id'], submission.id)
        self.assertEqual(meta['username'], 'alice')
        self.assertEqual(meta['date'], submission.date.isoformat())
