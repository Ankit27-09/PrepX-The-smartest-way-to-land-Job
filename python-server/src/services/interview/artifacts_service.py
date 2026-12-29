"""Read interview artifacts the agent and the Lambda leave in S3.

    interviews/<id>/transcript.json   written by the agent when a session ends
    interviews/<id>/proctoring.json   written by the interview-report Lambda (Rekognition)
    interviews/<id>/recording.mp4     written by LiveKit egress

Reading them here ("pull mode") means nothing in AWS has to reach this server,
so it works on a developer machine without a public URL.
"""

import asyncio
import json
from datetime import datetime

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from src.config.settings import settings

_client = None


def configured() -> bool:
    return bool(settings.results_s3_access_key and settings.results_s3_secret_key and settings.results_s3_bucket)


def _s3():
    global _client
    if _client is None:
        _client = boto3.client(
            "s3",
            region_name=settings.results_s3_region,
            aws_access_key_id=settings.results_s3_access_key,
            aws_secret_access_key=settings.results_s3_secret_key,
            # Regional SigV4 endpoint so presigned URLs work for ap-south-1.
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
    return _client


def _key(interview_id: str, name: str) -> str:
    return f"interviews/{interview_id}/{name}"


def _is_missing(e: ClientError) -> bool:
    return e.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}


async def last_modified(interview_id: str, name: str) -> datetime | None:
    """When the artifact was last written, or None if it doesn't exist."""
    if not configured():
        return None
    try:
        head = await asyncio.to_thread(
            _s3().head_object, Bucket=settings.results_s3_bucket, Key=_key(interview_id, name)
        )
        return head["LastModified"]
    except ClientError as e:
        if _is_missing(e):
            return None
        raise


async def get_json(interview_id: str, name: str) -> dict | None:
    if not configured():
        return None
    try:
        obj = await asyncio.to_thread(
            _s3().get_object, Bucket=settings.results_s3_bucket, Key=_key(interview_id, name)
        )
        body = await asyncio.to_thread(obj["Body"].read)
        return json.loads(body.decode("utf-8"))
    except ClientError as e:
        if _is_missing(e):
            return None
        raise


def presigned_url(interview_id: str, name: str, expires_in: int = 3600) -> str:
    """Temporary GET link — the bucket itself stays private."""
    return _s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.results_s3_bucket, "Key": _key(interview_id, name)},
        ExpiresIn=expires_in,
    )
