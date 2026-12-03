
import logging
import os
import time
import uuid

import httpx

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s level=%(levelname)s service=app-api logger=%(name)s %(message)s",
)
logger = logging.getLogger("app-api")

shared_codes = {}

app = FastAPI()

resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "app-api")})
tracer_provider = TracerProvider(resource=resource)
tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(tracer_provider)


def current_trace_id():
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else ""

metric_reader = PeriodicExportingMetricReader(OTLPMetricExporter())
metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[metric_reader]))
tracer = trace.get_tracer("app-api")
meter = metrics.get_meter("app-api")
execution_total = meter.create_counter("code_execution_total", unit="1")
execution_duration = meter.create_histogram("code_execution_duration", unit="ms")
execution_errors = meter.create_counter("code_execution_errors_total", unit="1")

FastAPIInstrumentor.instrument_app(app)
HTTPXClientInstrumentor().instrument()

# Execution workers
PY_WORKER_URL = "http://python-worker-sv:8001/py_execute"
RUST_WORKER_URL = "http://rust-worker-sv:8002/rust_execute"

# IPFS Kubo
IPFS_API_URL = "http://ipfs:5001/api/v0"
IPFS_GATEWAY_URL = "http://ipfs:8080/ipfs"

class CodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=50_000)
    language: str


class ShareRequest(BaseModel):
    code: str = Field(min_length=1, max_length=50_000)
    language: str
    title: str = Field(default="Untitled", max_length=100)


# --------------
# Healtch Check endpoit
#---------------

@app.get("/healtcheck")
async def health():
    return {
        "status" : "ok",
        "title" : "healtcheck"
    }

# ---------------
# CODE EXECUTION
# -----------

@app.post("/run")
async def run_code(request: CodeRequest):

    if request.language == "python":
        worker_url = PY_WORKER_URL

    elif request.language == "rust":
        worker_url = RUST_WORKER_URL

    else:
        raise HTTPException(
            status_code=400,
            detail="Unsupported language"
        )

    started = time.perf_counter()
    status = "error"
    with tracer.start_as_current_span("code_execution") as span:
        span.set_attribute("code.language", request.language)
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                response = await client.post(worker_url, json={"code": request.code})
                response.raise_for_status()
                result = response.json()

            status = "error" if result.get("success") is False else "success"
            span.set_attribute("code.status", status)
            if status == "error":
                span.set_status(Status(StatusCode.ERROR, "worker execution failed"))
            logger.info(
                "trace_id=%s execution finished language=%s status=%s",
                current_trace_id(),
                request.language,
                status,
            )
            return result

        except httpx.TimeoutException as error:
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, "worker timeout"))
            raise HTTPException(status_code=504, detail="Worker request timed out")

        except httpx.HTTPStatusError as error:
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, "worker returned an error"))
            raise HTTPException(status_code=502, detail="Worker returned an error")

        except httpx.RequestError as error:
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, "worker unavailable"))
            raise HTTPException(status_code=503, detail="Worker is unavailable")

        finally:
            attributes = {"language": request.language, "status": status}
            execution_total.add(1, attributes)
            execution_duration.record((time.perf_counter() - started) * 1000, attributes)
            if status == "error":
                execution_errors.add(1, attributes)


# -----------------
# SHARE CODE THROUGH IPFS
# ---------------

@app.post("/share")
async def share_code(request: ShareRequest):

    if request.language not in ["python", "rust"]:
        raise HTTPException(
            status_code=400,
            detail="Unsupported language"
        )

    try:
        async with httpx.AsyncClient(timeout=30) as client:

            response = await client.post(
                f"{IPFS_API_URL}/add",
                files={
                    "file": (
                        "code.txt",
                        request.code.encode("utf-8"),
                        "text/plain"
                    )
                },
                params={"pin": "true"}
            )

            response.raise_for_status()

            try:
                cid = response.json()["Hash"]
            except (ValueError, KeyError, TypeError):
                raise HTTPException(
                    status_code=502,
                    detail="IPFS returned an invalid upload response",
                )
            if not isinstance(cid, str) or not cid:
                raise HTTPException(
                    status_code=502,
                    detail="IPFS returned an invalid upload response",
                )

            # Generate application share ID
            share_id = uuid.uuid4()

            shared_codes[str(share_id)] = {
                "cid": cid,
                "language": request.language,
                "title": request.title,
            }

            return {
                "success": True,
                "share_id": str(share_id),
                "cid": cid,
                "share_url": f"https://ipfs.io/ipfs/{cid}",
            }

    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504,
            detail="IPFS upload timed out"
        )

    except httpx.HTTPStatusError:
        raise HTTPException(
            status_code=502,
            detail="IPFS returned an error"
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=503,
            detail="IPFS node is unavailable"
        )


# -----------------
# RETRIEVE SHARED CODE
# -----------------

@app.get("/share/{share_id}")
async def get_shared_code(share_id: str):
    try:
        parsed_share_id = uuid.UUID(share_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Shared code not found")

    share = shared_codes.get(str(parsed_share_id))

    if not share:
        raise HTTPException(
            status_code=404,
            detail="Shared code not found"
        )

    cid = share["cid"]

    try:
        async with httpx.AsyncClient(timeout=30) as client:

            response = await client.get(
                f"{IPFS_GATEWAY_URL}/{cid}"
            )

            response.raise_for_status()

            return {
                "success": True,
                "title": share["title"],
                "language": share["language"],
                "cid": cid,
                "code": response.text
            }

    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504,
            detail="IPFS retrieval timed out"
        )

    except httpx.HTTPStatusError:
        raise HTTPException(
            status_code=502,
            detail="Could not retrieve content from IPFS"
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=503,
            detail="IPFS node is unavailable"
        )
