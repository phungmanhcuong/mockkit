"""Importing the case modules registers the cases."""

from .. import resources  # noqa: F401 - registers what the later cases need
from . import dynamodb, events, lambda_, s3, sns, sqs  # noqa: F401
