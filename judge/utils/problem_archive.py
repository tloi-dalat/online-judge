import time

import requests
import structlog
from django.conf import settings

from judge.models.problem_data import ProblemData

logger = structlog.get_logger('judge.problem.archive')


class ArchiveServiceError(Exception):
    """Raised when the archive service could not be reached or gave an unusable answer."""


class ArchiveService:
    """The single place that talks to the external problem-archive service."""

    def _request(self, method, path='', **kwargs):
        base = settings.VNOJ_PROBLEM_ARCHIVE_SERVICE_URL  # read lazily so override_settings works in tests
        if not base:
            raise ArchiveServiceError('the problem archive service is not configured')

        headers = {}
        if settings.VNOJ_PROBLEM_ARCHIVE_SERVICE_TOKEN:
            headers['Authorization'] = 'Bearer %s' % settings.VNOJ_PROBLEM_ARCHIVE_SERVICE_TOKEN

        start = time.monotonic()
        try:
            response = requests.request(
                method, base.rstrip('/') + path,
                headers=headers, timeout=settings.OJ_REQUESTS_TIMEOUT, **kwargs,
            )
            response.raise_for_status()
        except requests.RequestException:
            logger.exception('archive service request failed', http_method=method, path=path,
                             duration_ms=round((time.monotonic() - start) * 1000, 1))
            raise ArchiveServiceError('could not reach the archive service')
        logger.debug('archive service request finished', http_method=method, path=path,
                     status_code=response.status_code, duration_ms=round((time.monotonic() - start) * 1000, 1))
        return response

    def get_download_url(self, problem_code: str) -> str:
        """Ask the archive service for a presigned URL to the archived data of `problem_code`."""
        response = self._request('GET', '/download', params={'problem': problem_code})

        try:
            data = response.json()
            return data.get('url')
        except ValueError:
            logger.exception('archive service returned invalid url', problem_code=problem_code)
            raise ArchiveServiceError('archive service returned an invalid URL')

    def restore(self, problem_code: str) -> None:
        """Ask the archive service to move `problem_code`'s data back to local storage."""
        self._request('POST', '/restore', params={'problem': problem_code})
        logger.info('archive restore requested', problem_code=problem_code)

    def archive(self, problem_code: str, organization_slug: str) -> None:
        """Ask the archive service to move `problem_code`'s data to cold storage."""
        self._request('POST', '/archive', params={'problem': problem_code, 'organization': organization_slug})
        logger.info('archive requested', problem_code=problem_code, organization_slug=organization_slug)


archive_service = ArchiveService()


def restore_problem_from_archive(problem) -> bool:
    """Take `problem` back out of cold storage, restoring its data if any was archived.

    Returns False (leaving `problem` untouched) if the archive service call failed, so the
    caller can tell a problem still needs a retry apart from one that was actually restored.
    """
    try:
        problem_data = problem.data_files
        has_archived_data = problem_data.archived_size > 0
    except ProblemData.DoesNotExist:
        logger.debug('problem has no data files to restore', problem_code=problem.code)
        problem_data = None
        has_archived_data = False

    if has_archived_data:
        try:
            archive_service.restore(problem.code)
        except ArchiveServiceError:
            logger.warning('problem restore from archive failed', problem_code=problem.code, exc_info=True)
            return False

    problem.archived_at = None
    problem.save(update_fields=['archived_at'])

    if problem_data is not None:
        problem_data.archived_size = 0
        problem_data.save(update_fields=['archived_size'])

    logger.info('problem restored from archive', problem_code=problem.code, had_archived_data=has_archived_data)
    return True
