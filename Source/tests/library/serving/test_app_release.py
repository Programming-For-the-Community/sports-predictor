"""library.serving.app_release: GET /mobile/release, against a fake S3 client."""
import json
import logging

import pytest
from botocore.exceptions import ClientError

from library.serving import app_release

HEAD = {
    "ContentLength": 18_000_000,
    "VersionId": "v-42",
    "Metadata": {"version-code": "42", "version-name": "1.4.42", "sha256": "ab" * 32, "notes": "New widgets."},
}


class FakeS3:
    def __init__(self, head=None, error_code=None):
        self.head = head
        self.error_code = error_code
        self.presigned = []

    def head_object(self, Bucket, Key):
        if self.error_code:
            raise ClientError({"Error": {"Code": self.error_code}}, "HeadObject")
        assert (Bucket, Key) == ("bucket", app_release.APK_KEY)
        return self.head

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        self.presigned.append((operation, Params, ExpiresIn))
        return "https://bucket.s3.us-east-2.amazonaws.com/app/sports-predictor.apk?X-Amz-Signature=x"


def _event(src=None, claims=None):
    return {
        "headers": {"cloudfront-viewer-country": "US", "User-Agent": "SportsPredictor-Android/42 (Linux; Android)"},
        "queryStringParameters": {"src": src} if src else None,
        "requestContext": {"authorizer": {"claims": claims or {"sub": "u-1", "cognito:username": "pat"}}},
    }


def _call(s3, event, logger=None):
    response = app_release.handle(event, s3, "bucket", logger or logging.getLogger("test"))
    return response["statusCode"], json.loads(response["body"])


def test_metadata_only_without_src():
    s3 = FakeS3(HEAD)
    status, body = _call(s3, _event())
    assert status == 200
    assert body == {"versionCode": 42, "versionName": "1.4.42", "sha256": "ab" * 32, "sizeBytes": 18_000_000, "notes": "New widgets."}
    assert s3.presigned == []


@pytest.mark.parametrize("src", ["web", "update"])
def test_a_download_gets_a_url_pinned_to_the_object_version(src, caplog):
    s3 = FakeS3(HEAD)
    with caplog.at_level(logging.INFO, logger="test"):
        status, body = _call(s3, _event(src))
    assert status == 200
    assert body["downloadUrl"].startswith("https://")
    assert body["downloadExpiresIn"] == app_release.DOWNLOAD_URL_SECONDS
    operation, params, expires = s3.presigned[0]
    assert operation == "get_object"
    assert params["VersionId"] == "v-42"
    assert params["ResponseContentDisposition"] == 'attachment; filename="sports-predictor.apk"'
    assert expires == app_release.DOWNLOAD_URL_SECONDS
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("app_download "))
    assert json.loads(line.split(" ", 1)[1]) == {
        "src": src, "user_id": "u-1", "username": "pat", "version_code": 42,
        "country": "US", "user_agent": "SportsPredictor-Android/42 (Linux; Android)",
    }


def test_an_unknown_src_is_rejected():
    s3 = FakeS3(HEAD)
    status, body = _call(s3, _event("elsewhere"))
    assert status == 400
    assert s3.presigned == []


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
def test_nothing_published_is_a_404(code):
    status, body = _call(FakeS3(error_code=code), _event("web"))
    assert status == 404


def test_other_s3_errors_propagate():
    with pytest.raises(ClientError):
        _call(FakeS3(error_code="AccessDenied"), _event())


@pytest.mark.parametrize("metadata", [
    {},
    {"version-code": "x", "version-name": "1.0.1", "sha256": "ab"},
    {"version-code": "1", "sha256": "ab"},
    {"version-code": "1", "version-name": "1.0.1"},
])
def test_an_object_without_release_metadata_is_a_404(metadata):
    s3 = FakeS3({"ContentLength": 1, "Metadata": metadata})
    status, _ = _call(s3, _event("web"))
    assert status == 404
    assert s3.presigned == []


def test_empty_notes_are_null_and_an_unversioned_object_is_still_presigned():
    head = {"ContentLength": 5, "Metadata": {"version-code": "3", "version-name": "1.0.3", "sha256": "cd", "notes": ""}}
    s3 = FakeS3(head)
    status, body = _call(s3, _event("update"))
    assert body["notes"] is None
    assert "VersionId" not in s3.presigned[0][1]
