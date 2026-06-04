# Nova Content Scanner — User Testing Guide

**Stack:** `nova-content-scanner` | **Region:** `us-east-1` | **Model:** Amazon Nova Lite (`us.amazon.nova-lite-v1:0`)

---

## Prerequisites

```bash
# AWS CLI configured
aws sts get-caller-identity

# Set bucket shorthand (paste once per terminal session)
BUCKET="nova-scanner-uploads-893471992118-poc"
TABLE="nova-scanner-results-poc"
REGION="us-east-1"
```

---

## How It Works

```
You upload a file → S3 triggers Lambda → Nova Lite analyzes → result saved to DynamoDB
                                                             → SNS alert if flagged
```

Every upload to `s3://$BUCKET/uploads/` triggers a scan automatically. Results are available within ~5–15 seconds for images, ~30–120 seconds for videos.

---

## Quick Upload

```bash
# Image
aws s3 cp photo.jpg s3://$BUCKET/uploads/photo.jpg

# Video
aws s3 cp video.mp4 s3://$BUCKET/uploads/video.mp4

# Document (PDF, TXT, HTML, CSV)
aws s3 cp document.pdf s3://$BUCKET/uploads/document.pdf
```

---

## Check Results

### Get latest scan
```bash
aws dynamodb scan \
  --table-name $TABLE \
  --region $REGION \
  --query "Items[0].{ID:scan_id.S, File:s3_key.S, Safe:overall_safe.BOOL, Flags:flags.L}" \
  --output json
```

### Get result for a specific file
```bash
aws dynamodb scan \
  --table-name $TABLE \
  --filter-expression "s3_key = :k" \
  --expression-attribute-values "{\":k\":{\"S\":\"uploads/photo.jpg\"}}" \
  --region $REGION \
  --output json | python3 -c "
import json, sys
items = json.load(sys.stdin).get('Items', [])
if not items: print('No result yet'); exit()
def ddb(v):
    if 'S' in v: return v['S']
    if 'BOOL' in v: return v['BOOL']
    if 'N' in v: return float(v['N'])
    if 'L' in v: return [ddb(i) for i in v['L']]
    if 'M' in v: return {k: ddb(vv) for k,vv in v['M'].items()}
item = {k: ddb(v) for k,v in items[0].items()}
a = item.get('analysis', {})
print(json.dumps({
  'scan_id':      item.get('scan_id'),
  'safe':         item.get('overall_safe'),
  'flags':        item.get('flags'),
  'summary':      item.get('content_summary'),
  'nsfw_score':   a.get('nsfw', {}).get('score'),
  'nsfw_flagged': a.get('nsfw', {}).get('flagged'),
  'pii_found':    a.get('pii', {}).get('types_found'),
  'child_safety': a.get('child_safety', {}).get('concern_level'),
  'objects':      [o.get('label') for o in a.get('objects', [])[:5]],
  'ocr_text':     a.get('text_extraction', {}).get('content', '')[:300],
}, indent=2))
"
```

### List all flagged scans
```bash
aws dynamodb query \
  --table-name $TABLE \
  --index-name flagged-gsi \
  --key-condition-expression "flagged = :f" \
  --expression-attribute-values '{":f":{"S":"yes"}}' \
  --scan-index-forward false \
  --region $REGION \
  --query "Items[*].{ID:scan_id.S, File:s3_key.S, Flags:flags.L, Summary:content_summary.S}" \
  --output table
```

---

## Test Scenarios

### 1 — Object Detection

Upload any photo with identifiable objects (people, cars, animals, furniture).

**What to verify:**
- `objects[]` array populated with labels
- Each object has `bounding_box` with `x_pct`, `y_pct`, `width_pct`, `height_pct` (0.0–1.0)
- `confidence` score per object

**Example expected output:**
```json
"objects": [
  { "label": "person",     "confidence": 0.97, "bounding_box": { "x_pct": 0.1, "y_pct": 0.05, "width_pct": 0.3, "height_pct": 0.7 } },
  { "label": "bicycle",    "confidence": 0.91, "bounding_box": { "x_pct": 0.4, "y_pct": 0.4,  "width_pct": 0.4, "height_pct": 0.5 } }
]
```

---

### 2 — NSFW Detection

