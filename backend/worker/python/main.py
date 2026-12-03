
import asyncio
import logging
import os
import time

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from wasi_python import run_async
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode

app = FastAPI(title="Python Execution Worker")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s level=%(levelname)s service=python-worker logger=%(name)s %(message)s",
)
logger = logging.getLogger("python-worker")

resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "python-worker")})
tracer_provider = TracerProvider(resource=resource)
tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(tracer_provider)


def current_trace_id():
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else ""


metrics.set_meter_provider(
    MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
    )
)
tracer = trace.get_tracer("python-worker")
FastAPIInstrumentor.instrument_app(app)


class CodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=50_000)


@app.post("/py_execute")
async def execute_code(request: CodeRequest):

    started = time.perf_counter()
    with tracer.start_as_current_span("wasm_execution") as span:
        span.set_attribute("code.language", "python")
        try:
            async with asyncio.timeout(15):
                result = await run_async(
                    ["-c", request.code],
                    deadline_s=10,
                    memory_bytes=256 * 1024 * 1024,
                    output_bytes=1_000_000,
                    fuel=500_000_000,
                )

            success = result.exit_code == 0 and result.trapped is None
            status = "success" if success else "error"
            span.set_attribute("code.status", status)
            logger.info(
                "trace_id=%s execution finished language=python status=%s duration_ms=%.1f",
                current_trace_id(),
                status,
                (time.perf_counter() - started) * 1000,
            )
            return {
                "success": success,
                "exit_code": result.exit_code,
                "stdout": result.stdout.decode(errors="replace"),
                "stderr": result.stderr.decode(errors="replace"),
                "trapped": result.trapped,
                "fuel_used": result.fuel_used,
                "truncated": list(result.truncated),
            }

        except TimeoutError as error:
            span.set_attribute("code.status", "error")
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, "execution timeout"))
            logger.warning(
                "trace_id=%s execution failed language=python status=error reason=timeout",
                current_trace_id(),
            )
            raise HTTPException(status_code=504, detail="Execution timed out")

        except Exception as error:
            span.set_attribute("code.status", "error")
            span.set_status(Status(StatusCode.ERROR, "worker execution failed"))
            logger.error(
                "trace_id=%s execution failed language=python status=error reason=worker_error",
                current_trace_id(),
            )
            raise HTTPException(status_code=500, detail="Worker execution failed")
