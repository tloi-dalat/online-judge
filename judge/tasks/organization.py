from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from celery import shared_task
from django.conf import settings

from judge.models import Organization, OrganizationMonthlyUsage
from judge.utils.celery import Progress
from judge.utils.organization import archived_problems_queryset
from judge.utils.problem_archive import restore_problem_from_archive

logger = structlog.get_logger(__name__)


@shared_task(bind=True)
def restore_organization_archived_problems(self, organization_id):
    organization = Organization.objects.get(id=organization_id)
    problems = archived_problems_queryset(organization).select_related('data_files')
    total = problems.count()
    if total == 0:
        logger.info('organization archived problems restore skipped', org_id=organization.id,
                    org_slug=organization.slug, total=0)
        return {'total': 0, 'restored': 0, 'failed': 0}

    restored, failed = 0, 0
    with Progress(self, total) as p:
        for i, problem in enumerate(problems.iterator(), 1):
            if restore_problem_from_archive(problem):
                restored += 1
            else:
                failed += 1
                logger.error('organization archived problem restore failed', org_id=organization.id,
                             org_slug=organization.slug, problem_id=problem.id, problem_code=problem.code)
            if i % 5 == 0:
                p.done = i

    organization.notice = ''
    organization.save(update_fields=['notice'])
    logger.info('organization archived problems restored', org_id=organization.id, org_slug=organization.slug,
                total=total, restored=restored, failed=failed)
    return {'total': total, 'restored': restored, 'failed': failed}


@shared_task
def organization_monthly_reset():
    # Get first day of last month
    current_date = datetime.now(ZoneInfo(settings.CELERY_TIMEZONE)).date()
    month_start = (current_date.replace(day=1) - timedelta(days=1)).replace(day=1)

    organizations = Organization.objects.filter(current_consumed_credit__gt=0)

    for org in organizations:
        usage = OrganizationMonthlyUsage(
            organization=org,
            time=month_start,
            consumed_credit=org.current_consumed_credit,
        )
        usage.save()
        org.free_credit = org.monthly_free_credit_limit
        org.current_consumed_credit = 0
        org.save()
        logger.info('organization monthly credit reset', org_id=org.id, org_slug=org.slug,
                    consumed_credit=usage.consumed_credit, month_start=month_start.isoformat())

    print('Reset monthly credit for all organizations')
