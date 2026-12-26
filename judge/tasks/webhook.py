import bisect
import time
from datetime import datetime, timedelta
from io import BytesIO
from typing import Dict
from zoneinfo import ZoneInfo

import structlog
from celery import shared_task
from discord_webhook import DiscordEmbed, DiscordWebhook
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db.models import F, FloatField
from django.db.models.functions import Cast


from judge.jinja2.gravatar import gravatar
from judge.models import BlogPost, Comment, Contest, Problem, Submission, Ticket, TicketMessage
from judge.utils.env import get_env_prefix

__all__ = ('on_new_ticket', 'on_new_comment', 'on_new_problem', 'on_new_contest',
           'on_new_blogpost', 'on_new_ticket_message', 'on_long_queue')

logger = structlog.get_logger(__name__)


def get_webhook_config(event_name):
    webhook = settings.DISCORD_WEBHOOK.get(event_name, None)
    if webhook is None:
        logger.debug('webhook not configured', event_type=event_name)
    # for backward compatibility, we support both string and dict format for webhook config
    if isinstance(webhook, str):
        return {
            'url': webhook,
            'thread_id': None,
        }
    return webhook


def execute_webhook(webhook, event_type, object_id=None):
    start = time.monotonic()
    try:
        response = webhook.execute()
    except Exception:
        logger.exception('webhook delivery failed', event_type=event_type, object_id=object_id,
                         duration_ms=round((time.monotonic() - start) * 1000, 1))
        raise
    duration_ms = round((time.monotonic() - start) * 1000, 1)
    if response.status_code >= 400:
        logger.error('webhook delivery failed', event_type=event_type, object_id=object_id,
                     status_code=response.status_code, duration_ms=duration_ms)
    else:
        logger.info('webhook sent', event_type=event_type, object_id=object_id,
                    status_code=response.status_code, duration_ms=duration_ms)
    return response


def send_webhook(webhook_config, event_type, title, description, author, color='03b2f8', object_id=None, **kwargs):
    webhook = DiscordWebhook(url=webhook_config['url'], thread_id=webhook_config['thread_id'])

    embed = DiscordEmbed(
        title=f'{get_env_prefix()}{title}',
        description=description,
        color=color,
        **kwargs,
    )

    if author is not None:
        icon_url = gravatar(author)
        if icon_url.startswith('/'):
            icon_url = settings.SITE_FULL_URL + icon_url
        embed.set_author(
            name=author.user.username,
            url=settings.SITE_FULL_URL + '/user/' + author.user.username,
            icon_url=icon_url,
        )

    webhook.add_embed(embed)
    execute_webhook(webhook, event_type, object_id)


@shared_task
def on_new_ticket(ticket_id, content_type_id, object_id, message):
    webhook_config = get_webhook_config('on_new_ticket')
    if webhook_config is None or settings.SITE_FULL_URL is None:
        return

    ticket = Ticket.objects.get(pk=ticket_id)
    obj = ContentType.objects.get_for_id(content_type_id).get_object_for_this_type(
        pk=object_id,
    )
    url = obj.get_absolute_url()
    # for internal links, we add the site url
    if url[0] == '/':
        url = settings.SITE_FULL_URL + url

    ticket_url = settings.SITE_FULL_URL + '/ticket/' + str(ticket_id)
    title = f'Title: [{ticket.title}]({ticket_url})'
    message = f'Message: {message}'
    send_webhook(webhook_config, 'on_new_ticket', f'New ticket on {url}', title + '\n' + message[:100], ticket.user,
                 object_id=ticket_id)


@shared_task
def on_new_ticket_message(message_id, ticket_id, message):
    webhook_config = get_webhook_config('on_new_ticket_message')
    if webhook_config is None or settings.SITE_FULL_URL is None:
        return

    ticket_message = TicketMessage.objects.get(pk=message_id)

    ticket_url = settings.SITE_FULL_URL + '/ticket/' + str(ticket_id)
    message = f'Message: {message}'

    send_webhook(webhook_config, 'on_new_ticket_message', f'New ticket reply on {ticket_url}', message[:100],
                 ticket_message.user, object_id=message_id)


@shared_task
def on_new_comment(comment_id):
    webhook_config = get_webhook_config('on_new_comment')
    if webhook_config is None or settings.SITE_FULL_URL is None:
        return

    comment = Comment.objects.get(pk=comment_id)
    url = settings.SITE_FULL_URL + comment.get_absolute_url()
    send_webhook(webhook_config, 'on_new_comment', f'New comment {url}', comment.body[:200], comment.author,
                 object_id=comment_id)


@shared_task
def on_new_problem(problem_code):
    event_name = 'on_new_problem'
    webhook_config = get_webhook_config(event_name)
    if webhook_config is None or settings.SITE_FULL_URL is None:
        return

    problem = Problem.objects.get(code=problem_code)
    author = problem.authors.first()

    url = settings.SITE_FULL_URL + problem.get_absolute_url()
    title = f'New organization problem {url}'

    description = [
        ('Title', problem.name),
        ('Statement', problem.description[:100] + '...\n'),
        ('Time limit', problem.time_limit),
        ('Memory limit (MB)', problem.memory_limit / 1024),
        ('Points', problem.points),
    ]

    if problem.is_organization_private and problem.organization:
        org_link = f'[{problem.organization.name}]({settings.SITE_FULL_URL + problem.organization.get_absolute_url()})'
        description.append(('Organization', org_link))

    description = '\n'.join(f'{opt}: {val}' for opt, val in description)

    send_webhook(webhook_config, event_name, title, description, author, object_id=problem_code)