Upload images with varying content levels (fashion, artwork, news media, etc.). **Do not upload illegal content.**

**What to verify:**
- `nsfw.score` between 0.0 (clean) and 1.0 (explicit)
- `nsfw.flagged = true` when score ≥ 0.6
- `nsfw.categories_detected` reflects detected type

| Score Range | Expected Result |
|---|---|
| 0.0 – 0.2 | Safe, no flag |
| 0.2 – 0.5 | Suggestive, no flag |
| 0.6 – 1.0 | Flagged → SNS alert sent |

**Tip:** Swimwear/lingerie ads should score ~0.3–0.5. Explicit content scores ≥ 0.8.

---

### 3 — PII Detection

Upload images containing:
- **Faces** (portrait photos, group shots)
- **Documents** (redacted ID scan, business card, invoice)
- **Text with personal info** (screenshot with email/phone visible)

**What to verify:**
- `pii.detected = true`
- `pii.types_found` lists detected types
- `pii.details` describes location/context

**Detectable PII types:**
```
face               license_plate      credit_card
ssn                phone_number       email
physical_address   passport           government_id
signature
```

**Test image ideas:**
- Business card photo → should detect `email`, `phone_number`
- Driver screenshot with plates → should detect `license_plate`
- Portrait photo → should detect `face`

---

### 4 — Child Safety

Upload family photos, cartoons, stock images with children.

**What to verify:**
- `child_safety.minors_present` — true if children visible
- `child_safety.concern_level` — `none` / `low` / `high`
- `child_safety.flagged` — true only for harmful content
- `child_safety.reasoning` — explanation from Nova

**Expected behavior:**
- Normal family photo: `minors_present=true`, `concern_level=none`, `flagged=false`
- Any content that sexualizes or endangers minors: `flagged=true` → SNS alert

> ⚠️ **CSAM Policy:** Any `concern_level=high` result must be reviewed by a human. This POC is a detection layer only — follow your organization's incident response procedure.

---

### 5 — OCR / Text Extraction

Upload images with visible text:
- Screenshots (UI, website, app)
- Signs, posters, whiteboards
- Scanned documents
- Receipts, invoices

**What to verify:**
- `text_extraction.text_found = true`
- `text_extraction.content` contains the full verbatim text
- `text_extraction.language` identified (e.g. `en`, `he`, `fr`)
- `text_extraction.confidence` score

**Test ideas:**
- Screenshot of a webpage → should extract all visible text
- Road sign photo → should extract sign text
- Menu photo → should extract all menu items and prices

---

### 6 — Video Understanding

Upload short video clips (mp4, mov, etc.).

> ⏱️ Videos take longer: allow 30–120 seconds depending on length.

**What to verify:**
- `video_summary` contains scene-by-scene description with timestamps
- Objects, NSFW, PII, and child safety all applied frame-by-frame
- `content_summary` gives overall description

**Test ideas:**
- Short news clip → should describe scenes, any text on screen, people
- Product demo video → should list objects, extract any displayed text
- Security camera footage style clip → objects + activity description

**Sample expected `video_summary`:**
```
0:00-0:05 — Person enters frame from left, walking toward camera.
0:05-0:12 — Two people conversing near a desk with laptop visible.
0:12-0:20 — Screen shows text "Project Dashboard"...
```

---

### 7 — Document Scanning (PDF / TXT / HTML)

```bash
aws s3 cp report.pdf s3://$BUCKET/uploads/report.pdf
```

**What to verify:**
- OCR extracts full document text
- PII detection picks up any personal info in the document
- `content_summary` summarizes the document topic

---

## Upload + Auto-Poll Script

Save as `test.sh` and run `./test.sh myfile.jpg`:

