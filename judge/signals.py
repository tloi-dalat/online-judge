import errno
import json
import os
from typing import Optional

import structlog
from django.conf import settings
from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.contrib.contenttypes.models import ContentType
from django.contrib.flatpages.models import FlatPage
from django.core.cache import cache
from django.core.cache.utils import make_template_fragment_key
from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import receiver
from impersonate.signals import session_begin, session_end
from registration.models import RegistrationProfile
from registration.signals import user_activated, user_registered

from judge.caching import finished_submission
from judge.models import BlogPost, Comment, Contest, ContestAnnouncement, ContestProblem, ContestSubmission, \
    EFFECTIVE_MATH_ENGINES, Judge, Language, License, MiscConfig, NavigationBar, Organization, Problem, \
    ProblemTranslation, Profile, Submission, WebAuthnCredential
from judge.models.problem_data import problem_data_storage
from judge.tasks import on_new_comment
from judge.template_context import NAVIGATION_BAR_CACHE_KEY
from judge.utils.pdfoid import get_contest_pdf_basename
from judge.views.register import RegistrationView

logger = structlog.get_logger(__name__)


def get_pdf_path(basename: str) -> Optional[str]:
    if not settings.DMOJ_PDF_PROBLEM_CACHE:
        return None

    return os.path.join(settings.DMOJ_PDF_PROBLEM_CACHE, basename)


def unlink_if_exists(file):
    try:
        os.unlink(file)
    except OSError as e:
        if e.errno != errno.ENOENT:
            raise


def delete_contest_pdfs(contest_ids):
    if not settings.DMOJ_PDF_PROBLEM_CACHE:
        return

    for contest_id in contest_ids:
        for lang, _ in settings.LANGUAGES:
            unlink_if_exists(get_pdf_path(get_contest_pdf_basename(contest_id, lang)))


def delete_contest_pdfs_for_problem(problem_id):
    if not settings.DMOJ_PDF_PROBLEM_CACHE:
        return

    delete_contest_pdfs(ContestProblem.objects.filter(problem_id=problem_id).values_list('contest_id', flat=True))


@receiver(post_save, sender=Problem)
def problem_update(sender, instance, **kwargs):
    if hasattr(instance, '_updating_stats_only'):
        return

    cache.delete_many([
        make_template_fragment_key('submission_problem', (instance.id,)),
        make_template_fragment_key('problem_feed', (instance.id,)),
        'problem_tls:%s' % instance.id, 'problem_mls:%s' % instance.id,
    ])
    cache.delete_many([make_template_fragment_key('problem_html', (instance.id, engine, lang))
                       for lang, _ in settings.LANGUAGES for engine in EFFECTIVE_MATH_ENGINES])
    cache.delete_many([make_template_fragment_key('problem_authors', (instance.id, lang))
                       for lang, _ in settings.LANGUAGES])
    cache.delete_many(['generated-meta-problem:%s:%d' % (lang, instance.id) for lang, _ in settings.LANGUAGES])

    for lang, _ in settings.LANGUAGES:
        cached_pdf_filename = get_pdf_path('%s.%s.pdf' % (instance.code, lang))
        if cached_pdf_filename is not None:
            unlink_if_exists(cached_pdf_filename)

    delete_contest_pdfs_for_problem(instance.id)
    logger.debug('problem cache invalidated', problem_id=instance.id, problem_code=instance.code)


@receiver(post_save, sender=ProblemTranslation)
@receiver(post_delete, sender=ProblemTranslation)
def problem_translation_update(sender, instance, **kwargs):
    delete_contest_pdfs_for_problem(instance.problem_id)


@receiver(post_delete, sender=Problem)
def problem_delete(sender, instance, **kwargs):
    logger.info('problem deleted, scheduling data cleanup', problem_id=instance.id, problem_code=instance.code)
    transaction.on_commit(lambda: problem_data_storage.delete_problem(instance))


@receiver(post_save, sender=Profile)
def profile_update(sender, instance, **kwargs):
    if hasattr(instance, '_updating_stats_only'):
        return

    cache.delete_many([make_template_fragment_key('user_about', (instance.id, engine))
                       for engine in EFFECTIVE_MATH_ENGINES])
    logger.debug('profile cache invalidated', profile_id=instance.id)


