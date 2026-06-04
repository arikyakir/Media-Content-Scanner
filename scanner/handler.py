"""
Nova Content Scanner — Lambda Handler
Triggered by S3 PutObject, invokes Amazon Nova Lite via Bedrock,
stores results in DynamoDB, and sends SNS alerts for flagged content.
"""

import json
import os
import time
import uuid
import boto3
import logging
from datetime import datetime, timezone, timedelta
from urllib.parse import unquote_plus
from decimal import Decimal

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

bedrock      = boto3.client("bedrock-runtime")
dynamodb     = boto3.resource("dynamodb")
s3_client    = boto3.client("s3")
sns_client   = boto3.client("sns")
rekognition  = boto3.client("rekognition", region_name=os.environ.get("AWS_REGION", "us-east-1"))

RESULTS_TABLE = os.environ["RESULTS_TABLE"]
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]
ACCOUNT_ID = os.environ["ACCOUNT_ID"]
MODEL_ID = os.environ.get("MODEL_ID", "us.amazon.nova-2-lite-v1:0")
TTL_DAYS = int(os.environ.get("TTL_DAYS", "90"))

# Comparison mode: Nova 2 Lite (Bedrock) vs Amazon Rekognition
COMPARISON_MODELS = [
    ("us.amazon.nova-2-lite-v1:0", "Nova 2 Lite"),
    ("aws.rekognition",             "Rekognition"),
]

# Supported file types
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "gif", "webp"}
VIDEO_EXTENSIONS = {"mp4", "mov", "mkv", "webm", "flv", "mpeg", "mpg", "wmv", "3gp"}
DOCUMENT_EXTENSIONS = {"pdf", "txt", "md", "html", "csv"}

BEDROCK_IMAGE_FORMATS = {
    "jpg": "jpeg", "jpeg": "jpeg", "png": "png", "gif": "gif", "webp": "webp",
}
BEDROCK_VIDEO_FORMATS = {
    "mp4": "mp4", "mov": "mov", "mkv": "mkv", "webm": "webm",
    "flv": "flv", "mpeg": "mpeg", "mpg": "mpeg", "wmv": "wmv", "3gp": "three_gp",
}

# ─────────────────────────────────────────────────────────────────────────────
# Analysis prompt — instructs Nova to return structured JSON
# ─────────────────────────────────────────────────────────────────────────────
ANALYSIS_PROMPT = """\
You are a content safety and analysis AI. Analyze this media carefully.
Return ONLY a valid JSON object — no markdown, no explanation, no code fences.

Required JSON structure:
{
  "objects": [
    {
      "label": "person",
      "confidence": 0.95,
      "bounding_box": {
        "x_pct": 0.10,
        "y_pct": 0.05,
        "width_pct": 0.30,
        "height_pct": 0.60
      }
    }
  ],
  "nsfw": {
    "flagged": false,
    "score": 0.02,
    "categories_detected": []
  },
  "pii": {
    "detected": false,
    "types_found": [],
    "details": ""
  },
  "child_safety": {
    "minors_present": false,
    "concern_level": "none",
    "flagged": false,
    "reasoning": ""
  },
  "text_extraction": {
    "text_found": false,
    "content": "",
    "language": "",
    "confidence": 0.0
  },
  "video_summary": "",
  "content_summary": "A brief description of the content.",
  "overall_safe": true,
  "flags": []
}

Field definitions:
- objects[].bounding_box: coordinates as percentage of image dimensions (0.0–1.0)
- nsfw.score: 0.0=clean, 1.0=explicit. Set flagged=true if score >= 0.6
- nsfw.categories_detected: subset of ["explicit_nudity","suggestive_content","violence","gore","hate_symbols","weapons"]
- pii.types_found: subset of ["face","license_plate","credit_card","ssn","phone_number","email","physical_address","passport","government_id","signature"]
- child_safety.concern_level: "none" | "low" | "high"
- child_safety.flagged: true if ANY content sexualizes, exploits, or endangers minors
- text_extraction.content: ALL visible text verbatim
- video_summary: for videos, describe key scenes, timeline, and significant events by timestamp
- flags: all triggered concerns as strings, e.g. ["nsfw_explicit","pii_face","minor_present"]
- overall_safe: false if nsfw.flagged OR child_safety.flagged OR high-risk PII (SSN, credit card, passport)

Return ONLY the JSON object.\
"""


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_ext(key: str) -> str:
    parts = key.rsplit(".", 1)
    return parts[-1].lower() if len(parts) > 1 else ""


