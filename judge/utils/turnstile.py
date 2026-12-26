import requests
import structlog
from django import forms
from django.conf import settings
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

logger = structlog.get_logger('judge.turnstile')


def turnstile_enabled():
    return bool(settings.TURNSTILE_SITE_KEY and settings.TURNSTILE_SECRET_KEY)


class TurnstileWidget(forms.Widget):
    def render(self, name, value, attrs=None, renderer=None):
        return format_html(
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>'
            '<div class="cf-turnstile" data-sitekey="{}" data-response-field-name="{}" data-size="flexible"></div>',
            settings.TURNSTILE_SITE_KEY, name,
        )


class TurnstileField(forms.Field):
    widget = TurnstileWidget
    default_error_messages = {
        'required': _('Please complete the verification.'),
        'invalid': _('Verification failed. Please try again.'),
    }

    def __init__(self, **kwargs):
        kwargs.setdefault('label', '')
        super().__init__(**kwargs)

    def validate(self, value):
        super().validate(value)
        try:
            response = requests.post(settings.TURNSTILE_VERIFY_URL, data={
                'secret': settings.TURNSTILE_SECRET_KEY,
                'response': value,
            }, timeout=settings.OJ_REQUESTS_TIMEOUT)
            response.raise_for_status()
            result = response.json()
            success = result.get('success') is True
            if not success:
                logger.warning('turnstile verification rejected', error_codes=result.get('error-codes'))
        except (requests.RequestException, ValueError):
            logger.exception('turnstile siteverify request failed')
            success = False
        if not success:
            raise forms.ValidationError(self.error_messages['invalid'], code='invalid')


class TurnstileMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if turnstile_enabled():
            self.fields['turnstile'] = TurnstileField()
