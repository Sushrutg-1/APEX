import asyncio
import hmac
import importlib
import io
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from PIL import Image, UnidentifiedImageError
from starlette.concurrency import run_in_threadpool
import torch
from ultralytics.engine.results import Boxes
from ultralytics.trackers.byte_tracker import BYTETracker
from ultralytics import YOLO
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("apex.ai")
logger.setLevel(logging.INFO)
logger.propagate = True

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MAX_DETECTIONS = 100
PERSON_CLASS_ID = 0
inference_lock = asyncio.Lock()
inference_count = 0
tracker_states = {}
tracker_lock = threading.Lock()
model = None
model_ready = False


@dataclass(frozen=True)
class InferenceDevice:
    device: object
    name: str
    gpu_type: str
    acceleration_enabled: bool
    use_half: bool
    reason: str


def _probe_device(device: object) -> None:
    with torch.inference_mode():
        torch.zeros(1, device=device).sum().item()


def _get_directml_device() -> tuple[object, str] | None:
    try:
        directml = importlib.import_module("torch_directml")
        device = directml.device()
        name = "DirectML-compatible GPU"
        get_name = getattr(directml, "device_name", None)
        if callable(get_name):
            try:
                detected_name = get_name(device)
            except TypeError:
                detected_name = get_name()
            if detected_name:
                name = str(detected_name)
        _probe_device(device)
        return device, name
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
        logger.info("DirectML GPU unavailable: %s", error)
        return None


def select_inference_device() -> InferenceDevice:
    configured_device = os.getenv("YOLO_DEVICE", "").strip()
    if configured_device:
        if configured_device.lower() == "cpu":
            return InferenceDevice(
                "cpu", "CPU", "CPU", False, False, "YOLO_DEVICE is set to cpu"
            )
        try:
            device = torch.device(configured_device)
            _probe_device(device)
            is_cuda = device.type == "cuda"
            name = (
                torch.cuda.get_device_name(device)
                if is_cuda
                else str(device)
            )
            return InferenceDevice(
                device,
                name,
                "Dedicated" if is_cuda else "Integrated",
                is_cuda,
                is_cuda,
                "YOLO_DEVICE override",
            )
        except (RuntimeError, ValueError, TypeError) as error:
            logger.warning(
                "Configured YOLO_DEVICE=%s is unavailable; using automatic detection: %s",
                configured_device,
                error,
            )

    if torch.cuda.is_available():
        try:
            device = torch.device("cuda:0")
            _probe_device(device)
            return InferenceDevice(
                device,
                torch.cuda.get_device_name(device),
                "Dedicated",
                True,
                True,
                "CUDA is available",
            )
        except (RuntimeError, OSError, ValueError) as error:
            logger.warning("CUDA initialization failed; trying another backend: %s", error)

    xpu = getattr(torch, "xpu", None)
    if xpu is not None:
        try:
            if xpu.is_available():
                device = torch.device("xpu:0")
                _probe_device(device)
                return InferenceDevice(
                    device,
                    xpu.get_device_name(device),
                    "Integrated",
                    True,
                    False,
                    "PyTorch XPU backend is available",
                )
        except (RuntimeError, OSError, ValueError) as error:
            logger.info("PyTorch XPU GPU unavailable: %s", error)

    directml_device = _get_directml_device()
    if directml_device is not None:
        device, name = directml_device
        return InferenceDevice(
            device,
            name,
            "Integrated",
            True,
            False,
            "torch-directml backend is available",
        )

    return InferenceDevice(
        "cpu",
        "CPU",
        "CPU",
        False,
        False,
        "No supported CUDA, XPU, or DirectML GPU backend is available",
    )


def log_inference_device(selected: InferenceDevice) -> None:
    logger.info(
        "Hardware detection: detectedGpu=%s gpuType=%s selectedDevice=%s "
        "gpuAcceleration=%s fp16=%s reason=%s",
        selected.name,
        selected.gpu_type,
        selected.device,
        selected.acceleration_enabled,
        selected.use_half,
        selected.reason,
    )


def create_tracker() -> BYTETracker:
    return BYTETracker(
        SimpleNamespace(
            track_high_thresh=float(os.getenv("TRACK_HIGH_THRESHOLD", "0.25")),
            track_low_thresh=float(os.getenv("TRACK_LOW_THRESHOLD", "0.1")),
            new_track_thresh=float(os.getenv("TRACK_NEW_THRESHOLD", "0.25")),
            track_buffer=int(os.getenv("TRACK_BUFFER", "30")),
            match_thresh=float(os.getenv("TRACK_MATCH_THRESHOLD", "0.8")),
            fuse_score=os.getenv("TRACK_FUSE_SCORE", "true").lower() == "true",
        )
    )


