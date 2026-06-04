#!/usr/bin/env bash
# upload.sh — Upload an image or video to the scanner and poll for result
# Usage: ./scripts/upload.sh <file> [stack-name]
set -euo pipefail

FILE="${1:-}"
STACK="${2:-nova-content-scanner}"
REGION="${AWS_DEFAULT_REGION:-us-east-1}"

if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
  echo "Usage: $0 <image-or-video-file> [stack-name]"
  exit 1
fi

# Get bucket from stack output
BUCKET=$(aws cloudformation describe-stacks \
  --stack-name "$STACK" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='UploadsBucket'].OutputValue" \
  --output text)

TABLE=$(aws cloudformation describe-stacks \
  --stack-name "$STACK" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='ResultsTable'].OutputValue" \
  --output text)

FILENAME=$(basename "$FILE")
S3_KEY="uploads/${FILENAME}"

echo "▶ Uploading: $FILE → s3://${BUCKET}/${S3_KEY}"
aws s3 cp "$FILE" "s3://${BUCKET}/${S3_KEY}"
echo "✅ Upload complete. Lambda scan triggered."

echo ""
echo "⏳ Waiting for scan result (up to 60s)..."

for i in $(seq 1 12); do
  sleep 5
  RESULT=$(aws dynamodb scan \
    --table-name "$TABLE" \
    --filter-expression "s3_key = :k" \
    --expression-attribute-values "{\":k\":{\"S\":\"${S3_KEY}\"}}" \
    --region "$REGION" \
    --query "Items[0]" \
    --output json 2>/dev/null || echo "null")

  if [ "$RESULT" != "null" ] && [ "$RESULT" != "" ]; then
    echo ""
    echo "═══════════════════════════════════════════════"
    echo "  SCAN RESULT"
    echo "═══════════════════════════════════════════════"
    echo "$RESULT" | python3 -c "
import json, sys
raw = json.load(sys.stdin)
def ddb(v):
    if 'S' in v: return v['S']
    if 'BOOL' in v: return v['BOOL']
    if 'N' in v: return float(v['N'])
    if 'L' in v: return [ddb(i) for i in v['L']]
    if 'M' in v: return {k: ddb(vv) for k, vv in v['M'].items()}
    return v

item = {k: ddb(v) for k, v in raw.items()}
print(f\"Scan ID  : {item.get('scan_id')}\")
print(f\"File     : {item.get('s3_key')}\")
print(f\"Safe     : {item.get('overall_safe')}\")
print(f\"Flags    : {item.get('flags')}\")
print(f\"Summary  : {item.get('content_summary')}\")
analysis = item.get('analysis', {})
nsfw = analysis.get('nsfw', {})
pii  = analysis.get('pii', {})
cs   = analysis.get('child_safety', {})
ocr  = analysis.get('text_extraction', {})
print()
print(f\"NSFW     : score={nsfw.get('score',0):.2f}  flagged={nsfw.get('flagged')}\")
print(f\"PII      : {pii.get('types_found')}\")
print(f\"Child    : level={cs.get('concern_level')}  flagged={cs.get('flagged')}\")
print(f\"OCR text : {ocr.get('content','')[:200]}\")
objs = analysis.get('objects', [])
print(f\"Objects  : {[o.get('label') for o in objs]}\")
"
    exit 0
  fi
  echo "  ... waiting ($((i*5))s)"
done

echo "❌ Timeout — check DynamoDB table: $TABLE"