def classify_media(ext: str) -> tuple:
    """Returns (media_kind, bedrock_format) or (None, None) if unsupported."""
    if ext in IMAGE_EXTENSIONS:
        return "image", BEDROCK_IMAGE_FORMATS.get(ext, "jpeg")
    if ext in VIDEO_EXTENSIONS:
        return "video", BEDROCK_VIDEO_FORMATS.get(ext, "mp4")
    if ext in DOCUMENT_EXTENSIONS:
        return "document", ext
    return None, None


def float_to_decimal(obj):
    """Recursively convert float → Decimal for DynamoDB."""
    if isinstance(obj, float):
        return Decimal(str(round(obj, 6)))
    if isinstance(obj, dict):
        return {k: float_to_decimal(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [float_to_decimal(i) for i in obj]
    return obj


def parse_nova_response(text: str) -> dict:
    """Strip markdown fences if present and parse JSON."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        # Drop first line (```json or ```) and last line (```)
        text = "\n".join(lines[1:])
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3].rstrip()
    return json.loads(text)


# ─────────────────────────────────────────────────────────────────────────────
# Bedrock invocation
# ─────────────────────────────────────────────────────────────────────────────

def build_media_block(bucket: str, key: str, media_kind: str, fmt: str) -> dict:
    s3_uri = f"s3://{bucket}/{key}"
    s3_location = {"uri": s3_uri, "bucketOwner": ACCOUNT_ID}

    if media_kind == "image":
        return {"image": {"format": fmt, "source": {"s3Location": s3_location}}}
    elif media_kind == "video":
        return {"video": {"format": fmt, "source": {"s3Location": s3_location}}}
    elif media_kind == "document":
        # Nova supports PDF/text as document blocks
        return {
            "document": {
                "format": fmt,
                "name": key.split("/")[-1],
                "source": {"s3Location": s3_location},
            }
        }
    raise ValueError(f"Unknown media_kind: {media_kind}")


def get_model_id(bucket: str, key: str) -> str:
    """Read the model choice from S3 object metadata (set at upload time via presigned POST)."""
    try:
        meta = s3_client.head_object(Bucket=bucket, Key=key)
        model = meta.get("Metadata", {}).get("model", MODEL_ID)
        if model in ("us.amazon.nova-2-lite-v1:0", "aws.rekognition"):
            logger.info(f"Model from object metadata: {model}")
            return model
    except Exception as e:
        logger.warning(f"Could not read object metadata: {e}")
    return MODEL_ID


def invoke_nova(bucket: str, key: str, media_kind: str, fmt: str, model_id: str = None) -> dict:
    if model_id is None:
        model_id = MODEL_ID
    media_block = build_media_block(bucket, key, media_kind, fmt)

    payload = {
        "messages": [
            {
                "role": "user",
                "content": [
                    media_block,
                    {"text": ANALYSIS_PROMPT},
                ],
            }
        ],
        "inferenceConfig": {
            "maxTokens": 4096,
            "temperature": 0.0,
            "topP": 0.1,
        },
    }

    logger.info(f"Invoking {model_id} for {media_kind}: s3://{bucket}/{key}")
    response = bedrock.invoke_model(
        modelId=model_id,
        body=json.dumps(payload),
        contentType="application/json",
        accept="application/json",
    )

    body = json.loads(response["body"].read())
    raw_text = body["output"]["message"]["content"][0]["text"]
    logger.debug(f"Nova raw response (first 500): {raw_text[:500]}")

    return parse_nova_response(raw_text)


# ─────────────────────────────────────────────────────────────────────────────
# Persistence
# ─────────────────────────────────────────────────────────────────────────────

def save_result(
    scan_id: str,
    bucket: str,
    key: str,
    analysis: dict,
    media_kind: str,
    error: str = None,
    model_id: str = None,
    duration_ms: int = None,
) -> dict:
    table = dynamodb.Table(RESULTS_TABLE)
    now = datetime.now(timezone.utc)
    ttl = int((now + timedelta(days=TTL_DAYS)).timestamp())

    overall_safe = analysis.get("overall_safe", True)
    flags = analysis.get("flags", [])

    item = {
        "scan_id": scan_id,
        "created_at": now.isoformat(),
        "scan_date": now.strftime("%Y-%m-%d"),
        "s3_bucket": bucket,
        "s3_key": key,
        "media_type": media_kind or "unknown",
        "model_used":  model_id or MODEL_ID,
        "overall_safe": overall_safe if overall_safe is not None else False,
        "flagged": "yes" if not overall_safe else "no",
        "flags": flags,
        "nsfw_flagged": analysis.get("nsfw", {}).get("flagged", False),
        "nsfw_score": float_to_decimal(analysis.get("nsfw", {}).get("score", 0.0)),
        "pii_detected": analysis.get("pii", {}).get("detected", False),
        "pii_types": analysis.get("pii", {}).get("types_found", []),
        "child_safety_flagged": analysis.get("child_safety", {}).get("flagged", False),
        "child_safety_level": analysis.get("child_safety", {}).get("concern_level", "none"),
        "content_summary": analysis.get("content_summary", ""),
        "text_extracted": analysis.get("text_extraction", {}).get("content", ""),
        "analysis": float_to_decimal(analysis),
        "ttl": ttl,
        "duration_ms": duration_ms if duration_ms is not None else 0,
    }

    if error:
        item["error"] = error
        item["flagged"] = "error"

    table.put_item(Item=item)
    logger.info(
        f"Saved result scan_id={scan_id} safe={overall_safe} flags={flags}"
    )
    return item


# ─────────────────────────────────────────────────────────────────────────────
# Alerting
# ─────────────────────────────────────────────────────────────────────────────

def send_alert(scan_id: str, bucket: str, key: str, analysis: dict):
    nsfw = analysis.get("nsfw", {})
    child = analysis.get("child_safety", {})
    pii = analysis.get("pii", {})
    flags = analysis.get("flags", [])

    lines = [
        "⚠️ CONTENT SAFETY ALERT",
        "",
        f"Scan ID : {scan_id}",
        f"File    : s3://{bucket}/{key}",
        f"Time    : {datetime.now(timezone.utc).isoformat()}",
        "",
        f"Flags   : {', '.join(flags) or 'none'}",
        "",
        "── NSFW ──────────────────────────────",
        f"Flagged  : {nsfw.get('flagged')}",
        f"Score    : {nsfw.get('score', 0):.2f}",
        f"Categories: {', '.join(nsfw.get('categories_detected', [])) or 'none'}",
        "",
        "── PII ───────────────────────────────",
        f"Detected : {pii.get('detected')}",
        f"Types    : {', '.join(pii.get('types_found', [])) or 'none'}",
        f"Details  : {pii.get('details', '')}",
        "",
        "── CHILD SAFETY ──────────────────────",
        f"Flagged  : {child.get('flagged')}",
        f"Level    : {child.get('concern_level')}",
        f"Reasoning: {child.get('reasoning', '')}",
        "",
        "── CONTENT ───────────────────────────",
        analysis.get("content_summary", "N/A"),
    ]

    sns_client.publish(
        TopicArn=SNS_TOPIC_ARN,
        Subject=f"[NOVA SCANNER] Content Safety Alert — {scan_id}",
        Message="\n".join(lines),
    )
    logger.warning(f"Alert sent for scan_id={scan_id}")


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────


# ─────────────────────────────────────────────────────────────────────────────
# Rekognition runner
# ─────────────────────────────────────────────────────────────────────────────



def _reko_poll(get_fn, job_id: str, max_wait: int = 120, interval: int = 5):
    """Poll a Rekognition async job until SUCCEEDED/FAILED or timeout."""
    import time as _time
    waited = 0
    all_pages = []
    while waited < max_wait:
        resp = get_fn(JobId=job_id)
        status = resp.get("JobStatus")
        if status == "FAILED":
            raise RuntimeError(f"Rekognition job failed: {resp.get('StatusMessage', '')}")
        if status == "SUCCEEDED":
            all_pages.append(resp)
            while resp.get("NextToken"):
                resp = get_fn(JobId=job_id, NextToken=resp["NextToken"])
                all_pages.append(resp)
            return all_pages
        _time.sleep(interval)
        waited += interval
    raise TimeoutError(f"Rekognition job {job_id} did not complete within {max_wait}s")


def invoke_rekognition_video(bucket: str, key: str, result: dict) -> dict:
    """Async Rekognition video analysis — labels + content moderation."""
    video_ref = {"S3Object": {"Bucket": bucket, "Name": key}}

    # Start both jobs
    try:
        label_job = rekognition.start_label_detection(
            Video=video_ref,
            MinConfidence=50,
        )["JobId"]
        logger.info(f"Rekognition StartLabelDetection job: {label_job}")
    except Exception as e:
        logger.error(f"StartLabelDetection failed: {e}")
        result["flags"].append("scan_error")
        result["overall_safe"] = False
        return result

    mod_job = None
    try:
        mod_job = rekognition.start_content_moderation(
            Video=video_ref,
            MinConfidence=50,
        )["JobId"]
        logger.info(f"Rekognition StartContentModeration job: {mod_job}")
    except Exception as e:
        logger.warning(f"StartContentModeration failed: {e}")

    # Poll label detection
    try:
        label_pages = _reko_poll(
            lambda **kw: rekognition.get_label_detection(**kw),
            label_job, max_wait=480
        )
        label_map = {}
        for page in label_pages:
            for item in page.get("Labels", []):
                lbl  = item["Label"]
                name = lbl["Name"]
                conf = lbl.get("Confidence", 0)
                if name not in label_map or conf > label_map[name]["conf"]:
                    label_map[name] = {"lbl": lbl, "conf": conf}

        objects = []
        for name, v in sorted(label_map.items(), key=lambda x: -x[1]["conf"]):
            objects.append({
                "label":        name,
                "confidence":   v["conf"] / 100.0,
                "bounding_box": None,  # video labels have no per-frame bbox in aggregated view
            })

        result["objects"] = objects[:25]
        top = [o["label"] for o in result["objects"][:6]]
        if top:
            result["content_summary"] = "Video — detected: " + ", ".join(top)
            result["video_summary"]   = (
                f"Rekognition found {len(objects)} label types. "
                f"Top labels: {', '.join(top)}."
            )
    except Exception as e:
        err_msg = str(e)
        if "Unsupported codec" in err_msg or "format" in err_msg.lower():
            err_msg = (
                "Unsupported video format. Rekognition requires MP4 or MOV (H.264). "
                f"Original: {err_msg}"
            )
        logger.error(f"LabelDetection polling failed: {err_msg}")
        raise RuntimeError(err_msg)  # propagate so save_result captures error field

    # Poll content moderation
    if mod_job:
        try:
            mod_pages = _reko_poll(
                lambda **kw: rekognition.get_content_moderation(**kw),
                mod_job, max_wait=60
            )
            mod_labels = []
            for page in mod_pages:
                for item in page.get("ModerationLabels", []):
                    mod_labels.append(item.get("ModerationLabel", {}))

            if mod_labels:
                top_conf   = max(m.get("Confidence", 0) for m in mod_labels)
                nsfw_score = top_conf / 100.0
                cats = list({m["Name"] for m in mod_labels if m.get("Name")})
                result["nsfw"] = {
                    "score":                nsfw_score,
                    "flagged":              nsfw_score >= 0.5,
                    "categories_detected": cats,
                }
                if nsfw_score >= 0.5:
                    result["overall_safe"] = False
                    result["flags"].append("nsfw")
                    result["child_safety"] = {
                        "flagged":       any("Explicit" in c or "Suggestive" in c for c in cats),
                        "concern_level": "high" if nsfw_score >= 0.8 else "low",
                        "reasoning":     "Moderation labels: " + ", ".join(cats[:4]),
                    }
        except Exception as e:
            logger.warning(f"ContentModeration polling failed: {e}")

    return result

def invoke_rekognition(bucket: str, key: str, media_kind: str) -> dict:
    """
    Run Amazon Rekognition against the S3 object and return results
    normalized to the same schema as the Nova analysis output.
    Video: uses async Start*/Get* APIs with polling (up to 120s).
    Image: uses sync Detect* APIs.
    """
    result = {
        "overall_safe":    True,
        "flags":           [],
        "content_summary": "",
        "objects":         [],
        "nsfw":            {"score": 0.0, "flagged": False, "categories_detected": []},
        "pii":             {"detected": False, "types_found": [], "details": "Not assessed by Rekognition"},
        "child_safety":    {"flagged": False, "concern_level": "none", "reasoning": ""},
        "text_extraction": {"text_found": False, "content": "", "language": "", "confidence": 0.0},
        "video_summary":   "",
    }

    s3_ref = {"S3Object": {"Bucket": bucket, "Name": key}}

    if media_kind == "video":
        return invoke_rekognition_video(bucket, key, result)

    # 1. Label detection (objects + scene summary)
    try:
        labels_resp = rekognition.detect_labels(
            Image=s3_ref, MaxLabels=25, MinConfidence=50
        )
        objects = []
        for label in labels_resp.get("Labels", []):
            instances = label.get("Instances", [])
            conf = label["Confidence"] / 100.0
            if instances:
                for inst in instances:
                    bb = inst.get("BoundingBox", {})
                    objects.append({
                        "label":        label["Name"],
                        "confidence":   conf,
                        "bounding_box": {
                            "left":   bb.get("Left",   0),
                            "top":    bb.get("Top",    0),
                            "width":  bb.get("Width",  0),
                            "height": bb.get("Height", 0),
                        },
                    })
            else:
                objects.append({"label": label["Name"], "confidence": conf, "bounding_box": None})

        result["objects"] = objects
        top = [l["Name"] for l in labels_resp.get("Labels", [])[:6]]
        if top:
            result["content_summary"] = "Detected: " + ", ".join(top)
    except Exception as e:
        logger.warning(f"Rekognition detect_labels failed: {e}")

    # 2. Content moderation (NSFW + child safety)
    try:
        mod_resp   = rekognition.detect_moderation_labels(Image=s3_ref, MinConfidence=50)
        mod_labels = mod_resp.get("ModerationLabels", [])
        if mod_labels:
            max_conf   = max(l["Confidence"] for l in mod_labels) / 100.0
            categories = sorted(set(l["Name"] for l in mod_labels))

            result["nsfw"]["score"]              = round(max_conf, 4)
            result["nsfw"]["flagged"]             = max_conf > 0.5
            result["nsfw"]["categories_detected"] = categories

            explicit_parents = {"Explicit Nudity", "Violence", "Weapons"}
            severe = any(
                l.get("ParentName", "") in explicit_parents or l["Name"] in explicit_parents
                for l in mod_labels
            )
            if severe:
                result["child_safety"].update(
                    flagged=True, concern_level="high",
                    reasoning="Rekognition explicit/violent content: " + ", ".join(categories),
                )
            elif max_conf > 0.5:
                result["child_safety"].update(
                    concern_level="low",
                    reasoning="Moderate content flagged: " + ", ".join(categories),
                )

            if result["nsfw"]["flagged"]:
                result["overall_safe"] = False
                result["flags"].append("nsfw_flagged")
    except Exception as e:
        logger.warning(f"Rekognition detect_moderation_labels failed: {e}")

    # 3. Text extraction (OCR)
    try:
        text_resp = rekognition.detect_text(Image=s3_ref)
        lines = [
            t["DetectedText"]
            for t in text_resp.get("TextDetections", [])
            if t["Type"] == "LINE"
        ]
        if lines:
            line_confs = [
                t["Confidence"]
                for t in text_resp.get("TextDetections", [])
                if t["Type"] == "LINE"
            ]
            result["text_extraction"].update(
                text_found=True,
                content="\n".join(lines),
                confidence=round(sum(line_confs) / len(line_confs) / 100.0, 4),
            )
    except Exception as e:
        logger.warning(f"Rekognition detect_text failed: {e}")

    logger.info(
        f"Rekognition complete for s3://{bucket}/{key}: "
        f"objects={len(result['objects'])} nsfw={result['nsfw']['score']:.4f} "
        f"text={result['text_extraction']['text_found']}"
    )
    return result


def lambda_handler(event, context):
    processed = []

    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key    = unquote_plus(record["s3"]["object"]["key"])

        logger.info(f"Processing: s3://{bucket}/{key}")

        ext = get_ext(key)
        media_kind, fmt = classify_media(ext)

        if not media_kind:
            logger.warning(f"Unsupported file type: {key} (ext='{ext}')")
            continue

        # Run every comparison model for this upload
        for model_id, model_name in COMPARISON_MODELS:
            scan_id = str(uuid.uuid4())
            logger.info(f"  [{model_name}] scan_id={scan_id}")
            try:
                t0 = time.time()
                if model_id == "aws.rekognition":
                    analysis = invoke_rekognition(bucket, key, media_kind)
                else:
                    analysis = invoke_nova(bucket, key, media_kind, fmt, model_id=model_id)
                duration_ms = int((time.time() - t0) * 1000)

                item     = save_result(scan_id, bucket, key, analysis, media_kind, model_id=model_id, duration_ms=duration_ms)

                if not analysis.get("overall_safe", True):
                    send_alert(scan_id, bucket, key, analysis)

                processed.append({
                    "scan_id": scan_id,
                    "key":     key,
                    "model":   model_id,
                    "safe":    analysis.get("overall_safe", True),
                    "flags":   analysis.get("flags", []),
                })

            except json.JSONDecodeError as e:
                logger.error(f"[{model_name}] JSON parse error for {key}: {e}")
                save_result(
                    scan_id, bucket, key,
                    {"flags": ["scan_error"], "overall_safe": False},
                    media_kind,
                    error=f"json_parse_error: {e}",
                    model_id=model_id,
                    duration_ms=int((time.time() - t0) * 1000),
                )

            except Exception as e:
                logger.error(f"[{model_name}] Scan failed for {key}: {e}", exc_info=True)
                save_result(
                    scan_id, bucket, key,
                    {"flags": ["scan_error"], "overall_safe": False},
                    media_kind,
                    error=str(e),
                    model_id=model_id,
                    duration_ms=int((time.time() - t0) * 1000),
                )

    return {"statusCode": 200, "processed": len(processed), "results": processed}