def get_tracker(camera_id: str) -> BYTETracker:
    with tracker_lock:
        idle_timeout = float(os.getenv("TRACKER_IDLE_TIMEOUT_SECONDS", "300"))
        now = time.monotonic()
        for stale_id, state in list(tracker_states.items()):
            if now - state["last_used_at"] > idle_timeout:
                tracker_states.pop(stale_id, None)
        state = tracker_states.get(camera_id)
        if state is None:
            state = {"tracker": create_tracker(), "last_used_at": now}
            tracker_states[camera_id] = state
        state["last_used_at"] = now
        return state["tracker"]


def reset_tracker(camera_id: str) -> None:
    with tracker_lock:
        tracker_states.pop(camera_id, None)


def apply_tracking(
    detections: list[dict],
    camera_id: str,
    image_width: int,
    image_height: int,
) -> list[dict]:
    tracker = get_tracker(camera_id)
    values = [
        [
            item["x"],
            item["y"],
            item["x"] + item["width"],
            item["y"] + item["height"],
            item["confidence"],
            item["classId"],
        ]
        for item in detections
    ]
    boxes = Boxes(
        torch.tensor(values, dtype=torch.float32).reshape(-1, 6),
        (image_height, image_width),
    )
    tracked = tracker.update(boxes.cpu().numpy())
    tracked_detections = []
    for row in tracked:
        left, top, right, bottom, track_id, _, _, index = row[:8]
        source = detections[int(index)]
        tracked_detections.append(
            {
                **{key: value for key, value in source.items() if key != "classId"},
                "x": max(0.0, float(left)),
                "y": max(0.0, float(top)),
                "width": max(0.0, min(float(right), image_width) - max(float(left), 0.0)),
                "height": max(0.0, min(float(bottom), image_height) - max(float(top), 0.0)),
                "trackId": int(track_id),
            }
        )
    return [item for item in tracked_detections if item["width"] > 0 and item["height"] > 0]


def get_image_size() -> int:
    configured_size = int(os.getenv("YOLO_IMAGE_SIZE", "512"))
    if configured_size < 320 or configured_size > 1280:
        raise ValueError("YOLO_IMAGE_SIZE must be between 320 and 1280")
    return configured_size


def get_person_confidence() -> float:
    configured_threshold = float(os.getenv("PERSON_CONFIDENCE_THRESHOLD", "0.35"))
    if configured_threshold < 0 or configured_threshold > 1:
        raise ValueError("PERSON_CONFIDENCE_THRESHOLD must be between 0 and 1")
    return configured_threshold


def load_model(model_path: Path) -> YOLO:
    return YOLO(str(model_path))


def warmup_model(
    model: YOLO, device: object, image_size: int, use_half: bool
) -> None:
    model.predict(
        source=Image.new("RGB", (640, 640)),
        conf=0.5,
        max_det=1,
        imgsz=image_size,
        device=device,
        half=use_half,
        verbose=False,
    )


def execute_warmup(
    model: YOLO, device: object, image_size: int, use_half: bool
) -> None:
    started_at = time.perf_counter()
    logger.info("YOLO warmup execution started device=%s", device)
    try:
        warmup_model(model, device, image_size, use_half)
    except Exception:
        logger.exception("YOLO warmup execution failed")
        raise
    finally:
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        logger.info("YOLO warmup execution finished in %.1fms", elapsed_ms)