@receiver(post_delete, sender=WebAuthnCredential)
def webauthn_delete(sender, instance, **kwargs):
    profile = instance.user
    if profile.webauthn_credentials.count() == 0:
        profile.is_webauthn_enabled = False
        profile.save(update_fields=['is_webauthn_enabled'])
        logger.info('webauthn disabled after last credential deleted', profile_id=profile.id)


@receiver(post_save, sender=Contest)
def contest_update(sender, instance, **kwargs):
    if hasattr(instance, '_updating_stats_only'):
        return

    cache.delete_many(['generated-meta-contest:%d' % instance.id] +
                      [make_template_fragment_key('contest_html', (instance.id, engine))
                       for engine in EFFECTIVE_MATH_ENGINES])
    delete_contest_pdfs([instance.id])
    logger.debug('contest cache invalidated', contest_id=instance.id, contest_key=instance.key)


@receiver(post_save, sender=ContestProblem)
def contest_problem_update(sender, instance, **kwargs):
    delete_contest_pdfs([instance.contest_id])


@receiver(post_delete, sender=ContestProblem)
def contest_problem_delete(sender, instance, **kwargs):
    delete_contest_pdfs([instance.contest_id])
    # `contest_object` is the `Contest` object indirectly associated with the `Submission` object
    # `contest` is the `ContestSubmission` object associated with the `Submission` object
    updated_count = (Submission.objects.filter(contest_object=instance.contest, contest__isnull=True)
                     .update(contest_object=None))
    logger.info('contest problem removed', contest_id=instance.contest_id, problem_id=instance.problem_id,
                detached_submission_count=updated_count)


@receiver(post_save, sender=License)
def license_update(sender, instance, **kwargs):
    cache.delete(make_template_fragment_key('license_html', (instance.id,)))
    logger.debug('license cache invalidated', license_id=instance.id)


@receiver(post_save, sender=Language)
def language_update(sender, instance, **kwargs):
    cache.delete_many([make_template_fragment_key('language_html', (instance.id,)),
                       'lang:cn_map'])
    logger.debug('language cache invalidated', language_id=instance.id)


@receiver(post_save, sender=Judge)
def judge_update(sender, instance, **kwargs):
    cache.delete(make_template_fragment_key('judge_html', (instance.id,)))
    logger.debug('judge cache invalidated', judge_id=instance.id)


@receiver(post_save, sender=Comment)
def comment_update(sender, instance, created, **kwargs):
    cache.delete('comment_feed:%d' % instance.id)
    logger.debug('comment cache invalidated', comment_id=instance.id)
    if not created:
        return
    on_new_comment.delay(instance.id)


@receiver(post_save, sender=BlogPost)
def post_update(sender, instance, **kwargs):
    cache.delete_many([
        make_template_fragment_key('post_summary', (instance.id,)),
        'blog_slug:%d' % instance.id,
        'blog_feed:%d' % instance.id,
    ])
    cache.delete_many([make_template_fragment_key('post_content', (instance.id, engine))
                       for engine in EFFECTIVE_MATH_ENGINES])
    logger.debug('blog post cache invalidated', blog_id=instance.id)


@receiver(post_delete, sender=Submission)
def submission_delete(sender, instance, **kwargs):
    logger.info('submission deleted', submission_id=instance.id, problem_id=instance.problem_id,
                profile_id=instance.user_id)
    finished_submission(instance)
    instance.user._updating_stats_only = True
    instance.user.calculate_points()
    instance.problem._updating_stats_only = True
    instance.problem.update_stats()


@receiver(post_delete, sender=ContestSubmission)
def contest_submission_delete(sender, instance, **kwargs):
    participation = instance.participation
    participation.recompute_results()
    Submission.objects.filter(id=instance.submission_id).update(contest_object=None)


@receiver(post_save, sender=Organization)
def organization_update(sender, instance, **kwargs):
    cache.delete_many([make_template_fragment_key('organization_html', (instance.id, engine))
                       for engine in EFFECTIVE_MATH_ENGINES])
    logger.debug('organization cache invalidated', organization_id=instance.id)


@receiver(m2m_changed, sender=Organization.admins.through)
def organization_admin_update(sender, instance, action, **kwargs):
    if action == 'post_add':
        pks = kwargs.get('pk_set') or set()
        for profile in Profile.objects.filter(pk__in=pks):
            profile.organizations.add(instance)
        logger.info('organization admins added', organization_id=instance.id, profile_ids=sorted(pks))


