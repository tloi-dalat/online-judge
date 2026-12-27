import os
from datetime import datetime, timezone

import structlog
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.celery import CeleryInstrumentor
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.instrumentation.mysqlclient import MySQLClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON, ParentBased, Sampler
from opentelemetry.trace import SpanKind


def add_trace_ids(logger, method_name, event_dict):
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event_dict['trace_id'] = format(context.trace_id, '032x')
        event_dict['span_id'] = format(context.span_id, '016x')
    return event_dict


def add_record_fields(logger, method_name, event_dict):
    record = event_dict['_record']
    fields = {
        'time': datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec='milliseconds'),
        'level': record.levelname,
        'logger': record.name,
        'message': event_dict.pop('event'),
        'source': f'{record.filename}:{record.lineno}',
    }
    fields.update(event_dict)
    return fields


structlog.configure(
    processors=[structlog.stdlib.render_to_log_kwargs],
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=True,
)


class JsonFormatter(structlog.stdlib.ProcessorFormatter):
    def __init__(self):
        super().__init__(
            foreign_pre_chain=[
                structlog.contextvars.merge_contextvars,
                structlog.stdlib.ExtraAdder(),
                add_trace_ids,
            ],
            processors=[
                add_record_fields,
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.format_exc_info,
                structlog.processors.JSONRenderer(ensure_ascii=False),
            ],
        )


class NoClientRootSampler(Sampler):
    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None,
                      trace_state=None):
        sampler = ALWAYS_OFF if kind == SpanKind.CLIENT else ALWAYS_ON
        return sampler.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)

    def get_description(self):
        return 'NoClientRootSampler'


def setup(**kwargs):
    if not os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT'):
        return
    provider = TracerProvider(sampler=ParentBased(NoClientRootSampler()))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    DjangoInstrumentor().instrument(excluded_urls='healthz,metrics,/static/')
    CeleryInstrumentor().instrument()
    MySQLClientInstrumentor().instrument()
    RedisInstrumentor().instrument()
    RequestsInstrumentor().instrument()