async def initialize_model(app: FastAPI, model_path: Path) -> None:
    global model, model_ready

    started_at = time.perf_counter()
    logger.info("YOLO initialize_model entered")
    try:
        logger.info(
            "YOLO model initialization started: %s device=%s imgsz=%s personConf=%s",
            model_path.name,
            app.state.device,
            app.state.image_size,
            app.state.person_confidence,
        )
        logger.info("YOLO waiting for model loading")
        loaded_model = await run_in_threadpool(load_model, model_path)
        logger.info("YOLO model loading finished: %s", model_path.name)
        model = loaded_model
        app.state.model = loaded_model
        logger.info("YOLO model assigned: %s", model_path.name)
        logger.info("YOLO warmup started")
        logger.info("YOLO warmup submitted to threadpool device=%s", app.state.device)
        logger.info("YOLO waiting for warmup completion")
        try:
            await run_in_threadpool(
                execute_warmup,
                loaded_model,
                app.state.device,
                app.state.image_size,
                app.state.use_half,
            )
        except Exception:
            if app.state.device != "cpu" and app.state.acceleration_enabled:
                logger.exception(
                    "GPU warmup failed; retrying the loaded model on CPU"
                )
                app.state.device = "cpu"
                app.state.use_half = False
                app.state.acceleration_enabled = False
                app.state.gpu_type = "CPU"
                app.state.device_reason = "GPU initialization failed; CPU fallback selected"
                logger.info(
                    "Hardware selection updated: detectedGpu=%s gpuType=CPU "
                    "selectedDevice=cpu gpuAcceleration=False fp16=False reason=%s",
                    app.state.gpu_name,
                    app.state.device_reason,
                )
                await run_in_threadpool(
                    execute_warmup,
                    loaded_model,
                    "cpu",
                    app.state.image_size,
                    False,
                )
                logger.info("GPU initialization fallback to CPU completed")
            else:
                logger.exception("YOLO warmup failed; continuing with the loaded model")
        logger.info("YOLO warmup wait finished device=%s", app.state.device)
        logger.info("YOLO readiness state updating: ready=True")
        model_ready = True
        app.state.inference_ready = True
        logger.info(
            "YOLO readiness state updated: model_ready=%s inference_ready=%s",
            model_ready,
            app.state.inference_ready,
        )
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        logger.info("YOLO warmup completed in %.1fms", elapsed_ms)
    except asyncio.CancelledError:
        logger.info("YOLO warmup cancelled during shutdown")
        raise
    except Exception:
        model_ready = False
        app.state.inference_ready = False
        logger.info(
            "YOLO readiness state updated: model_ready=%s inference_ready=%s",
            model_ready,
            app.state.inference_ready,
        )
        logger.exception("YOLO model initialization or warmup failed")
    finally:
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        logger.info("YOLO initialize_model exited after %.1fms", elapsed_ms)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global model, model_ready

    model_path = Path(os.getenv("YOLO_MODEL") or "yolo11n.pt").expanduser()
    if not model_path.is_absolute() and model_path.parent == Path("."):
        model_path = Path.home() / ".cache" / "apex" / model_path.name
    model_path.parent.mkdir(parents=True, exist_ok=True)
    model = None
    model_ready = False
    app.state.model = None
    app.state.inference_ready = False
    selected_device = select_inference_device()
    log_inference_device(selected_device)
    app.state.device = selected_device.device
    app.state.gpu_name = selected_device.name
    app.state.gpu_type = selected_device.gpu_type
    app.state.acceleration_enabled = selected_device.acceleration_enabled
    app.state.use_half = selected_device.use_half
    app.state.device_reason = selected_device.reason
    app.state.image_size = get_image_size()
    app.state.person_confidence = get_person_confidence()
    logger.info("Scheduling YOLO model initialization after startup")
    warmup_task = asyncio.create_task(initialize_model(app, model_path))
    yield
    warmup_task.cancel()
    try:
        await warmup_task
    except asyncio.CancelledError:
        pass
    model = None
    model_ready = False
    app.state.model = None
    app.state.inference_ready = False


app = FastAPI(title="APEX YOLO Inference", lifespan=lifespan)


def is_model_loaded() -> bool:
    return model is not None


def can_accept_inference() -> bool:
    return is_model_loaded() and model_ready


async def read_jpeg(request: Request) -> bytes:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "image/jpeg":
        raise HTTPException(status_code=415, detail="Content-Type must be image/jpeg")

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared_size = int(content_length)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from error
        if declared_size > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="JPEG image exceeds 8 MB")

    chunks = []
    total_size = 0
    async for chunk in request.stream():
        total_size += len(chunk)
        if total_size > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="JPEG image exceeds 8 MB")
        chunks.append(chunk)

    image_bytes = b"".join(chunks)
    if len(image_bytes) < 3 or not image_bytes.startswith(b"\xff\xd8\xff"):
        raise HTTPException(status_code=400, detail="Request body is not a JPEG image")

    return image_bytes