@receiver(post_save, sender=MiscConfig)
def misc_config_update(sender, instance, **kwargs):
    cache.delete('misc_config')
    logger.debug('misc config cache invalidated', config_key=instance.key)


@receiver(post_delete, sender=MiscConfig)
def misc_config_delete(sender, instance, **kwargs):
    cache.delete('misc_config')
    logger.debug('misc config cache invalidated', config_key=instance.key)


@receiver(post_save, sender=NavigationBar)
@receiver(post_delete, sender=NavigationBar)
def navigation_bar_update(sender, instance, **kwargs):
    cache.delete(NAVIGATION_BAR_CACHE_KEY)
    logger.debug('navigation bar cache invalidated', navigation_bar_id=instance.id)


@receiver(post_save, sender=ContestSubmission)
def contest_submission_update(sender, instance, **kwargs):
    Submission.objects.filter(id=instance.submission_id).update(contest_object_id=instance.participation.contest_id)


@receiver(post_save, sender=FlatPage)
def flatpage_update(sender, instance, **kwargs):
    cache.delete(make_template_fragment_key('flatpage', (instance.url, )))
    logger.debug('flatpage cache invalidated', flatpage_id=instance.id)


@receiver(m2m_changed, sender=Profile.organizations.through)
def profile_organization_update(sender, instance, action, **kwargs):
    orgs_to_be_updated = []
    if action == 'pre_clear':
        orgs_to_be_updated = instance.organizations.get_queryset()
    if action == 'post_remove' or action == 'post_add':
        pks = kwargs.get('pk_set') or set()
        orgs_to_be_updated = Organization.objects.filter(pk__in=pks)
    for org in orgs_to_be_updated:
        org.on_user_changes()


@receiver(post_save, sender=ContestAnnouncement)
def contest_announcement_create(sender, instance, created, **kwargs):
    if not created:
        return

    logger.info('contest announcement created', announcement_id=instance.id, contest_id=instance.contest_id)
    instance.send()


@receiver(user_registered, sender=RegistrationView)
def registration_user_registered(sender, user, request, **kwargs):
    """Automatically activate user if SEND_ACTIVATION_EMAIL is False"""

    logger.info('registration succeeded', user_id=user.id, username=user.username)
    if not getattr(settings, 'SEND_ACTIVATION_EMAIL', True):
        # get should never fail here
        # but if it does, we won't catch it so it can show up in our log
        profile = RegistrationProfile.objects.get(user=user)

        user.is_active = True
        profile.activated = True

        with transaction.atomic():
            user.save()
            profile.save()
        logger.info('user auto activated', user_id=user.id, username=user.username)


@receiver(user_activated)
def registration_user_activated(sender, user, request, **kwargs):
    logger.info('account activated', user_id=user.id, username=user.username)


@receiver(user_logged_in)
def auth_user_logged_in(sender, request, user, **kwargs):
    logger.info('login succeeded', user_id=user.id, username=user.username)


@receiver(user_logged_out)
def auth_user_logged_out(sender, request, user, **kwargs):
    if user is not None:
        logger.info('logout', user_id=user.id)


@receiver(user_login_failed)
def auth_user_login_failed(sender, **kwargs):
    logger.warning('login failed')


@receiver(session_begin)
def impersonation_started(sender, impersonator, impersonating, request, **kwargs):
    logger.warning('impersonation started', impersonator_id=impersonator.id, target_user_id=impersonating.id)


@receiver(session_end)
def impersonation_ended(sender, impersonator, impersonating, request, **kwargs):
    logger.info('impersonation ended', impersonator_id=impersonator.id, target_user_id=impersonating.id)


ADMIN_ACTIONS = {ADDITION: 'added', CHANGE: 'changed', DELETION: 'deleted'}


@receiver(post_save, sender=LogEntry)
def admin_log_entry_create(sender, instance, created, **kwargs):
    if not created:
        return

    model = None
    if instance.content_type_id is not None:
        model = ContentType.objects.get_for_id(instance.content_type_id).model

    changed_fields = None
    if instance.change_message.startswith('['):
        changed_fields = [field for message in json.loads(instance.change_message) if 'changed' in message
                          for field in message['changed'].get('fields', [])] or None

    logger.info('admin change', action=ADMIN_ACTIONS.get(instance.action_flag), model=model,
                object_id=instance.object_id, changed_fields=changed_fields)
