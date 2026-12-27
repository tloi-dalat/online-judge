import hashlib
import random
import string
import time

import requests
import structlog

__all__ = ['PolygonApiError', 'PolygonClient']

logger = structlog.get_logger(__name__)


class PolygonApiError(Exception):
    pass


class PolygonClient:
    def __init__(self, base_url, api_key, api_secret):
        if not api_key or not api_secret:
            logger.error('polygon api credentials not configured')
            raise PolygonApiError('Polygon API credentials are not configured.')
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.api_secret = api_secret

    def _signed_params(self, method, params):
        params = {k: str(v) for k, v in params.items() if v is not None}
        params['apiKey'] = self.api_key
        params['time'] = str(int(time.time()))

        rand = ''.join(random.choices(string.ascii_lowercase + string.digits, k=6))
        items = sorted(params.items())
        query = '&'.join(f'{k}={v}' for k, v in items)
        to_hash = f'{rand}/{method}?{query}#{self.api_secret}'
        params['apiSig'] = rand + hashlib.sha512(to_hash.encode('utf-8')).hexdigest()
        return params

    def _request(self, method, params, stream=False):
        url = f'{self.base_url}/{method}'
        start = time.monotonic()
        try:
            response = requests.post(url, data=self._signed_params(method, params), stream=stream, timeout=120)
        except requests.RequestException as e:
            logger.exception('polygon api request failed', polygon_method=method,
                             problem_id=params.get('problemId'),
                             duration_ms=round((time.monotonic() - start) * 1000, 1))
            raise PolygonApiError(f'Failed to reach Polygon API: {e}')
        logger.info('polygon api request finished', polygon_method=method, problem_id=params.get('problemId'),
                    status_code=response.status_code, duration_ms=round((time.monotonic() - start) * 1000, 1))
        return response

    def _call_json(self, method, params):
        response = self._request(method, params)
        try:
            data = response.json()
        except ValueError:
            logger.error('polygon api returned non-json response', polygon_method=method,
                         problem_id=params.get('problemId'), status_code=response.status_code)
            raise PolygonApiError(f'Polygon API returned a non-JSON response ({response.status_code}).')
        if data.get('status') != 'OK':
            logger.error('polygon api returned error', polygon_method=method, problem_id=params.get('problemId'),
                         polygon_status=data.get('status'), comment=data.get('comment'))
            raise PolygonApiError(data.get('comment') or 'Polygon API request failed.')
        return data.get('result')

    def list_packages(self, problem_id):
        return self._call_json('problem.packages', {'problemId': problem_id})

    def latest_ready_package_id(self, problem_id):
        packages = self.list_packages(problem_id) or []
        ready = [p for p in packages if p.get('state') == 'READY']
        if not ready:
            logger.warning('polygon problem has no ready package', problem_id=problem_id,
                           package_count=len(packages))
            raise PolygonApiError(
                'No READY package found for this problem. '
                'Build a package in Polygon and make sure it has finished.',
            )
        package_id = max(ready, key=lambda p: p.get('creationTimeSeconds', 0))['id']
        logger.info('polygon ready package selected', problem_id=problem_id, package_id=package_id,
                    ready_count=len(ready))
        return package_id

    def download_package(self, problem_id, package_id, dest_path, package_type='linux'):
        response = self._request('problem.package', {
            'problemId': problem_id,
            'packageId': package_id,
            'type': package_type,
        }, stream=True)

        content_type = response.headers.get('Content-Type', '')
        if 'application/json' in content_type:
            try:
                comment = response.json().get('comment')
            except ValueError:
                logger.warning('polygon package error response not parseable', problem_id=problem_id,
                               package_id=package_id, exc_info=True)
                comment = None
            logger.error('polygon package download rejected', problem_id=problem_id, package_id=package_id,
                         status_code=response.status_code, comment=comment)
            raise PolygonApiError(comment or 'Failed to download package from Polygon.')
        if response.status_code != 200:
            logger.error('polygon package download failed', problem_id=problem_id, package_id=package_id,
                         status_code=response.status_code)
            raise PolygonApiError(f'Failed to download package from Polygon (HTTP {response.status_code}).')

        size = 0
        with open(dest_path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    size += len(chunk)
        logger.info('polygon package downloaded', problem_id=problem_id, package_id=package_id,
                    package_type=package_type, size_bytes=size)
        return dest_path
