import logging
import os
import subprocess
import tempfile
import time

from pathlib import Path
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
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

app = FastAPI(title="Rust Execution Worker")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s level=%(levelname)s service=rust-worker logger=%(name)s %(message)s",
)
logger = logging.getLogger("rust-worker")

resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "rust-worker")})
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
tracer = trace.get_tracer("rust-worker")
FastAPIInstrumentor.instrument_app(app)


class CodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=50_000)


@app.post("/rust_execute")
def execute_code(request: CodeRequest):

    started = time.perf_counter()
    with tracer.start_as_current_span("rust_compile_and_execute") as span:
        span.set_attribute("code.language", "rust")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                source = directory / "main.rs"
                binary = directory / "program"
                source.write_text(request.code)

                compilation = subprocess.run(
                    ["rustc", str(source), "-o", str(binary)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    cwd=directory,
                )

                if compilation.returncode != 0:
                    span.set_attribute("code.status", "error")
                    span.set_status(Status(StatusCode.ERROR, "Rust compilation failed"))
                    logger.info(
                        "trace_id=%s execution finished language=rust status=error stage=compilation",
                        current_trace_id(),
                    )
                    return {
                        "success": False,
                        "stage": "compilation",
                        "stdout": compilation.stdout,
                        "stderr": compilation.stderr,
                        "exit_code": compilation.returncode,
                    }

                execution = subprocess.run(
                    [str(binary)],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    cwd=directory,
                )

                status = "success" if execution.returncode == 0 else "error"
                span.set_attribute("code.status", status)
                logger.info(
                    "trace_id=%s execution finished language=rust status=%s duration_ms=%.1f",
                    current_trace_id(),
                    status,
                    (time.perf_counter() - started) * 1000,
                )
                return {
                    "success": execution.returncode == 0,
                    "stage": "execution",
                    "stdout": execution.stdout,
                    "stderr": execution.stderr,
                    "exit_code": execution.returncode,
                }

        except subprocess.TimeoutExpired as error:
            span.set_attribute("code.status", "error")
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, "execution timeout"))
            logger.warning(
                "trace_id=%s execution failed language=rust status=error reason=timeout",
                current_trace_id(),
            )
            raise HTTPException(status_code=504, detail="Execution timed out")