@shared_task
def on_new_contest(contest_key):
    webhook_config = get_webhook_config('on_new_contest')
    if webhook_config is None or settings.SITE_FULL_URL is None:
        return

    contest = Contest.objects.get(key=contest_key)
    author = contest.authors.first()

    url = settings.SITE_FULL_URL + contest.get_absolute_url()
    title = f'New contest {url}'

    tz = ZoneInfo(settings.DEFAULT_USER_TIME_ZONE)

    description = [
        ('Title', contest.name),
        ('Statement', contest.description[:100] + '...\n'),
        ('Start time', contest.start_time.astimezone(tz).strftime('%Y-%m-%d %H:%M')),
        ('End time', contest.end_time.astimezone(tz).strftime('%Y-%m-%d %H:%M')),
        ('Duration', contest.end_time - contest.start_time),
    ]
    if contest.is_organization_private and contest.organization:
        org_link = f'[{contest.organization.name}]({settings.SITE_FULL_URL + contest.organization.get_absolute_url()})'
        description.append(('Organization', org_link))

    description = '\n'.join(f'{opt}: {val}' for opt, val in description)

    send_webhook(webhook_config, 'on_new_contest', title, description, author, object_id=contest_key)


@shared_task
def on_new_blogpost(blog_id):
    webhook_config = get_webhook_config('on_new_blogpost')
    if webhook_config is None or settings.SITE_FULL_URL is None:
        return

    blog = BlogPost.objects.get(pk=blog_id)
    url = settings.SITE_FULL_URL + blog.get_absolute_url()

    description = f'Title: {blog.title}\n'
    description += f'Description: {blog.content[:200]}'
    send_webhook(webhook_config, 'on_new_blogpost', f'New blog post {url}', description, blog.authors.first(),
                 object_id=blog_id)


@shared_task
def on_long_queue(queue_counts: Dict[int, int]):
    webhook_config = get_webhook_config('on_long_queue')
    if webhook_config is None or settings.SITE_FULL_URL is None:
        return

    # Prevent sending multiple long queue alerts within 5 minutes
    if not cache.add('webhook:on_long_queue', True, timeout=5 * 60):
        logger.debug('long queue alert throttled', total_queue_count=sum(queue_counts.values()))
        return

    description = f'Queue counts: {queue_counts}'
    total_queue_count = sum(queue_counts.values())
    logger.warning('long queue alert', total_queue_count=total_queue_count)
    send_webhook(webhook_config, 'on_long_queue', f'Long queue alert ({total_queue_count})', description, None,
                 url=f'{settings.SITE_FULL_URL}/submissions/?status=QU')


@shared_task
def queue_time_stats():
    webhook_config = get_webhook_config('queue_time_stats')
    if webhook_config is None:
        return

    end_time = (datetime.now(ZoneInfo(settings.CELERY_TIMEZONE))
                .replace(hour=0, minute=0, second=0, microsecond=0))
    start_time = end_time - timedelta(days=1)

    queue_time = (Submission.objects.filter(date__gte=start_time, date__lte=end_time)
                                    .filter(judged_date__isnull=False, rejudged_date__isnull=True)
                                    .annotate(queue_time=Cast(F('judged_date') - F('date'), FloatField()) / 1000000.0)
                                    .order_by('queue_time').values_list('queue_time', flat=True))

    queue_time_ranges = [0, 1, 2, 5, 10, 30, 60, 120, 300, 600]
    queue_time_labels = [
        '',
        '0s - 1s',
        '1s - 2s',
        '2s - 5s',
        '5s - 10s',
        '10s - 30s',
        '30s - 1min',
        '1min - 2min',
        '2min - 5min',
        '5min - 10min',
        '> 10min',
    ]

    def binning(x):
        return bisect.bisect_left(queue_time_ranges, x, lo=0, hi=len(queue_time_ranges))

    queue_time_count = [0] * len(queue_time_labels)
    for group in map(binning, list(queue_time)):
        queue_time_count[group] += 1
    logger.info('queue time stats computed', submission_count=sum(queue_time_count),
                start_date=start_time.date().isoformat())

    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots()
    y_pos = range(len(queue_time_labels) - 1)
    bar = ax.barh(y_pos, queue_time_count[1:])
    ax.bar_label(bar, labels=[x if x > 0 else '' for x in queue_time_count[1:]], padding=2)
    ax.margins(x=0.2)
    ax.set_yticks(y_pos, labels=queue_time_labels[1:])
    ax.invert_yaxis()
    ax.set_xlabel('Number of submissions')
    fig.tight_layout()

    with BytesIO() as f:
        plt.savefig(f, format='png')
        f.seek(0)
        chart_bytes = f.read()

    embed = DiscordEmbed(title=f'{get_env_prefix()}Queue time, {start_time:%Y-%m-%d}', color='03b2f8')
    embed.set_image('attachment://chart.png')
    webhook = DiscordWebhook(url=webhook_config['url'], thread_id=webhook_config['thread_id'])
    webhook.add_file(chart_bytes, 'chart.png')
    webhook.add_embed(embed)
    execute_webhook(webhook, 'queue_time_stats')
