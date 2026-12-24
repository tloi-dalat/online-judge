from django.conf import settings


def get_env_prefix():
    env = settings.ENVIRONMENT.strip().upper()
    return f'[{env}] ' if env else ''
