import json
import os
import uuid
from urllib.parse import urljoin

import structlog
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.files.storage import default_storage
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, \
    HttpResponseRedirect
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from judge.models import Submission

__all__ = ['rejudge_submission']

logger = structlog.get_logger(__name__)


@login_required
@require_POST
def rejudge_submission(request):
    if 'id' not in request.POST or not request.POST['id'].isdigit():
        logger.warning('rejudge rejected', reason='invalid_id', user_id=request.user.id)
        return HttpResponseBadRequest()

    try:
        submission = Submission.objects.select_related('problem').get(id=request.POST['id'])
    except Submission.DoesNotExist:
        logger.warning('rejudge rejected', reason='submission_not_found', submission_id=request.POST['id'],
                       user_id=request.user.id)
        return HttpResponseBadRequest()

    problem = submission.problem

    if problem.is_archived or problem.is_deleted:
        logger.warning('rejudge rejected', reason='problem_archived_or_deleted', submission_id=submission.id,
                       problem_code=problem.code, user_id=request.user.id)
        return HttpResponseForbidden()

    if not problem.is_rejudgeable_by(request.user):
        logger.warning('rejudge rejected', reason='permission_denied', submission_id=submission.id,
                       problem_code=problem.code, user_id=request.user.id)
        return HttpResponseForbidden()

    submission.judge(rejudge=True, rejudge_user=request.user)
    logger.info('rejudge requested', submission_id=submission.id, problem_code=problem.code, user_id=request.user.id)

    redirect = request.POST.get('path', None)

    return HttpResponseRedirect(redirect) if redirect else HttpResponse('success', content_type='text/plain')


def django_uploader(image):
    ext = os.path.splitext(image.name)[1]
    if ext not in settings.MARTOR_UPLOAD_SAFE_EXTS:
        ext = '.png'
    name = str(uuid.uuid4()) + ext
    default_storage.save(os.path.join(settings.MARTOR_UPLOAD_MEDIA_DIR, name), image)
    logger.info('file uploaded', upload_kind='martor_image', stored_name=name, size_bytes=image.size)
    url_base = getattr(settings, 'MARTOR_UPLOAD_URL_PREFIX',
                       urljoin(settings.MEDIA_URL, settings.MARTOR_UPLOAD_MEDIA_DIR))
    if not url_base.endswith('/'):
        url_base += '/'
    return json.dumps({'status': 200, 'name': '', 'link': urljoin(url_base, name)})


def pdf_statement_uploader(statement):
    ext = os.path.splitext(statement.name)[1]
    name = str(uuid.uuid4()) + ext
    default_storage.save(os.path.join(settings.PDF_STATEMENT_UPLOAD_MEDIA_DIR, name), statement)
    logger.info('file uploaded', upload_kind='pdf_statement', stored_name=name, size_bytes=statement.size)
    url_base = getattr(settings, 'PDF_STATEMENT_UPLOAD_URL_PREFIX',
                       urljoin(settings.MEDIA_URL, settings.PDF_STATEMENT_UPLOAD_MEDIA_DIR))
    if not url_base.endswith('/'):
        url_base += '/'
    return urljoin(url_base, name)


def submission_uploader(submission_file, problem_code, user_id):
    ext = os.path.splitext(submission_file.name)[1]
    name = str(uuid.uuid4()) + ext
    default_storage.save(
        os.path.join(settings.SUBMISSION_FILE_UPLOAD_MEDIA_DIR, problem_code, str(user_id), name),
        submission_file,
    )
    logger.info('file uploaded', upload_kind='submission_file', stored_name=name, size_bytes=submission_file.size,
                problem_code=problem_code, user_id=user_id)
    url_base = getattr(settings, 'SUBMISSION_FILE_UPLOAD_URL_PREFIX',
                       urljoin(settings.MEDIA_URL, settings.SUBMISSION_FILE_UPLOAD_MEDIA_DIR))
    if not url_base.endswith('/'):
        url_base += '/'
    return urljoin(url_base, os.path.join(problem_code, str(user_id), name))


@login_required
def martor_image_uploader(request):
    if request.method != 'POST' or 'markdown-image-upload' not in request.FILES:
        logger.warning('image upload rejected', reason='invalid_request', user_id=request.user.id)
        return HttpResponseBadRequest('Invalid request')

    image = request.FILES['markdown-image-upload']
    if request.user.is_staff or request.user.has_perm('judge.can_upload_image'):
        data = django_uploader(image)
    else:
        logger.warning('image upload rejected', reason='permission_denied', user_id=request.user.id)
        return HttpResponseForbidden(_('You do not have permission to upload images'))
    return HttpResponse(data, content_type='application/json')


def static_uploader(static_file):
    ext = os.path.splitext(static_file.name)[1]
    name = str(uuid.uuid4()) + ext
    default_storage.save(os.path.join(settings.STATIC_UPLOAD_MEDIA_DIR, name), static_file)
    logger.info('file uploaded', upload_kind='static', stored_name=name, size_bytes=static_file.size)
    url_base = getattr(settings, 'STATIC_UPLOAD_URL_PREFIX',
                       urljoin(settings.MEDIA_URL, settings.STATIC_UPLOAD_MEDIA_DIR))
    if not url_base.endswith('/'):
        url_base += '/'
    return urljoin(url_base, name)


def csrf_failure(request: HttpRequest, reason=''):
    # Redirect to the same page in case of CSRF failure
    # So that we can turn on cloudflare DDOS protection without
    # showing the CSRF failure page to user
    logger.warning('csrf check failed', path=request.path, reason=reason, user_id=request.user.id)
    return HttpResponseRedirect(request.path)
