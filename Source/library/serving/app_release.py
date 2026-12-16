"""
GET /mobile/release: the published APK's release metadata (the S3 object's
user metadata, written by mobile_sync_deploy.yml -- Terraform/
s3-mobile-releases.tf). The route has a Cognito authorizer, so only a
signed-in user sees a release or gets a download link.

?src=web|update asks for a download as well: the body then carries a
presigned S3 URL for that exact object version, valid for
DOWNLOAD_URL_SECONDS, so the sha256 returned always matches the bytes
downloaded. Each download is logged with the caller (`app_download`), which
the application dashboard's download widgets read.
"""
from __future__ import annotations

import json
import logging

from botocore.exceptions import ClientError

from library.serving.api_response import json_response

APK_KEY = "app/sports-predictor.apk"
DOWNLOAD_URL_SECONDS = 300
DOWNLOAD_SOURCES = ("web", "update")
APK_FILENAME = "sports-predictor.apk"


def _caller(event: dict) -> tuple[str | None, str | None]:
    claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}
    return claims.get("sub"), claims.get("cognito:username") or claims.get("username")


def _header(event: dict, name: str) -> str | None:
    wanted = name.lower()
    for key, value in (event.get("headers") or {}).items():
        if key.lower() == wanted:
            return value
    return None


def release_from_head(head: dict) -> dict | None:
    """The release fields of a HeadObject response, or None when the
    object lacks them."""
    metadata = head.get("Metadata") or {}
    try:
        version_code = int(metadata.get("version-code", ""))
    except ValueError:
        return None
    version_name = metadata.get("version-name")
    sha256 = metadata.get("sha256")
    if not version_name or not sha256:
        return None
    return {
        "versionCode": version_code,
        "versionName": version_name,
        "sha256": sha256,
        "sizeBytes": head.get("ContentLength"),
        "notes": metadata.get("notes") or None,
    }


def handle(event: dict, s3_client, bucket: str, logger: logging.Logger) -> dict:
    source = (event.get("queryStringParameters") or {}).get("src")
    if source is not None and source not in DOWNLOAD_SOURCES:
        return json_response(400, {"error": "src must be one of: " + ", ".join(DOWNLOAD_SOURCES)})

    try:
        head = s3_client.head_object(Bucket=bucket, Key=APK_KEY)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return json_response(404, {"error": "No release published"})
        raise

    release = release_from_head(head)
    if release is None:
        logger.error("Published APK %s has no release metadata", APK_KEY)
        return json_response(404, {"error": "No release published"})

    if source is not None:
        params = {
            "Bucket": bucket,
            "Key": APK_KEY,
            "ResponseContentDisposition": f'attachment; filename="{APK_FILENAME}"',
        }
        if head.get("VersionId"):
            params["VersionId"] = head["VersionId"]
        release["downloadUrl"] = s3_client.generate_presigned_url(
            "get_object", Params=params, ExpiresIn=DOWNLOAD_URL_SECONDS,
        )
        release["downloadExpiresIn"] = DOWNLOAD_URL_SECONDS
        user_id, username = _caller(event)
        logger.info("app_download %s", json.dumps({
            "src": source,
            "user_id": user_id,
            "username": username,
            "version_code": release["versionCode"],
            "country": _header(event, "CloudFront-Viewer-Country"),
            "user_agent": _header(event, "User-Agent"),
        }))

    return json_response(200, release)
