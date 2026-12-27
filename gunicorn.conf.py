import os

logconfig_dict = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'json': {'()': 'dmoj_otel.JsonFormatter'},
    },
    'handlers': {
        'console': {'class': 'logging.StreamHandler', 'formatter': 'json', 'stream': 'ext://sys.stdout'},
    },
    'root': {'level': os.environ.get('LOG_LEVEL', 'INFO'), 'handlers': ['console']},
    'loggers': {
        'gunicorn.error': {'level': os.environ.get('LOG_LEVEL', 'INFO'), 'handlers': ['console'], 'propagate': False},
        'gunicorn.access': {'level': 'INFO', 'handlers': ['console'], 'propagate': False},
    },
}
