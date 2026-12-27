import time
from collections import defaultdict
from math import e

import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models import Case, Count, ExpressionWrapper, F, When
from django.db.models.fields import FloatField
from django.utils import timezone
from django.utils.translation import gettext_noop

from judge.models import ContestParticipation, ContestProblem, ContestSubmission, Problem, Submission, \
    SubmissionTestCase

__all__ = [
    'blocked_editorial_problem_ids', 'contest_completed_ids', 'get_result_data', 'is_editorial_blocked_by_contest',
    'user_completed_ids', 'user_editable_ids', 'user_tester_ids',
]

logger = structlog.get_logger(__name__)


def blocked_editorial_contest_ids(profile):
    if profile is None:
        return set()
    now = timezone.now()
    contests = {
        participation.contest_id: participation.contest
        for participation in ContestParticipation.objects.filter(
            user=profile,
            virtual=ContestParticipation.LIVE,
            contest__start_time__lte=now,
            contest__end_time__gte=now,
        ).select_related('contest')
        if not participation.pre_registered
    }
    if profile.current_contest is not None:
        contests[profile.current_contest.contest_id] = profile.current_contest.contest
    return {contest_id for contest_id, contest in contests.items() if not contest.is_editable_by(profile.user)}


def blocked_editorial_problem_ids(profile):
    contest_ids = blocked_editorial_contest_ids(profile)
    if not contest_ids:
        return set()
    problem_ids = set(ContestProblem.objects.filter(contest_id__in=contest_ids).values_list('problem_id', flat=True))
    return problem_ids - user_editable_ids(profile, problem_ids)


def is_editorial_blocked_by_contest(problem, profile):
    contest_ids = blocked_editorial_contest_ids(profile)
    if not contest_ids or problem.is_editable_by(profile.user):
        return False
    return ContestProblem.objects.filter(problem=problem, contest_id__in=contest_ids).exists()


def user_tester_ids(profile, problem_ids):
    return set(Problem.testers.through.objects.filter(profile=profile, problem_id__in=problem_ids)
               .values_list('problem_id', flat=True))


def user_editable_ids(profile, problem_ids):
    return set(Problem.get_editable_problems(profile.user).filter(id__in=problem_ids).values_list('id', flat=True))


def contest_completed_ids(participation):
    key = 'contest_complete:%d' % participation.id
    result = cache.get(key)
    if result is None:
        result = set(participation.submissions.filter(submission__result='AC')
                     .values_list('problem__problem_id', flat=True).distinct())
        cache.set(key, result, 86400)
    return result


def user_completed_ids(profile):
    key = 'user_complete:%d' % profile.id
    result = cache.get(key)
    if result is None:
        result = set(Submission.objects.filter(user=profile, result='AC')
                     .values_list('problem_id', flat=True).distinct())
        cache.set(key, result, 86400)
    return result


def contest_attempted_ids(participation):
    key = 'contest_attempted:%s' % participation.id
    result = cache.get(key)
    if result is None:
        result = set(participation.submissions.values_list('problem__problem_id', flat=True).distinct())
        cache.set(key, result, 86400)
    return result


def user_attempted_ids(profile):
    key = 'user_attempted:%s' % profile.id
    result = cache.get(key)
    if result is None:
        result = set(profile.submission_set.values_list('problem_id', flat=True).distinct())
        cache.set(key, result, 86400)
    return result


def _get_result_data(results):
    return {
        'categories': [
            # Using gettext_noop here since this will be tacked into the cache, so it must be language neutral.
            # The caller, SubmissionList.get_result_data will run gettext on the name.
            {'code': 'AC', 'name': gettext_noop('Accepted'), 'count': results['AC']},
            {'code': 'PAC', 'name': gettext_noop('Partial'), 'count': results['PAC']},
            {'code': 'WA', 'name': gettext_noop('Wrong'), 'count': results['WA']},
            {'code': 'CE', 'name': gettext_noop('Compile Error'), 'count': results['CE']},
            {'code': 'TLE', 'name': gettext_noop('Timeout'), 'count': results['TLE']},
            {'code': 'ERR', 'name': gettext_noop('Error'),
             'count': results['MLE'] + results['OLE'] + results['IR'] + results['RTE'] + results['AB'] + results['IE']},
        ],
        'total': sum(results.values()),
    }


