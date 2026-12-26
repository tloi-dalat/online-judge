import time

import structlog
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import ExpressionWrapper, FloatField, Sum
from django.utils import timezone

from judge.models import Organization, Submission

logger = structlog.get_logger(__name__)


class Command(BaseCommand):
    help = 'backfill current credit usage for all organizations'

    def backfill_current_credit(self, org: Organization, month_start):
        credit_problem = (
            Submission.objects.filter(
                problem__organization=org,
                contest_object__isnull=True,
                date__gte=month_start,
            )
            .annotate(
                credit=ExpressionWrapper(
                    Sum('test_cases__time'), output_field=FloatField(),
                ),
            )
            .aggregate(Sum('credit'))['credit__sum'] or 0
        )

        credit_contest = (
            Submission.objects.filter(
                contest_object__organization=org,
                date__gte=month_start,
            )
            .annotate(
                credit=ExpressionWrapper(
                    Sum('test_cases__time'), output_field=FloatField(),
                ),
            )
            .aggregate(Sum('credit'))['credit__sum'] or 0
        )

        org.free_credit = settings.VNOJ_MONTHLY_FREE_CREDIT

        org.consume_credit(credit_problem + credit_contest)
        logger.debug('organization current credit backfilled', organization_id=org.id,
                     consumed_credit=credit_problem + credit_contest)

    def handle(self, *args, **options):
        # get current month
        start = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        print('Processing', start, 'at time', timezone.now())
        logger.info('current credit backfill started', month_start=start.isoformat())
        run_start = time.monotonic()

        org_count = 0
        for org in Organization.objects.all():
            self.backfill_current_credit(org, start)
            org_count += 1
        logger.info('current credit backfill finished', organization_count=org_count,
                    duration_ms=round((time.monotonic() - run_start) * 1000, 1))
