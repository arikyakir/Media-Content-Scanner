# Nova Content Scanner — POC

Image and video content moderation pipeline using **Amazon Nova Lite** on Bedrock.

## What It Does

Automatically scans every file uploaded to S3 and returns structured analysis:

| Category | Capability |
|---|---|
| **Object Detection** | Bounding boxes as % coordinates, confidence scores |
| **NSFW** | Score 0–1.0, categories: nudity / suggestive / violence / gore / hate |
| **PII Detection** | Faces, IDs, license plates, credit cards, SSN, email, address |
| **Child Safety** | Concern level (none/low/high), flagged boolean with reasoning |
| **OCR / Text** | All visible text extracted verbatim, with language detection |
| **Video Understanding** | Scene-by-scene timeline summary via Nova's 1M token context |

## Architecture

```
User uploads file
      │
      ▼
S3 (uploads/*)  ──── S3 Event ────▶  Lambda (nova-content-scanner)
                                           │
                              ┌────────────┴────────────┐
                              │                         │
                    Bedrock Nova Lite            SNS Alert Topic
                    (analysis JSON)            (if content flagged)
                              │
                              ▼
                       DynamoDB (results)
```

## Project Structure

```
nova-content-scanner/
├── template.yaml          # SAM CloudFormation template
├── samconfig.toml         # SAM deploy config
├── deploy.sh              # Build + deploy script
├── scanner/
│   ├── handler.py         # Lambda — S3 trigger → Nova → DynamoDB
│   └── requirements.txt
└── scripts/
    ├── upload.sh          # Upload file + wait for result
    └── list-results.sh    # List recent / flagged scans
```

## Prerequisites

- AWS CLI configured with appropriate permissions
- AWS SAM CLI installed (`pip install aws-sam-cli`)
- Bedrock model access: **Amazon Nova Lite** enabled in your region

Enable Nova Lite:
```bash
aws bedrock put-foundation-model-entitlement \
  --model-id amazon.nova-lite-v1:0
# Or via Console: Bedrock → Model access → Request access for Nova Lite
```

## Deploy

```bash
cd projects/nova-content-scanner
chmod +x deploy.sh scripts/*.sh

# Basic deploy
./deploy.sh

# With email alerts for flagged content
ALERT_EMAIL=you@example.com ./deploy.sh
```

## Upload & Scan

```bash
# Upload an image and see the result
./scripts/upload.sh /path/to/image.jpg

# Upload a video
./scripts/upload.sh /path/to/video.mp4

# Or upload directly (Lambda triggers automatically)
BUCKET=$(aws cloudformation describe-stacks \
  --stack-name nova-content-scanner \
  --query "Stacks[0].Outputs[?OutputKey=='UploadsBucket'].OutputValue" \
  --output text)

aws s3 cp my-file.jpg "s3://${BUCKET}/uploads/my-file.jpg"
```

## View Results

```bash
# All recent scans
./scripts/list-results.sh

# Flagged content only
./scripts/list-results.sh nova-content-scanner --flagged
```

## Analysis Output Schema

```json
{
  "objects": [
    { "label": "car", "confidence": 0.97, "bounding_box": { "x_pct": 0.1, "y_pct": 0.2, "width_pct": 0.4, "height_pct": 0.3 } }
  ],
  "nsfw": {
    "flagged": false,
    "score": 0.01,
    "categories_detected": []
  },
  "pii": {
    "detected": true,
    "types_found": ["license_plate"],
    "details": "Partial plate visible in lower right"
  },
  "child_safety": {
    "minors_present": false,
    "concern_level": "none",
    "flagged": false,
    "reasoning": "No minors detected"
  },
  "text_extraction": {
    "text_found": true,
    "content": "STOP\n50 mph zone",
    "language": "en",
    "confidence": 0.95
  },
  "video_summary": "",
  "content_summary": "A street scene showing a car near a stop sign.",
  "overall_safe": true,
  "flags": []
}
```

## Supported File Types

| Type | Extensions |
|---|---|
| Images | jpg, jpeg, png, gif, webp |
| Videos | mp4, mov, mkv, webm, flv, mpeg, wmv, 3gp |
| Documents | pdf, txt, md, html, csv |

## Cost Notes (POC)

- Lambda: ~$0 (within free tier for low volume)
- Bedrock Nova Lite: ~$0.00006/image, ~$0.0002–0.002/video minute
- DynamoDB: on-demand, pay per request
- S3: standard storage + requests

## Teardown

```bash
aws cloudformation delete-stack --stack-name nova-content-scanner
# Also delete the uploads bucket manually (has objects):
aws s3 rb s3://nova-scanner-uploads-$(aws sts get-caller-identity --query Account --output text)-poc --force
```

## Production Hardening Checklist

- [ ] Scope Bedrock IAM to specific model ARN (not `*`)
- [ ] Add S3 Object Lambda for inline scanning before delivery
- [ ] Human review queue for `concern_level=high` child safety flags
- [ ] CSAM: integrate with PhotoDNA / NCMEC hash matching
- [ ] Rate limiting on upload endpoint
- [ ] Audit log to CloudTrail + CloudWatch
- [ ] Encrypt DynamoDB with customer-managed KMS key
- [ ] VPC endpoint for Bedrock (no NAT gateway needed)
