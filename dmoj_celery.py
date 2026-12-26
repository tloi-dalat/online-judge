import os

import dmoj_otel
from celery.signals import setup_logging, worker_process_init
from django.conf import settings
from django.utils.log import configure_logging

try:
    import MySQLdb  # noqa: F401, imported for side effect
except ImportError:
    import dmoj_install_pymysql  # noqa: F401, imported for side effect

# set the default Django settings module for the 'celery' program.
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'dmoj.settings')

# noinspection PyUnresolvedReferences
from dmoj.celery import app  # noqa: E402, F401, imported for side effect


def use_django_logging(**kwargs):
    configure_logging(settings.LOGGING_CONFIG, settings.LOGGING)


setup_logging.connect(use_django_logging, weak=False)
worker_process_init.connect(dmoj_otel.setup, weak=False)
