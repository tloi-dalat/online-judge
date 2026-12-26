import hashlib
import json
import time
from base64 import b64decode

import requests
import structlog
from django.conf import settings
from django.core.cache import caches

from judge.utils.file_cache import HashFileCache
from judge.utils.unicode import utf8bytes

logger = structlog.get_logger('judge.texoid')

TEXOID_ENABLED = hasattr(settings, 'TEXOID_URL')


class TexoidRenderer(object):
    def __init__(self):
        self.cache = HashFileCache(settings.TEXOID_CACHE_ROOT,
                                   settings.TEXOID_CACHE_URL,
                                   settings.TEXOID_GZIP)
        self.meta_cache = caches[settings.TEXOID_META_CACHE]
        self.meta_cache_ttl = settings.TEXOID_META_CACHE_TTL

    def query_texoid(self, document, hash):
        self.cache.create(hash)

        start = time.monotonic()
        try:
            response = requests.post(settings.TEXOID_URL, data=utf8bytes(document), headers={
                'Content-Type': 'application/x-tex',
            })
            response.raise_for_status()
        except requests.HTTPError as e:
            duration_ms = round((time.monotonic() - start) * 1000, 1)
            if e.response.status_code == 400:
                logger.error('texoid render failed', document_hash=hash, status_code=e.response.status_code,
                             duration_ms=duration_ms)
            else:
                logger.exception('texoid request failed', document_hash=hash, status_code=e.response.status_code,
                                 duration_ms=duration_ms)
            return
        except Exception:
            logger.exception('texoid connection failed', document_hash=hash,
                             duration_ms=round((time.monotonic() - start) * 1000, 1))
            return
        duration_ms = round((time.monotonic() - start) * 1000, 1)

        try:
            data = response.json()
        except ValueError:
            logger.exception('texoid response invalid', document_hash=hash, status_code=response.status_code,
                             duration_ms=duration_ms)
            return

        if not data['success']:
            logger.error('texoid render unsuccessful', document_hash=hash, status_code=response.status_code,
                         duration_ms=duration_ms)
            return {'error': data['error']}

        logger.debug('texoid render succeeded', document_hash=hash, status_code=response.status_code,
                     duration_ms=duration_ms)

        meta = data['meta']
        self.cache.cache_data(hash, 'meta', utf8bytes(json.dumps(meta)), url=False, gzip=False)

        result = {
            'png': self.cache.cache_data(hash, 'png', b64decode(data['png'])),
            'svg': self.cache.cache_data(hash, 'svg', data['svg'].encode('utf-8')),
            'meta': meta,
        }
        return result

    def query_cache(self, hash):
        result = {
            'svg': self.cache.get_url(hash, 'svg'),
            'png': self.cache.get_url(hash, 'png'),
        }

        key = 'texoid:meta:' + hash
        cached_meta = self.meta_cache.get(key)
        if cached_meta is None:
            cached_meta = json.loads(self.cache.read_data(hash, 'meta').decode('utf-8'))
            self.meta_cache.set(key, cached_meta, self.meta_cache_ttl)
        result['meta'] = cached_meta

        return result

    def get_result(self, formula):
        hash = hashlib.sha1(utf8bytes(formula)).hexdigest()

        if self.cache.has_file(hash, 'svg'):
            logger.debug('texoid cache hit', document_hash=hash)
            return self.query_cache(hash)
        else:
            logger.debug('texoid cache miss', document_hash=hash)
            return self.query_texoid(formula, hash)