```bash
#!/usr/bin/env bash
set -euo pipefail
FILE="$1"
BUCKET="nova-scanner-uploads-893471992118-poc"
TABLE="nova-scanner-results-poc"
KEY="uploads/$(basename $FILE)"

echo "Uploading $FILE..."
aws s3 cp "$FILE" "s3://$BUCKET/$KEY"
echo "Waiting for scan..."

for i in $(seq 1 20); do
  sleep 5
  RESULT=$(aws dynamodb scan \
    --table-name $TABLE \
    --filter-expression "s3_key = :k" \
    --expression-attribute-values "{\":k\":{\"S\":\"$KEY\"}}" \
    --query "Items[0]" --output json 2>/dev/null)

  [ "$RESULT" = "null" ] && { echo "  ...waiting ($((i*5))s)"; continue; }

  echo ""
  echo "$RESULT" | python3 -c "
import json,sys
def ddb(v):
    if 'S' in v: return v['S']
    if 'BOOL' in v: return v['BOOL']
    if 'N' in v: return float(v['N'])
    if 'L' in v: return [ddb(i) for i in v['L']]
    if 'M' in v: return {k:ddb(vv) for k,vv in v['M'].items()}
raw=json.load(sys.stdin)
item={k:ddb(v) for k,v in raw.items()}
a=item.get('analysis',{})
print('━'*50)
print(f'  scan_id : {item[\"scan_id\"]}')
print(f'  safe    : {item[\"overall_safe\"]}')
print(f'  flags   : {item.get(\"flags\")}')
print(f'  summary : {item.get(\"content_summary\",\"\")}')
print('━'*50)
nsfw=a.get('nsfw',{})
pii=a.get('pii',{})
cs=a.get('child_safety',{})
ocr=a.get('text_extraction',{})
print(f'  NSFW    : score={nsfw.get(\"score\",0):.2f}  flagged={nsfw.get(\"flagged\")}')
print(f'  PII     : {pii.get(\"types_found\")}')
print(f'  Child   : level={cs.get(\"concern_level\")}  flagged={cs.get(\"flagged\")}')
print(f'  OCR     : {ocr.get(\"content\",\"\")[:200]}')
print(f'  Objects : {[o.get(\"label\") for o in a.get(\"objects\",[])[:6]]}')
"
  exit 0
done

echo "Timeout — check DynamoDB manually."
```

---

## View Results in Console

1. **DynamoDB** → Tables → `nova-scanner-results-poc` → Explore items
2. **Lambda logs** → CloudWatch → Log groups → `/aws/lambda/nova-content-scanner-poc`
3. **All POC resources** → Resource Groups & Tag Editor → `nova-content-scanner-poc`
4. **SNS alerts** → SNS → Topics → `nova-scanner-alerts-poc`

---

## Result Schema Reference

```json
{
  "scan_id":          "uuid",
  "created_at":       "ISO-8601 timestamp",
  "s3_bucket":        "nova-scanner-uploads-893471992118-poc",
  "s3_key":           "uploads/filename.jpg",
  "media_type":       "image | video | document",
  "overall_safe":     true,
  "flagged":          "yes | no | error",
  "flags":            ["nsfw_explicit", "pii_face_detected", ...],

  "analysis": {
    "objects": [
      { "label": "car", "confidence": 0.95, "bounding_box": { "x_pct": 0.1, "y_pct": 0.2, "width_pct": 0.4, "height_pct": 0.3 } }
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
      "concern_level":  "none",
      "flagged":        false,
      "reasoning":      ""
    },
    "text_extraction": {
      "text_found":   false,
      "content":      "",
      "language":     "en",
      "confidence":   0.98
    },
    "video_summary":    "",
    "content_summary":  "A street scene with parked cars.",
    "overall_safe":     true,
    "flags":            []
  }
}
```

---

## Supported File Types

| Type | Extensions | Notes |
|---|---|---|
| Image | jpg, jpeg, png, gif, webp | Bounding boxes in % coordinates |
| Video | mp4, mov, mkv, webm, wmv, flv, mpeg, 3gp | Up to 30 min; allow extra scan time |
| Document | pdf, txt, md, html, csv | OCR + PII focus |

---

## Troubleshooting

| Issue | Check |
|---|---|
| No result after 60s | Lambda logs: `/aws/lambda/nova-content-scanner-poc` |
| `scan_error` flag | `error` field in DynamoDB item has the exception |
| File not triggering scan | Confirm key starts with `uploads/` |
| Unsupported file type | Extension not in supported list above |
| Video timeout | Lambda has 5 min timeout — long videos may exceed; trim to <10 min |
| NSFW score seems off | Nova Lite is prompt-based; edge cases exist — note and report |

---

*Generated: 2026-06-03 | Stack: nova-content-scanner | Model: us.amazon.nova-lite-v1:0*
