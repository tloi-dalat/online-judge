import structlog
from oauth2_provider.oauth2_validators import OAuth2Validator

logger = structlog.get_logger(__name__)


class VNOIOAuthValidator(OAuth2Validator):
    oidc_claim_scope = OAuth2Validator.oidc_claim_scope.copy().update({
        'permissions': 'profile',
    })

    def get_additional_claims(self, request):
        user = request.user
        logger.info('oauth claims issued', user_id=user.id, username=user.username,
                    client_id=getattr(request.client, 'client_id', None))
        return {
            'email': user.email,
            'given_name': user.first_name,
            'preferred_username': user.username,
            'permissions': list(user.get_all_permissions()),
        }
