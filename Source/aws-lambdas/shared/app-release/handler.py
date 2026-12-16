"""
App-release Lambda: GET /mobile/release, behind the API's Cognito
authorizer (Terraform/api-gateway-app-release.tf). Returns the published
APK's release metadata and, for ?src=web|update, a short-lived presigned
download URL -- library.serving.app_release. This file only wires the S3
client.
"""
import logging
import os

import boto3
from botocore.config import Config

from library.serving import app_release

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", force=True)  # AWS Lambda pre-attaches a root handler, so basicConfig() is otherwise a silent no-op
logger = logging.getLogger("app-release")

BUCKET = os.environ["MOBILE_RELEASES_BUCKET_NAME"]

# SigV4 against the bucket's regional endpoint, so a presigned URL works
# without a redirect from the global endpoint. The S3 HEAD is the only
# network call; its timeouts and retries stay inside the Lambda's 10s.
_s3 = boto3.client(
    "s3",
    region_name=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"),
    config=Config(
        signature_version="s3v4", s3={"addressing_style": "virtual"},
        connect_timeout=2, read_timeout=3, retries={"max_attempts": 2, "mode": "standard"},
    ),
)


def lambda_handler(event, context):
    try:
        return app_release.handle(event, _s3, BUCKET, logger)
    except Exception:
        logger.exception("Unhandled error serving /mobile/release")
        return app_release.json_response(500, {"error": "Internal server error"})
