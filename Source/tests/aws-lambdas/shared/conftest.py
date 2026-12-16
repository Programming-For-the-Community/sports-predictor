import importlib.util
import os
import sys

import pytest

_src = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _load_handler(module_name: str, relative_path: str) -> None:
    """Same unique-module-name registration trick as tests/aws-lambdas/
    nfl/conftest.py, including the same ImportError swallow: each CI job
    in this directory only installs its own component's requirements
    (e.g. test_season_gate doesn't install cloudwatch-geo-widget's
    Pillow), and this conftest loads every handler here regardless of
    which test file is actually running -- a module whose dependencies
    aren't installed in this job just never gets registered, harmless
    for a test file that never imports it."""
    path = os.path.join(_src, relative_path)
    spec = importlib.util.spec_from_file_location(module_name, path)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except ImportError:
        return
    sys.modules[module_name] = mod


# Handlers build their AWS clients at import, and a Logs client needs a
# region -- CI has none configured. CLOUDFRONT_EDGE_LOG_REGION stands in for
# the value Terraform passes the cloudwatch-geo-widget Lambda.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("CLOUDFRONT_EDGE_LOG_REGION", "us-east-1")
os.environ.setdefault("WAF_CLOUDFRONT_LOG_REGION", "us-east-1")
os.environ.setdefault("MODEL_ARTIFACTS_BUCKET_NAME", "model-artifacts")
os.environ.setdefault("SPORT_REGISTRY_TABLE_NAME", "sport-registry")
os.environ.setdefault("EVENTS_TABLE_NAME", "events")
os.environ.setdefault("ASSISTANT_TABLE_NAME", "assistant")
os.environ.setdefault("TRAINING_STATE_MACHINE_ARN", "arn:aws:states:us-east-2:123456789012:stateMachine:training")
os.environ.setdefault("COST_EXPLORER_REGION", "us-east-1")
os.environ.setdefault("MOBILE_RELEASES_BUCKET_NAME", "mobile-releases")

_load_handler("shared_season_gate", "aws-lambdas/shared/season-gate/handler.py")
_load_handler("shared_cloudwatch_geo_widget", "aws-lambdas/shared/cloudwatch-geo-widget/handler.py")
_load_handler("shared_ec2_training_reaper", "aws-lambdas/shared/ec2-training-reaper/handler.py")
_load_handler("shared_predict_read", "aws-lambdas/shared/predict-read/handler.py")
_load_handler("shared_prediction_scheduler", "aws-lambdas/shared/prediction-scheduler/handler.py")
_load_handler("shared_model_performance", "aws-lambdas/shared/model-performance/handler.py")
_load_handler("shared_assistant_cost_snapshot", "aws-lambdas/shared/assistant-cost-snapshot/handler.py")
_load_handler("shared_assistant_traffic_aggregate", "aws-lambdas/shared/assistant-traffic-aggregate/handler.py")
_load_handler("shared_assistant_public_tools", "aws-lambdas/shared/assistant-public-tools/handler.py")
_load_handler("shared_assistant_admin_tools", "aws-lambdas/shared/assistant-admin-tools/handler.py")
_load_handler("shared_app_release", "aws-lambdas/shared/app-release/handler.py")


@pytest.fixture(autouse=True)
def _reset_shared_predict_read_singletons(reset_singletons):
    """shared_predict_read's own module-level singleton cache, reset
    before/after every test in this directory via Source/tests/
    conftest.py's own reset_singletons -- same pattern every per-sport
    conftest.py now uses for its own handler modules. _predict_invokers
    is a dict (one LambdaInvoker per sport, not a single value) since
    this Lambda now serves all 6 sports, so it resets to {} rather than
    None."""
    reset_singletons(
        sys.modules.get("shared_predict_read"),
        _storage=None, _model_bucket=None, _predictions_table=None, _predict_invokers={},
    )
