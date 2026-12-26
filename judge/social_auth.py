import re
from operator import itemgetter
from urllib.parse import quote

import structlog
from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.models import User
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from requests import HTTPError
from reversion import revisions
from social_core.backends.github import GithubOAuth2
from social_core.exceptions import AuthException, SocialAuthBaseException
from social_core.pipeline.partial import partial
from social_django.middleware import SocialAuthExceptionMiddleware as OldSocialAuthExceptionMiddleware

from judge.forms import ProfileForm
from judge.models import Language, Profile

logger = structlog.get_logger('judge.social_auth')


class GitHubSecureEmailOAuth2(GithubOAuth2):
    name = 'github-secure'

    def user_data(self, access_token, *args, **kwargs):
        data = self._user_data(access_token)
        try:
            emails = self._user_data(access_token, '/emails')
        except (HTTPError, ValueError, TypeError):
            logger.warning('github emails fetch failed', exc_info=True)
            emails = []

        emails = [(e.get('email'), e.get('primary'), 0) for e in emails if isinstance(e, dict) and e.get('verified')]
        emails.sort(key=itemgetter(1), reverse=True)
        emails = list(map(itemgetter(0), emails))

        if emails:
            data['email'] = emails[0]
        else:
            data['email'] = None

        return data


class InvalidEmail(AuthException):
    def __str__(self):
        return "Email couldn't be validated"


def slugify_username(username, renotword=re.compile(r'[^\w]')):
    return renotword.sub('', username.replace('-', '_'))


def verify_email(backend, details, *args, **kwargs):
    if not details['email']:
        logger.warning('social auth email missing', provider=backend.name)
        raise InvalidEmail(backend)


class SocialPostAuthForm(forms.Form):
    username = forms.RegexField(regex=re.compile(r'^\w+$', re.ASCII), max_length=30, label='Username',
                                error_messages={'invalid': 'A username must contain letters, numbers, or underscores.'})
    password = forms.CharField(label='Password', strip=False, widget=forms.PasswordInput(),
                               help_text=password_validation.password_validators_help_text_html(),
                               validators=[password_validation.validate_password])
    password_confirm = forms.CharField(label='Retype password', widget=forms.PasswordInput(), strip=False)

    def clean_username(self):
        if User.objects.filter(username=self.cleaned_data['username']).exists():
            raise forms.ValidationError('Sorry, the username is taken.')
        return self.cleaned_data['username']

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get('password')
        password_confirm = cleaned_data.get('password_confirm')
        if password and password_confirm and password != password_confirm:
            self.add_error('password_confirm', "Passwords didn't match")


@partial
def get_username_password(backend, user, username=None, *args, **kwargs):
    if not user:
        request = backend.strategy.request
        if request.POST:
            form = SocialPostAuthForm(request.POST)
            if form.is_valid():
                logger.info('social auth username selected', provider=backend.name,
                            username=form.cleaned_data['username'])
                return {'username': form.cleaned_data['username'],
                        'password': form.cleaned_data['password']}
            logger.info('social auth username form invalid', provider=backend.name, error_fields=list(form.errors))
        else:
            form = SocialPostAuthForm(initial={'username': username})
        return render(request, 'registration/username_select.html', {
            'title': 'Set up your account', 'form': form,
        })


def add_password(user, password=None, *args, **kwargs):
    if password:
        user.set_password(password)
        user.save()
        logger.info('social auth password set', user_id=user.id, username=user.username)


@partial
def make_profile(backend, user, response, is_new=False, *args, **kwargs):
    if is_new:
        if not hasattr(user, 'profile'):
            profile = Profile(user=user)
            profile.language = Language.get_default_language()
            logger.info('social auth new profile created', provider=backend.name, user_id=user.id,
                        username=user.username)
            profile.save()
            form = ProfileForm(instance=profile, user=user)
        else:
            data = backend.strategy.request_data()
            form = ProfileForm(data, instance=user.profile, user=user)
            if form.is_valid():
                with revisions.create_revision(atomic=True):
                    form.save()
                    revisions.set_user(user)
                    revisions.set_comment('Updated on registration')
                    logger.info('social auth profile completed', provider=backend.name, user_id=user.id,
                                username=user.username)
                    return
            logger.info('social auth profile form invalid', provider=backend.name, user_id=user.id,
                        error_fields=list(form.errors))
        return render(backend.strategy.request, 'registration/profile_creation.html', {
            'title': 'Create your profile', 'form': form,
        })


class SocialAuthExceptionMiddleware(OldSocialAuthExceptionMiddleware):
    def process_exception(self, request, exception):
        if isinstance(exception, SocialAuthBaseException):
            backend = getattr(request, 'backend', None)
            logger.warning('social auth error', provider=getattr(backend, 'name', None),
                           error_type=type(exception).__name__, error=str(exception), exc_info=True)
            return HttpResponseRedirect('%s?message=%s' % (reverse('social_auth_error'),
                                                           quote(self.get_message(request, exception))))
