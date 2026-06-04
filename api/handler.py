"""
Nova Content Scanner — Public API Lambda
Handles presigned S3 uploads + results retrieval for the frontend.
No AWS credentials needed by end users.
"""

import json
import os
import uuid
import logging
import boto3
from botocore.config import Config
from decimal import Decimal
from urllib.parse import unquote

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# Force SigV4 — required for all new S3 buckets (SigV2 deprecated)
s3 = boto3.client(
    "s3",
    region_name=os.environ.get("AWS_REGION", "us-east-1"),
    config=Config(signature_version="s3v4"),
)
dynamodb    = boto3.resource("dynamodb")

UPLOADS_BUCKET  = os.environ["UPLOADS_BUCKET"]
RESULTS_TABLE   = os.environ["RESULTS_TABLE"]
MAX_BYTES       = 100 * 1024 * 1024  # 100 MB hard limit enforced by S3 presign policy
PREVIEW_TTL     = 3600               # 1 h presigned GET URL

SUPPORTED_MODELS = {
    "us.amazon.nova-2-lite-v1:0": "Nova 2 Lite",
    "aws.rekognition":            "Rekognition",
}
DEFAULT_MODEL = "us.amazon.nova-2-lite-v1:0"

ALLOWED_MIME = {
    # Images
    "image/jpeg", "image/jpg", "image/png", "image/gif", "image/webp",
    # Video
    "video/mp4", "video/quicktime", "video/x-matroska", "video/webm",
    "video/x-flv", "video/mpeg", "video/x-ms-wmv", "video/3gpp",
    # Documents
    "application/pdf", "text/plain", "text/html", "text/csv",
}

CORS = {
    "Access-Control-Allow-Origin":  "*",
    "Access-Control-Allow-Headers": "Content-Type,X-Amz-Date,Authorization",
    "Access-Control-Allow-Methods": "GET,OPTIONS",
}


# ─── helpers ─────────────────────────────────────────────────────────────────

def resp(status: int, body, extra_headers: dict = None):
    headers = {"Content-Type": "application/json", **CORS}
    if extra_headers:
        headers.update(extra_headers)
    return {"statusCode": status, "headers": headers, "body": json.dumps(body, default=_serial)}


def _serial(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, set):
        return list(obj)
    raise TypeError(f"Not serializable: {type(obj)}")


def _ddb(v):
    """Recursively flatten DynamoDB typed values to plain Python."""
    if isinstance(v, Decimal): return float(v)
    if isinstance(v, dict):    return {k: _ddb(vv) for k, vv in v.items()}
    if isinstance(v, list):    return [_ddb(i) for i in v]
    if isinstance(v, set):     return list(v)
    return v


def presigned_get(bucket: str, key: str) -> str:
    try:
        return s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket, "Key": key},
            ExpiresIn=PREVIEW_TTL,
        )
    except Exception:
        return ""


# ─── handlers ────────────────────────────────────────────────────────────────

def handle_presign(qs: dict):
    filename     = qs.get("filename", "upload")
    content_type = qs.get("type", "")
    model_id     = qs.get("model", DEFAULT_MODEL)

    if content_type not in ALLOWED_MIME:
        return resp(400, {"error": f"File type not allowed: {content_type}"})

    if model_id not in SUPPORTED_MODELS:
        return resp(400, {"error": f"Unsupported model: {model_id}"})

    upload_id = str(uuid.uuid4())
    safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in filename)[:128]
    key       = f"uploads/{upload_id}/{safe_name}"

    # Embed model choice as S3 object metadata — scanner Lambda reads it at scan time
    presign = s3.generate_presigned_post(
        Bucket     = UPLOADS_BUCKET,
        Key        = key,
        Fields     = {
            "Content-Type":       content_type,
            "x-amz-meta-model":   model_id,
        },
        Conditions = [
            {"Content-Type":       content_type},
            {"x-amz-meta-model":   model_id},
            ["content-length-range", 1, MAX_BYTES],
        ],
        ExpiresIn = 300,
    )

    return resp(200, {
        "upload_url":    presign["url"],
        "upload_fields": presign["fields"],
        "key":           key,
        "upload_id":     upload_id,
        "model_id":      model_id,
        "model_name":    SUPPORTED_MODELS[model_id],
    })


