"""
NCAAFB inference Lambda -- a background compute worker, never invoked by
API Gateway. Two invocation shapes:

    {"detail-type": "ScheduledSeasonProjection"}
        -> weekly EventBridge Scheduler invoke; computes the season
           projection and writes it to S3.
    {"detail-type": "ComputeAndCachePrediction", "route": "event"|"player_prop", ...}
        -> fire-and-forget invoke from predict-read on a prediction-cache
           miss/stale-refresh; computes one prediction and writes it to
           the same S3 cache predict-read reads from.
"""
import logging
import os

import event_prediction
import season_projection

from library.aws import lambda_singletons
from library.aws.dynamodb_table import DynamoDBTable
from library.aws.s3_manager import S3Manager
from library.aws.serving_resources import ServingResources
from library.serving.predict_lambda_handler import make_event_prediction_lambda_handler
from library.storage.feature_storage import FeatureStorage

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", force=True)  # AWS Lambda pre-attaches a root handler, so basicConfig() is otherwise a silent no-op
logger = logging.getLogger("ncaafb-predict")

# Lazy singletons, reused across warm invocations.
_storage: FeatureStorage | None = None
_model_bucket: S3Manager | None = None
_predictions_table: DynamoDBTable | None = None
_raw_bucket: S3Manager | None = None

_resources = ServingResources(globals())
_get_storage = _resources.storage
_get_model_bucket = _resources.model_bucket
_get_predictions_table = _resources.predictions_table


def _get_raw_bucket() -> S3Manager:
    # Read-only: season_projection.py reads the CFP committee rankings
    # NCAAFB ingest saves (library.storage.ncaafb_rankings).
    return lambda_singletons.get_or_create(
        globals(), "_raw_bucket",
        lambda: S3Manager(os.environ["RAW_BUCKET_NAME"], region=os.environ.get("AWS_REGION")),
    )


# EventBridge Scheduler warmup ping (scheduler-predict-warmup.tf) -- keeps
# a container past its own (slow, xgboost/pandas/sklearn-heavy) cold-start
# import chain so a real request lands on an already-initialized
# environment instead of paying that cost itself.
lambda_handler = make_event_prediction_lambda_handler(
    resources=_resources, event_prediction=event_prediction,
    run_scheduled_fn=lambda: season_projection.run_scheduled(*_resources.all(), _get_raw_bucket()),
    postseason_active_fn=lambda: season_projection.postseason_active(_resources.storage()),
    logger=logger, player_props=True,
    extra_warmups=(_get_raw_bucket,),
)
