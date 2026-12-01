#!/usr/bin/env python3
"""
Simulate a Jenkins test run upload to a policy-capable external object store.
Do not use this with the bundled single-root store. Supply a dedicated uploader
credential through DROP_FOLDER_UPLOAD_ACCESS_KEY / DROP_FOLDER_UPLOAD_SECRET_KEY;
the script deliberately never falls back to the backend's MINIO credentials.

The files go to <project>/runs/<build>/ and upload_complete.json is written
last. Ingestion is then triggered one of two ways:

* WEBHOOK_SECRET unset: nothing is called. A server configured with
  DROP_FOLDER_PRINCIPAL_ISOLATION=true and the drop_folder_watcher feature flag
  enabled finds the new sentinel and queues ingestion within about a minute.
* WEBHOOK_SECRET set (an external MinIO that sends notifications): the script
  also POSTs a real MinIO ObjectCreated event (Records[].s3.bucket.name +
  the URL-encoded Records[].s3.object.key) to /webhooks/minio, so the run is
  queued at once. The watcher and the webhook may both queue it; the
  ingestion's Redis dedup on the prefix keeps it to one run.
"""
import json
import os
import sys
import time
import uuid
from urllib.parse import quote_plus

import boto3
from botocore.client import Config
import httpx

# ── Config ─────────────────────────────────────────────────────────────────
PROJECT_ID    = sys.argv[1] if len(sys.argv) > 1 else "demo-project"
BUILD_NUMBER  = sys.argv[2] if len(sys.argv) > 2 else f"build-{int(time.time())}"
BUCKET        = os.getenv("MINIO_BUCKET_NAME", "test-telemetry")
PREFIX        = f"{PROJECT_ID}/runs/{BUILD_NUMBER}"

MINIO_ENDPOINT   = os.getenv("MINIO_ENDPOINT", "minio:9000")
UPLOAD_ACCESS_KEY = os.getenv("DROP_FOLDER_UPLOAD_ACCESS_KEY", "")
UPLOAD_SECRET_KEY = os.getenv("DROP_FOLDER_UPLOAD_SECRET_KEY", "")
WEBHOOK_SECRET   = os.getenv("WEBHOOK_SECRET", "")
BACKEND_URL      = os.getenv("BACKEND_URL", "http://localhost:8000")

if not UPLOAD_ACCESS_KEY or not UPLOAD_SECRET_KEY:
    raise SystemExit(
        "Refusing to use the backend/root S3 credential. Set dedicated "
        "DROP_FOLDER_UPLOAD_ACCESS_KEY and DROP_FOLDER_UPLOAD_SECRET_KEY values "
        "for a principal restricted to this project's prefix."
    )

print(f"🚀  Simulating upload  project={PROJECT_ID}  build={BUILD_NUMBER}")

# ── MinIO client ───────────────────────────────────────────────────────────
s3 = boto3.client(
    "s3",
    endpoint_url=f"http://{MINIO_ENDPOINT}",
    aws_access_key_id=UPLOAD_ACCESS_KEY,
    aws_secret_access_key=UPLOAD_SECRET_KEY,
    config=Config(signature_version="s3v4"),
    region_name="us-east-1",
)

# ── Sample test result files ───────────────────────────────────────────────
allure_pass = {
    "uuid": str(uuid.uuid4()),
    "name": "testPaymentSuccess",
    "fullName": "com.company.PaymentTest.testPaymentSuccess",
    "status": "passed",
    "start": 1710000000000,
    "stop": 1710000003200,
    "labels": [
        {"name": "suite",     "value": "PaymentSuite"},
        {"name": "testClass", "value": "com.company.PaymentTest"},
        {"name": "feature",   "value": "Payments"},
        {"name": "severity",  "value": "critical"},
    ],
    "steps": [
        {"name": "POST /api/v1/payments/charge", "status": "passed"},
        {"name": "Assert response 200",          "status": "passed"},
    ],
    "attachments": [],
}

allure_fail = {
    "uuid": str(uuid.uuid4()),
    "name": "testPaymentGatewayTimeout",
    "fullName": "com.company.PaymentTest.testPaymentGatewayTimeout",
    "status": "failed",
    "start": 1710000010000,
    "stop": 1710000015432,
    "labels": [
        {"name": "suite",     "value": "PaymentSuite"},
        {"name": "testClass", "value": "com.company.PaymentTest"},
        {"name": "feature",   "value": "Payments"},
        {"name": "severity",  "value": "critical"},
        {"name": "owner",     "value": "qa-team"},
    ],
    "statusDetails": {
        "message": "java.lang.AssertionError: Expected status 200 but was 500",
        "trace": (
            "java.lang.AssertionError: Expected status 200 but was 500\n"
            "\tat com.company.PaymentTest.testPaymentGatewayTimeout(PaymentTest.java:87)"
        ),
    },
    "steps": [
        {"name": "POST /api/v1/payments/charge", "status": "failed"},
        {"name": "Assert response 200",          "status": "failed"},
    ],
    "attachments": [],
}