def get_detections(
    model: YOLO,
    image: Image.Image,
    confidence: float,
    device: object,
    image_size: int,
    person_confidence: float,
    use_half: bool,
) -> tuple[list[dict], float]:
    started_at = time.perf_counter()
    with torch.inference_mode():
        results = model.predict(
            source=image,
            conf=min(confidence, person_confidence),
            max_det=MAX_DETECTIONS,
            imgsz=image_size,
            device=device,
            half=use_half,
            verbose=False,
        )
    inference_ms = (time.perf_counter() - started_at) * 1000
    result = results[0]
    detections = []

    if result.boxes is None:
        return detections, inference_ms

    boxes = result.boxes.xyxy.cpu().tolist()
    class_ids = result.boxes.cls.cpu().tolist()
    confidences = result.boxes.conf.cpu().tolist()
    names = result.names

    for coordinates, class_id, score in zip(boxes, class_ids, confidences):
        minimum_confidence = (
            person_confidence if int(class_id) == PERSON_CLASS_ID else confidence
        )
        if score < minimum_confidence:
            continue
        left, top, right, bottom = coordinates
        x = max(0.0, min(float(left), float(image.width)))
        y = max(0.0, min(float(top), float(image.height)))
        right = max(x, min(float(right), float(image.width)))
        bottom = max(y, min(float(bottom), float(image.height)))

        if right <= x or bottom <= y:
            continue

        detections.append(
            {
                "className": str(names[int(class_id)]),
                "classId": int(class_id),
                "confidence": float(score),
                "x": x,
                "y": y,
                "width": right - x,
                "height": bottom - y,
            }
        )

    return detections, inference_ms


@app.get("/health-check")
async def health_check():
    return {
        "status": "ok",
        "modelLoaded": is_model_loaded(),
        "activeTrackers": len(tracker_states),
    }


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "apex-ai-service",
        "modelLoaded": is_model_loaded(),
    }


@app.get("/ready")
async def ready():
    model_loaded = is_model_loaded()
    inference_accepted = can_accept_inference()
    if not inference_accepted:
        return JSONResponse(
            status_code=503,
            content={
                "status": "not_ready",
                "service": "apex-ai-service",
                "modelLoaded": model_loaded,
                "inferenceAccepted": False,
            },
        )

    return {
        "status": "ready",
        "service": "apex-ai-service",
        "modelLoaded": True,
        "inferenceAccepted": True,
    }


@app.post("/detect")
async def detect(
    request: Request,
    confidence: float = Query(default=0.35, ge=0.0, le=1.0),
):
    expected_token = os.getenv("AI_SERVICE_TOKEN", "")
    supplied_token = request.headers.get("x-ai-service-token", "")
    if expected_token and not hmac.compare_digest(supplied_token, expected_token):
        raise HTTPException(status_code=401, detail="Unauthorized")

    image_bytes = await read_jpeg(request)
    camera_id = request.headers.get("x-camera-id", "default").strip()
    if not camera_id or len(camera_id) > 100:
        raise HTTPException(status_code=400, detail="Invalid x-camera-id")

    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            if image.format != "JPEG":
                raise HTTPException(status_code=400, detail="Request body is not a JPEG image")
            image_width, image_height = image.size
            if image_width * image_height > MAX_IMAGE_PIXELS:
                raise HTTPException(status_code=413, detail="JPEG image dimensions are too large")
            image.load()
            rgb_image = image.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
        raise HTTPException(status_code=400, detail="Unable to decode JPEG image") from error

    if inference_lock.locked():
        raise HTTPException(status_code=429, detail="Inference is busy")
    if not is_model_loaded() or not getattr(app.state, "inference_ready", False):
        raise HTTPException(status_code=503, detail="Inference service is not ready")

    global inference_count
    request_started_at = time.perf_counter()
    async with inference_lock:
        detections, inference_ms = await run_in_threadpool(
            get_detections,
            app.state.model,
            rgb_image,
            confidence,
            app.state.device,
            app.state.image_size,
            app.state.person_confidence,
            app.state.use_half,
        )
        tracking_started_at = time.perf_counter()
        detections = await run_in_threadpool(
            apply_tracking,
            detections,
            camera_id,
            image_width,
            image_height,
        )
        tracking_ms = (time.perf_counter() - tracking_started_at) * 1000
    total_ms = (time.perf_counter() - request_started_at) * 1000
    inference_count += 1
    if inference_count == 1 or inference_count % 25 == 0:
        print(
            f"YOLO inference request={inference_count} "
            f"image={image_width}x{image_height} "
            f"inferenceMs={inference_ms:.1f} trackingMs={tracking_ms:.1f} totalMs={total_ms:.1f} "
            f"detections={len(detections)}"
        )

    return {
        "imageWidth": image_width,
        "imageHeight": image_height,
        "detections": detections,
        "inferenceMs": round(inference_ms, 1),
        "trackingMs": round(tracking_ms, 1),
        "totalMs": round(total_ms, 1),
    }


@app.delete("/trackers/{camera_id}")
async def delete_tracker(camera_id: str, request: Request):
    expected_token = os.getenv("AI_SERVICE_TOKEN", "")
    supplied_token = request.headers.get("x-ai-service-token", "")
    if expected_token and not hmac.compare_digest(supplied_token, expected_token):
        raise HTTPException(status_code=401, detail="Unauthorized")
    reset_tracker(camera_id)
    return {"status": "ok"}
