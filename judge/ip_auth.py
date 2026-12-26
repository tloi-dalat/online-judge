import structlog
from django.contrib.auth.backends import ModelBackend

from judge.models import Profile

logger = structlog.get_logger(__name__)


class IPBasedAuthBackend(ModelBackend):
    def authenticate(self, request, ip_auth):
        user = None
        try:
            user = Profile.objects.select_related('user').get(ip_auth=ip_auth).user
        except Profile.DoesNotExist:
            logger.debug('ip auth no matching profile')
            return None
        if not self.user_can_authenticate(user):
            logger.warning('ip auth user cannot authenticate', user_id=user.id, username=user.username)
            return None
        logger.info('ip auth succeeded', user_id=user.id, username=user.username)
        return user
