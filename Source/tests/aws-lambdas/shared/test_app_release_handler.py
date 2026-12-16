"""app-release handler wiring only -- the route is covered by
tests/library/serving/test_app_release.py."""
import json
import sys
from unittest.mock import patch

shared_app_release = sys.modules["shared_app_release"]


def test_the_handler_passes_its_client_and_bucket():
    with patch.object(shared_app_release.app_release, "handle", return_value={"statusCode": 200}) as handle:
        assert shared_app_release.lambda_handler({"x": 1}, None) == {"statusCode": 200}
    event, s3, bucket, _logger = handle.call_args.args
    assert event == {"x": 1}
    assert s3 is shared_app_release._s3
    assert bucket == "mobile-releases"


def test_an_unexpected_error_is_a_generic_500():
    with patch.object(shared_app_release.app_release, "handle", side_effect=RuntimeError("boom")):
        response = shared_app_release.lambda_handler({}, None)
    assert response["statusCode"] == 500
    assert json.loads(response["body"]) == {"error": "Internal server error"}


def test_presigned_urls_use_sigv4():
    assert shared_app_release._s3.meta.config.signature_version == "s3v4"