allure_skip = {
    "uuid": str(uuid.uuid4()),
    "name": "testRefundPending",
    "fullName": "com.company.PaymentTest.testRefundPending",
    "status": "skipped",
    "start": 1710000020000,
    "stop": 1710000020100,
    "labels": [
        {"name": "suite",     "value": "PaymentSuite"},
        {"name": "testClass", "value": "com.company.PaymentTest"},
        {"name": "feature",   "value": "Payments"},
    ],
    "steps": [],
    "attachments": [],
}

testng_xml = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="PaymentSuite" tests="3" failures="1" skipped="1" time="18.732">
  <testcase classname="com.company.PaymentTest" name="testPaymentSuccess" time="3.200"/>
  <testcase classname="com.company.PaymentTest" name="testPaymentGatewayTimeout" time="5.432">
    <failure message="Expected status 200 but was 500">java.lang.AssertionError at PaymentTest.java:87</failure>
  </testcase>
  <testcase classname="com.company.PaymentTest" name="testRefundPending" time="0.100">
    <skipped/>
  </testcase>
</testsuite>
"""

# ── Upload files ───────────────────────────────────────────────────────────
uploads = [
    (f"{PREFIX}/allure/test-pass-result.json",  json.dumps(allure_pass).encode()),
    (f"{PREFIX}/allure/test-fail-result.json",  json.dumps(allure_fail).encode()),
    (f"{PREFIX}/allure/test-skip-result.json",  json.dumps(allure_skip).encode()),
    (f"{PREFIX}/testng/TEST-PaymentSuite.xml",  testng_xml.encode()),
]

print("📤  Uploading test result files…")
for key, body in uploads:
    s3.put_object(Bucket=BUCKET, Key=key, Body=body)
    print(f"   uploaded: {key}")

# ── Write sentinel file ────────────────────────────────────────────────────
sentinel = {
    "build_number":   BUILD_NUMBER,
    "project_id":     PROJECT_ID,
    "jenkins_job":    "api-regression-pipeline",
    "trigger_source": "push",
    "branch":         "main",
    "commit_hash":    "abc123def456",
    "ocp_pod_name":   f"test-runner-{uuid.uuid4().hex[:8]}",
    "ocp_namespace":  "qa-testing",
}
sentinel_key = f"{PREFIX}/upload_complete.json"
s3.put_object(Bucket=BUCKET, Key=sentinel_key, Body=json.dumps(sentinel).encode())
print(f"📤  Wrote sentinel:  {sentinel_key}")

# ── Trigger ingestion ─────────────────────────────────────────────────────
result: dict = {}
if WEBHOOK_SECRET:
    # The shape MinIO really sends (the handler reads Records[].s3, decodes the
    # URL-encoded key and checks the bucket against MINIO_BUCKET_NAME).
    webhook_payload = {
        "EventName": "s3:ObjectCreated:Put",
        "Key":       f"{BUCKET}/{sentinel_key}",
        "Records":   [{
            "eventName": "s3:ObjectCreated:Put",
            "s3": {
                "bucket": {"name": BUCKET},
                "object": {"key": quote_plus(sentinel_key, safe=""), "size": len(json.dumps(sentinel))},
            },
        }],
    }
    print("🔔  WEBHOOK_SECRET is set: calling the MinIO webhook endpoint…")
    resp = httpx.post(
        f"{BACKEND_URL}/webhooks/minio",
        json=webhook_payload,
        headers={"Authorization": f"Bearer {WEBHOOK_SECRET}"},
        timeout=10,
    )
    resp.raise_for_status()
    result = resp.json()
    print(f"   Response: {result}")
else:
    print("⏳  No webhook call (WEBHOOK_SECRET unset): an isolation-enabled watcher")
    print("    with the drop_folder_watcher flag enabled queues this build within")
    print("    about a minute. It needs the beat and worker processes running.")

print()
print("✅  Simulation complete!")
print(f"   Project:  {PROJECT_ID}")
print(f"   Build:    {BUILD_NUMBER}")
print(f"   Task ID:  {result.get('task_id', 'n/a (queued by the drop-folder watcher)')}")
print()
print("   Watch logs:    docker compose logs -f backend worker beat")
print("   Dashboard:     http://localhost:3000")
