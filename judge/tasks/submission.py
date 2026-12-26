import time

import structlog
from celery import shared_task
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone
from django.utils.translation import gettext as _

from judge.models import Problem, Profile, Submission
from judge.utils.celery import Progress

__all__ = ('apply_submission_filter', 'rejudge_problem_filter', 'rescore_problem')

logger = structlog.get_logger(__name__)


def apply_submission_filter(queryset, id_range, languages, results):
    if id_range:
        start, end = id_range
        queryset = queryset.filter(id__gte=start, id__lte=end)
    if languages:
        queryset = queryset.filter(language_id__in=languages)
    if results:
        queryset = queryset.filter(result__in=results)
    queryset = queryset.exclude(locked_after__lt=timezone.now()) \
                       .exclude(language__is_disabled=True) \
                       .exclude(status__in=Submission.IN_PROGRESS_GRADING_STATUS)
    return queryset


@shared_task(bind=True)
def rejudge_problem_filter(self, problem_id, id_range=None, languages=None, results=None, user_id=None):
    queryset = Submission.objects.filter(problem_id=problem_id)
    queryset = apply_submission_filter(queryset, id_range, languages, results)
    user = User.objects.get(id=user_id)

    start = time.monotonic()
    rejudged = 0
    total = queryset.count()
    logger.info('rejudge problem started', problem_id=problem_id, requested_by_user_id=user_id,
                submission_count=total, id_range=id_range, languages=languages, results=results)
    with Progress(self, total) as p:
        for submission in queryset.iterator():
            submission.judge(rejudge=True, batch_rejudge=True, rejudge_user=user)
            rejudged += 1
            if rejudged % 10 == 0:
                p.done = rejudged
    logger.info('rejudge problem finished', problem_id=problem_id, requested_by_user_id=user_id,
                rejudged_count=rejudged, duration_ms=round((time.monotonic() - start) * 1000, 1))
    return rejudged


@shared_task(bind=True)
def rescore_problem(self, problem_id):
    problem = Problem.objects.get(id=problem_id)
    submissions = Submission.objects.filter(problem_id=problem_id)
    start = time.monotonic()
    logger.info('rescore problem started', problem_id=problem_id, problem_code=problem.code)

    with Progress(self, submissions.count(), stage=_('Modifying submissions')) as p:
        rescored = 0
        for submission in submissions.iterator():
            submission.points = round(submission.case_points / submission.case_total
                                      if submission.case_total else 0, 3) * problem.points
            if not problem.partial and submission.points < problem.points:
                submission.points = 0
            submission.save(update_fields=['points'])
            submission.update_contest()
            rescored += 1
            if rescored % 10 == 0:
                p.done = rescored

    with Progress(self, submissions.values('user_id').distinct().count(), stage=_('Recalculating user points')) as p:
        users = 0
        profiles = Profile.objects.filter(id__in=submissions.values_list('user_id', flat=True).distinct())
        for profile in profiles.iterator():
            profile._updating_stats_only = True
            profile.calculate_points()
            cache.delete('user_complete:%d' % profile.id)
            cache.delete('user_attempted:%d' % profile.id)
            users += 1
            if users % 10 == 0:
                p.done = users
    logger.info('rescore problem finished', problem_id=problem_id, problem_code=problem.code,
                rescored_count=rescored, user_count=users, duration_ms=round((time.monotonic() - start) * 1000, 1))
    return rescored
