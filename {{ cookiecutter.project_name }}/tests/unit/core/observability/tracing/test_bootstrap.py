{%- if cookiecutter.use_otel_observability == "yes" %}
import json
import logging
from typing import TypedDict, Unpack

from fastapi import FastAPI
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.semconv.attributes import service_attributes
from opentelemetry.trace import NonRecordingSpan, SpanContext, use_span
import pytest
from pytest import MonkeyPatch

from app.core.config import get_settings, Settings
from app.core.logging import StructuredJsonFormatter
import app.core.observability.tracing.bootstrap as tracing_bootstrap
{%- if cookiecutter.project_type in ["fastapi_db", "fastapi_db_agent"] %}
from app.infrastructure.db.database import async_engine
{%- endif %}
from tests.unit.core.observability.mocks import SpanExporterSpy, TracingBootstrapSpy


class SettingsOverrides(TypedDict, total=False):
    tracing_enabled: bool
    metrics_enabled: bool
    tracing_sample_rate_percent: float
    tracing_otlp_endpoint: str | None


def build_settings(**overrides: Unpack[SettingsOverrides]) -> Settings:
    data = get_settings().model_dump()
    data['OBSERVABILITY'].update(overrides)
    return Settings.model_validate(data)


def setup_tracing(monkeypatch: MonkeyPatch, **overrides: Unpack[SettingsOverrides]) -> TracingBootstrapSpy:
    settings_overrides: SettingsOverrides = {'tracing_otlp_endpoint': 'http://localhost:4317'}
    settings_overrides.update(overrides)
    settings = build_settings(**settings_overrides)
    spy = TracingBootstrapSpy()
    spy.install(monkeypatch)

    tracing_bootstrap.setup(app=FastAPI(), settings=settings)

    return spy


def test_create_resource_sets_service_name() -> None:
    """Trace resources carry the configured service name."""
    settings = get_settings().model_copy(update={'PROJECT_NAME': 'svc'})

    resource = tracing_bootstrap.create_resource(settings=settings)

    assert resource.attributes[service_attributes.SERVICE_NAME] == 'svc'


def test_create_resource_sets_service_version() -> None:
    """Trace resources carry the configured service version."""
    settings = get_settings().model_copy(update={'PROJECT_VERSION': '1.2.3'})

    resource = tracing_bootstrap.create_resource(settings=settings)

    assert resource.attributes[service_attributes.SERVICE_VERSION] == '1.2.3'


