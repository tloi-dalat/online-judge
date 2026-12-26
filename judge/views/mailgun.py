import hashlib
import hmac
from email.utils import parseaddr

import structlog
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.sites.shortcuts import get_current_site
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import View
from registration.models import RegistrationProfile

from judge.utils.unicode import utf8bytes

logger = structlog.get_logger('judge.mail.activate')


class MailgunActivationView(View):
    if hasattr(settings, 'MAILGUN_ACCESS_KEY'):
        def post(self, request, *args, **kwargs):
            params = request.POST
            timestamp = params.get('timestamp', '')
            token = params.get('token', '')
            signature = params.get('signature', '')

            logger.debug('mailgun activation request received')

            if signature != hmac.new(key=utf8bytes(settings.MAILGUN_ACCESS_KEY),
                                     msg=utf8bytes('%s%s' % (timestamp, token)), digestmod=hashlib.sha256).hexdigest():
                logger.warning('mailgun request rejected', reason='invalid_signature', timestamp=timestamp)
                raise PermissionDenied()
            _, sender = parseaddr(params.get('from'))
            if not sender:
                logger.warning('mailgun activation rejected', reason='invalid_sender')
                return HttpResponse(status=406)
            try:
                user = User.objects.get(email__iexact=sender)
            except (User.DoesNotExist, User.MultipleObjectsReturned):
                logger.warning('mailgun activation rejected', reason='unknown_sender')
                return HttpResponse(status=406)
            try:
                registration = RegistrationProfile.objects.get(user=user)
            except RegistrationProfile.DoesNotExist:
                logger.warning('mailgun activation rejected', reason='no_registration_profile', target_user_id=user.id)
                return HttpResponse(status=406)
            if registration.activated:
                logger.warning('mailgun activation rejected', reason='already_activated', target_user_id=user.id)
                return HttpResponse(status=406)

            key = registration.activation_key
            if key in params.get('body-plain', '') or key in params.get('body-html', ''):
                if RegistrationProfile.objects.activate_user(key, get_current_site(request)):
                    logger.info('mailgun activation succeeded', target_user_id=user.id)
                    return HttpResponse('Activated', status=200)
                logger.error('mailgun activation failed', target_user_id=user.id)
            else:
                logger.warning('mailgun activation rejected', reason='activation_key_not_found', target_user_id=user.id)
            return HttpResponse(status=406)

    @method_decorator(csrf_exempt)
    def dispatch(self, request, *args, **kwargs):
        return super(MailgunActivationView, self).dispatch(request, *args, **kwargs)
