import datetime
import time

import dateutil.relativedelta
import structlog
from django.core.management.base import BaseCommand
from django.db.models import ExpressionWrapper, FloatField, Sum
from django.utils import timezone

from judge.models import Organization, OrganizationMonthlyUsage, Submission

logger = structlog.get_logger(__name__)


class Command(BaseCommand):
    help = 'backfill monthly credit usage for all organizations'

    def backfill_credit(self, org, month_start, next_month_start):
        credit_problem = (
            Submission.objects.filter(
                problem__organization=org,
                contest_object__isnull=True,
                date__gte=month_start,
                date__lt=next_month_start,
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
                date__lt=next_month_start,
            )
            .annotate(
                credit=ExpressionWrapper(
                    Sum('test_cases__time'), output_field=FloatField(),
                ),
            )
            .aggregate(Sum('credit'))['credit__sum'] or 0
        )

        usage, created = OrganizationMonthlyUsage.objects.get_or_create(
            organization=org,
            time=month_start,
        )

        usage.consumed_credit = credit_problem + credit_contest
        usage.save()
        logger.debug('organization monthly credit backfilled', organization_id=org.id,
                     month_start=month_start.isoformat(), consumed_credit=usage.consumed_credit, usage_created=created)

    def handle(self, *args, **options):
        start = datetime.datetime(2023, 6, 1, tzinfo=datetime.timezone.utc)
        logger.info('monthly credit backfill started', first_month=start.isoformat())
        run_start = time.monotonic()
        month_count = 0
        while True:
            print('Processing', start, 'at time', timezone.now())
            next_month = start + dateutil.relativedelta.relativedelta(months=+1)
            if next_month > timezone.now():
                break

            for org in Organization.objects.all():
                self.backfill_credit(org, start, next_month)
            month_count += 1

            start = next_month
        logger.info('monthly credit backfill finished', month_count=month_count,
                    duration_ms=round((time.monotonic() - run_start) * 1000, 1))