def test_setup_keeps_existing_logging_format(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup enriches logs without replacing the configured formatter."""
    spy = setup_tracing(monkeypatch)

    assert spy.logging_format_override_disabled is True


def test_setup_adds_no_log_export_handler(monkeypatch: MonkeyPatch) -> None:
    """Logs reach Loki from stdout, so tracing setup adds no OpenTelemetry log handler."""
    spy = setup_tracing(monkeypatch)

    assert spy.log_export_handler_disabled is True


def test_setup_adds_trace_context_to_log_records(monkeypatch: MonkeyPatch) -> None:
    """Log lines written inside a span carry its trace and span identifiers."""
    TracingBootstrapSpy().install(monkeypatch)
    monkeypatch.setattr(tracing_bootstrap, 'LoggingInstrumentor', LoggingInstrumentor)
    span = NonRecordingSpan(SpanContext(trace_id=0xABC, span_id=0xDEF, is_remote=False))

    try:
        tracing_bootstrap.setup(app=FastAPI(), settings=build_settings(tracing_otlp_endpoint='http://localhost:4317'))
        with use_span(span):
            record = logging.getLogger().makeRecord('app.test', logging.INFO, __file__, 1, 'hello', (), None)
    finally:
        LoggingInstrumentor().uninstrument()

    payload = json.loads(StructuredJsonFormatter().format(record))
    assert {'trace_id': payload.get('trace_id'), 'span_id': payload.get('span_id')} == {
        'trace_id': f'{0xABC:032x}',
        'span_id': f'{0xDEF:016x}',
    }


def test_setup_instruments_fastapi(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup instruments the FastAPI app."""
    spy = setup_tracing(monkeypatch)

    assert spy.fastapi_was_instrumented is True


def test_setup_excludes_noise_endpoints_from_fastapi_spans(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup excludes health and metrics endpoints from request spans."""
    spy = setup_tracing(monkeypatch)

    assert spy.fastapi_excluded_urls == tracing_bootstrap.EXCLUDED_URLS_REGEX


def test_setup_converts_sampling_percent_to_ratio(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup converts percentage sampling config to OpenTelemetry ratio."""
    spy = setup_tracing(monkeypatch, tracing_sample_rate_percent=25.0)

    assert spy.sampler is not None and spy.sampler.ratio == 0.25


def test_setup_uses_secure_exporter_for_https_endpoint(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup keeps the OTLP exporter secure for HTTPS endpoints."""
    spy = setup_tracing(monkeypatch, tracing_otlp_endpoint='https://collector.internal:4317')

    assert spy.span_exporter == SpanExporterSpy(endpoint='https://collector.internal:4317/', insecure=False)


def test_setup_uses_insecure_exporter_for_http_endpoint(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup allows insecure OTLP export for HTTP endpoints."""
    spy = setup_tracing(monkeypatch, tracing_otlp_endpoint='http://collector.internal:4317')

    assert spy.span_exporter == SpanExporterSpy(endpoint='http://collector.internal:4317/', insecure=True)


def test_setup_uses_insecure_exporter_for_grpc_endpoint(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup allows insecure OTLP export for plaintext gRPC endpoints."""
    spy = setup_tracing(monkeypatch, tracing_otlp_endpoint='grpc://collector.internal:4317')

    assert spy.span_exporter == SpanExporterSpy(endpoint='grpc://collector.internal:4317', insecure=True)


def test_setup_uses_secure_exporter_for_grpcs_endpoint(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup keeps the OTLP exporter secure for TLS gRPC endpoints."""
    spy = setup_tracing(monkeypatch, tracing_otlp_endpoint='grpcs://collector.internal:4317')

    assert spy.span_exporter == SpanExporterSpy(endpoint='grpcs://collector.internal:4317', insecure=False)


@pytest.mark.parametrize('endpoint', ['grpc://collector.internal:4317', 'grpcs://collector.internal:4317'])
def test_setup_hands_the_exporter_a_usable_grpc_channel_target(monkeypatch: MonkeyPatch, endpoint: str) -> None:
    """The endpoint built for gRPC collectors resolves to a channel target in a real OTLP exporter."""
    spy = setup_tracing(monkeypatch, tracing_otlp_endpoint=endpoint)
    assert spy.span_exporter is not None

    exporter = OTLPSpanExporter(endpoint=spy.span_exporter.endpoint, insecure=spy.span_exporter.insecure)
    try:
        channel_target = exporter._endpoint
    finally:
        exporter.shutdown()

    assert channel_target == 'collector.internal:4317'


def test_setup_attaches_span_processor_to_provider(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup connects the OTLP exporter pipeline to the tracer provider."""
    spy = setup_tracing(monkeypatch)

    assert spy.span_processor_was_attached is True


def test_setup_registers_tracer_provider_globally(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup publishes the configured tracer provider globally."""
    spy = setup_tracing(monkeypatch)

    assert spy.global_provider_was_registered is True


def test_setup_requires_endpoint(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup fails loudly when validation was bypassed and endpoint is missing."""
    spy = TracingBootstrapSpy()
    spy.install(monkeypatch)
    settings = build_settings(tracing_otlp_endpoint=None)

    with pytest.raises(ValueError, match='OBSERVABILITY_TRACING_OTLP_ENDPOINT is required'):
        tracing_bootstrap.setup(app=FastAPI(), settings=settings)

    assert spy.fastapi_was_instrumented is False
    assert spy.span_exporter is None
    assert spy.tracer_provider is None
{%- if cookiecutter.project_type in ["fastapi_db", "fastapi_db_agent"] %}
    assert spy.sqlalchemy_engine is None
{%- endif %}
{%- if cookiecutter.project_type in ["fastapi_agent", "fastapi_db_agent"] %}
    assert spy.agent_instrumentation is None
{%- endif %}


{%- if cookiecutter.project_type in ["fastapi_db", "fastapi_db_agent"] %}
def test_setup_instruments_the_app_database_engine(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup instruments the engine the app queries, so SQL statements get spans."""
    spy = setup_tracing(monkeypatch)

    assert spy.sqlalchemy_engine is async_engine().sync_engine


{%- endif %}
{%- if cookiecutter.project_type in ["fastapi_agent", "fastapi_db_agent"] %}
def test_setup_disables_agent_content_capture(monkeypatch: MonkeyPatch) -> None:
    """Tracing setup disables agent content capture to avoid leaking prompt data."""
    spy = setup_tracing(monkeypatch)

    assert spy.agent_content_capture_disabled is True
{%- endif %}
{%- endif %}
