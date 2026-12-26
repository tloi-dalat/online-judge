import base64
import time

import requests
import structlog
from django.conf import settings
from django.utils.translation import gettext

logger = structlog.get_logger('judge.problem.pdf')


PDFOID_URL = settings.DMOJ_PDF_PDFOID_URL
PDF_RENDERING_ENABLED = PDFOID_URL is not None


def get_contest_pdf_basename(contest_id: int, language: str) -> str:
    return 'contest-%d.%s.pdf' % (contest_id, language)


def render_pdf(*, title: str, html: str, footer: bool = False) -> bytes:
    if not PDF_RENDERING_ENABLED:
        raise RuntimeError("pdfoid is not configured, can't render PDFs")

    if footer:
        footer_template = (
            '<center style="margin: 0 auto; font-family: Segoe UI; font-size: 10px">' +
            gettext('Page {page_number} of {total_pages}') +
            '</center>')
    else:
        footer_template = None

    start = time.monotonic()
    logger.info('pdf render started', html_size=len(html), footer=footer)
    try:
        response = requests.post(
            PDFOID_URL,
            data={
                'html': html,
                'title': title,
                'footer-template': footer_template,
                'wait-for-class': 'math-loaded',
                'wait-for-duration-secs': 15,
            },
        )

        response.raise_for_status()
        data = response.json()
    except Exception:
        logger.exception('pdf render request failed', duration_ms=round((time.monotonic() - start) * 1000, 1))
        raise

    if not data['success']:
        logger.error('pdf render failed', error=data['error'],
                     duration_ms=round((time.monotonic() - start) * 1000, 1))
        raise RuntimeError(data['error'])

    pdf = base64.b64decode(data['pdf'])
    logger.info('pdf render finished', pdf_size=len(pdf), duration_ms=round((time.monotonic() - start) * 1000, 1))
    return pdf