def get_result_data(*args, **kwargs):
    if args:
        submissions = args[0]
        if kwargs:
            raise ValueError("Can't pass both queryset and keyword filters")
    else:
        submissions = Submission.objects.filter(**kwargs) if kwargs is not None else Submission.objects
    raw = submissions.values('result').annotate(count=Count('result')).values_list('result', 'count')
    return _get_result_data(defaultdict(int, raw))


def hot_problems(duration, limit):
    # update by `update_hot_problems` celery task
    return cache.get('hot_problems:%d:%d' % (duration.total_seconds(), limit), [])


def refresh_hot_problems(duration, limit):
    start = time.monotonic()
    cache_key = 'hot_problems:%d:%d' % (duration.total_seconds(), limit)
    qs = Problem.get_public_problems() \
                .filter(submission__date__gt=timezone.now() - duration, points__gt=0)
    qs0 = qs.annotate(k=Count('submission__user', distinct=True)).order_by('-k').values_list('k', flat=True)

    if not qs0:
        cache.set(cache_key, [], 30 * 60)
        logger.info('hot problems refreshed, none found', duration_s=duration.total_seconds(), limit=limit)
        return
    # make this an aggregate
    mx = float(qs0[0])

    qs = qs.annotate(unique_user_count=Count('submission__user', distinct=True))
    # fix braindamage in excluding CE
    qs = qs.annotate(submission_volume=Count(Case(
        When(submission__result='AC', then=1),
        When(submission__result='PAC', then=1),
        When(submission__result='WA', then=1),
        When(submission__result='IR', then=1),
        When(submission__result='RTE', then=1),
        When(submission__result='TLE', then=1),
        When(submission__result='OLE', then=1),
        output_field=FloatField(),
    )))
    qs = qs.annotate(ac_volume=Count(Case(
        When(submission__result='AC', then=1),
        output_field=FloatField(),
    )))
    qs = qs.filter(unique_user_count__gt=max(mx / 3.0, 1))

    qs = qs.annotate(ordering=ExpressionWrapper(
        0.5 * F('points') * (0.4 * F('ac_volume') / F('submission_volume') + 0.6 * F('ac_rate')) +
        100 * e ** (F('unique_user_count') / mx), output_field=FloatField(),
    )).order_by('-ordering').defer('description')[:limit]

    cache.set(cache_key, qs, 30 * 60)
    logger.info('hot problems refreshed', duration_s=duration.total_seconds(), limit=limit,
                refresh_duration_ms=round((time.monotonic() - start) * 1000, 1))


@transaction.atomic
def fast_delete_problem(problem: Problem):
    # Deliberately skips point recalculation and contest result recomputation during cascade deletion.
    from django.db.models.signals import post_delete
    from judge.signals import contest_submission_delete, submission_delete

    start = time.monotonic()
    problem_id, problem_code = problem.id, problem.code
    logger.info('fast deleting problem', problem_id=problem_id, problem_code=problem_code)
    post_delete.disconnect(submission_delete, sender=Submission)
    post_delete.disconnect(contest_submission_delete, sender=ContestSubmission)
    try:
        SubmissionTestCase.objects.filter(submission__problem=problem).delete()
        problem.delete()
        logger.info('problem fast deleted', problem_id=problem_id, problem_code=problem_code,
                    duration_ms=round((time.monotonic() - start) * 1000, 1))
    finally:
        post_delete.connect(submission_delete, sender=Submission)
        post_delete.connect(contest_submission_delete, sender=ContestSubmission)
