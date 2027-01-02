import structlog
from django.core.management.base import BaseCommand

from judge.models import Problem, ProblemGroup, ProblemType

logger = structlog.get_logger(__name__)


class Command(BaseCommand):
    help = 'create an empty problem'

    def add_arguments(self, parser):
        parser.add_argument('code', help='problem code')
        parser.add_argument('name', help='problem title')
        parser.add_argument('body', help='problem description')
        parser.add_argument('type', help='problem type')
        parser.add_argument('group', help='problem group')
        parser.add_argument('time_limit', type=float, help='time limit in seconds')
        parser.add_argument('memory_limit', type=int, help='memory limit in kilobytes')
        parser.add_argument('points', type=float, help='problem points')

    def handle(self, *args, **options):
        problem = Problem()
        problem.code = options['code']
        problem.name = options['name']
        problem.description = options['body']
        problem.group = ProblemGroup.objects.get(name=options['group'])
        problem.time_limit = options['time_limit']
        problem.memory_limit = options['memory_limit']
        problem.points = options['points']
        problem.save()
        problem.types.set([ProblemType.objects.get(name=options['type'])])
        logger.info('problem created', problem_id=problem.id, problem_code=problem.code)