def handle_result(qs: dict, method: str = "GET"):
    key = unquote(qs.get("key", "").strip())
    if not key:
        return resp(400, {"error": "Missing key parameter"})

    table  = dynamodb.Table(RESULTS_TABLE)

    if method == "DELETE":
        # Find all DynamoDB records for this key and delete them
        result = table.scan(
            FilterExpression          = "s3_key = :k",
            ExpressionAttributeValues = {":k": key},
        )
        items = result.get("Items", [])
        if not items:
            return resp(404, {"error": "Not found"})
        with table.batch_writer() as batch:
            for item in items:
                batch.delete_item(Key={"scan_id": item["scan_id"]})
        # Also delete the S3 object
        try:
            s3.delete_object(Bucket=UPLOADS_BUCKET, Key=key)
        except Exception as e:
            logger.warning(f"S3 delete failed for {key}: {e}")
        logger.info(f"Deleted scan for key={key} ({len(items)} record(s))")
        return resp(200, {"deleted": True, "key": key, "records": len(items)})

    # GET — return all model results for this key, sorted by model name
    result = table.scan(
        FilterExpression          = "s3_key = :k",
        ExpressionAttributeValues = {":k": key},
    )
    items = result.get("Items", [])
    if not items:
        return resp(404, {"status": "pending", "message": "Scan in progress"})

    MODEL_ORDER = ["us.amazon.nova-2-lite-v1:0", "aws.rekognition"]
    MODEL_NAMES_MAP = {
        "us.amazon.nova-2-lite-v1:0": "Nova 2 Lite",
        "aws.rekognition":            "Rekognition",
    }

    # Sort results by canonical model order
    def model_sort_key(item):
        mid = item.get("model_used", "")
        return MODEL_ORDER.index(mid) if mid in MODEL_ORDER else 99

    items_sorted = sorted([_ddb(i) for i in items], key=model_sort_key)

    # Attach model display name and presigned preview URL
    preview_url = presigned_get(UPLOADS_BUCKET, key)
    for r in items_sorted:
        r["model_name"] = MODEL_NAMES_MAP.get(r.get("model_used", ""), r.get("model_used", "Unknown"))
        r["preview_url"] = preview_url

    # If only one result is ready, still return it (partial — other model still scanning)
    return resp(200, {
        "key":        key,
        "preview_url": preview_url,
        "results":    items_sorted,
        "complete":   len(items_sorted) >= len(MODEL_ORDER),
    })


def handle_results(qs: dict):
    limit = min(int(qs.get("limit", 20)), 50)

    table  = dynamodb.Table(RESULTS_TABLE)
    result = table.scan(Limit=200)           # over-fetch; deduplicate by s3_key
    items  = [_ddb(i) for i in result.get("Items", [])]
    items.sort(key=lambda x: x.get("created_at", ""), reverse=True)

    # Deduplicate: one sidebar entry per s3_key (comparison: take worst-case safety)
    seen = {}
    for it in items:
        key = it.get("s3_key", "")
        if key not in seen:
            seen[key] = {
                "scan_id":        it.get("scan_id"),
                "created_at":     it.get("created_at"),
                "s3_key":         key,
                "media_type":     it.get("media_type"),
                "overall_safe":   it.get("overall_safe"),
                "flagged":        it.get("flagged"),
                "flags":          it.get("flags", []),
                "nsfw_score":     it.get("nsfw_score", 0),
                "content_summary": it.get("content_summary", ""),
                "preview_url":    presigned_get(UPLOADS_BUCKET, key),
                "model_used":     it.get("model_used", ""),
            }
        else:
            # If any model flagged it unsafe, mark the whole file unsafe
            if it.get("overall_safe") is False:
                seen[key]["overall_safe"] = False
                seen[key]["flagged"] = "yes"
                seen[key]["flags"] = list(set(seen[key]["flags"]) | set(it.get("flags", [])))

    slim = list(seen.values())[:limit]
    return resp(200, {"count": len(slim), "items": slim})


# ─── router ──────────────────────────────────────────────────────────────────

def lambda_handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path   = event.get("rawPath", "/")
    qs     = event.get("queryStringParameters") or {}

    logger.info(f"{method} {path} qs={qs}")

    if method == "OPTIONS":
        return {"statusCode": 200, "headers": CORS, "body": ""}

    if path == "/models":
        return resp(200, {"models": [
            {"id": k, "name": v} for k, v in SUPPORTED_MODELS.items()
        ], "default": DEFAULT_MODEL})
    if path == "/presign":
        return handle_presign(qs)
    if path == "/result":
        return handle_result(qs, method=method)
    if path == "/results":
        return handle_results(qs)

    return resp(404, {"error": "Not found"})
