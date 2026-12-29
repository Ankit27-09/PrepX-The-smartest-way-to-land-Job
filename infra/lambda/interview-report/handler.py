"""
Interview report Lambda.

One function, three entry paths, wired to the same S3 bucket the LiveKit agent
records into:

  1. S3 ObjectCreated  interviews/<id>/transcript.json
        The agent has finished and written the conversation. POST it to the
        API, which scores it and writes the report.

  2. S3 ObjectCreated  interviews/<id>/recording.mp4
        The egress upload has landed. Kick off Rekognition face detection;
        results arrive later on the SNS topic.

  3. SNS  (Rekognition job completion)
        Collect the face-detection results, reduce them to proctoring metrics,
        save them as interviews/<id>/proctoring.json, and POST them to the API
        to be merged into the report.

The two S3 objects are written independently and in no guaranteed order, which
is exactly why each triggers its own path instead of one chaining to the other.

Pull mode: when API_BASE_URL is empty, nothing is POSTed. The API reads
transcript.json and proctoring.json from S3 itself, so it does not need a
public URL (e.g. while it runs on a developer machine).

Only boto3 (present in the Lambda runtime) and the standard library are used,
so this deploys as a plain zip with no dependencies to build.

Environment:
  API_BASE_URL           e.g. https://api.example.com — empty for pull mode
  INTERNAL_API_SECRET    must match the FastAPI setting of the same name
  REKOGNITION_ROLE_ARN   role Rekognition assumes to publish to SNS
  REKOGNITION_SNS_TOPIC  topic ARN this Lambda is also subscribed to
  ENABLE_PROCTORING      "false" to skip the video pass entirely
"""

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

import boto3
import botocore.exceptions

logger = logging.getLogger()
logger.setLevel(logging.INFO)

API_BASE_URL = os.environ.get("API_BASE_URL", "").rstrip("/")
INTERNAL_API_SECRET = os.environ.get("INTERNAL_API_SECRET", "")
REKOGNITION_ROLE_ARN = os.environ.get("REKOGNITION_ROLE_ARN", "")
REKOGNITION_SNS_TOPIC = os.environ.get("REKOGNITION_SNS_TOPIC", "")
ENABLE_PROCTORING = os.environ.get("ENABLE_PROCTORING", "true").lower() != "false"

HTTP_TIMEOUT = 20

s3 = boto3.client("s3")
rekognition = boto3.client("rekognition")


# ── Helpers ─────────────────────────────────────────────────────────────────


def _interview_id_from_key(key: str) -> str | None:
    """interviews/<interview_id>/<file> → <interview_id>."""
    parts = key.split("/")
    if len(parts) >= 3 and parts[0] == "interviews" and parts[1]:
        return parts[1]
    return None


def _push_enabled() -> bool:
    return bool(API_BASE_URL)


def _post(path: str, body: dict) -> None:
    """POST JSON to the API with the shared internal secret."""
    if not API_BASE_URL or not INTERNAL_API_SECRET:
        raise RuntimeError("API_BASE_URL and INTERNAL_API_SECRET must both be set")

    request = urllib.request.Request(
        url=f"{API_BASE_URL}{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Internal-Secret": INTERNAL_API_SECRET,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            logger.info("POST %s → %s", path, response.status)
    except urllib.error.HTTPError as e:
        # Surface the API's own message; these are the failures worth reading.
        raise RuntimeError(f"POST {path} failed: {e.code} {e.read()[:500]!r}") from e


# ── Path 1: transcript → report ─────────────────────────────────────────────


def handle_transcript(bucket: str, key: str) -> dict:
    interview_id = _interview_id_from_key(key)
    if not interview_id:
        logger.warning("Cannot derive interview id from key %s — skipping", key)
        return {"skipped": key}

    if not _push_enabled():
        logger.info("Interview %s: pull mode — the API reads %s itself", interview_id, key)
        return {"interview_id": interview_id, "action": "pull_mode"}

    obj = s3.get_object(Bucket=bucket, Key=key)
    payload = json.loads(obj["Body"].read().decode("utf-8"))

    logger.info(
        "Interview %s: %d transcript turns, %d code submissions",
        interview_id,
        len(payload.get("transcript", [])),
        len(payload.get("code_submissions", [])),
    )

    _post(
        f"/api/results/{interview_id}/generate",
        {
            "transcript": payload.get("transcript", []),
            "code_submissions": payload.get("code_submissions", []),
            "whiteboard_submissions": payload.get("whiteboard_submissions", []),
            "duration_seconds": payload.get("duration_seconds"),
            "recording_url": payload.get("recording_url"),
        },
    )
    return {"interview_id": interview_id, "action": "report_requested"}


# ── Path 2: recording → start Rekognition ───────────────────────────────────


def handle_recording(bucket: str, key: str) -> dict:
    interview_id = _interview_id_from_key(key)
    if not interview_id:
        return {"skipped": key}

    if not ENABLE_PROCTORING:
        return {"interview_id": interview_id, "action": "proctoring_disabled"}

    if not (REKOGNITION_ROLE_ARN and REKOGNITION_SNS_TOPIC):
        logger.warning("Rekognition SNS not configured — skipping proctoring")
        return {"interview_id": interview_id, "action": "proctoring_unconfigured"}

    # Voice-mode interviews are recorded with audio_only=True, so the MP4 has
    # no video track. Rekognition refuses those with a variety of codes, and a
    # missing proctoring section must never block the written report.
    try:
        response = rekognition.start_face_detection(
            Video={"S3Object": {"Bucket": bucket, "Name": key}},
            FaceAttributes="ALL",
            NotificationChannel={
                "SNSTopicArn": REKOGNITION_SNS_TOPIC,
                "RoleArn": REKOGNITION_ROLE_ARN,
            },
            JobTag=interview_id,
        )
    except botocore.exceptions.ClientError as e:
        logger.info(
            "Interview %s: face detection not started (%s)",
            interview_id,
            e.response.get("Error", {}).get("Code", "unknown"),
        )
        return {"interview_id": interview_id, "action": "no_video"}

    logger.info("Interview %s: face detection job %s", interview_id, response["JobId"])
    return {"interview_id": interview_id, "job_id": response["JobId"]}


# ── Path 3: Rekognition finished → proctoring metrics ───────────────────────


def _collect_faces(job_id: str) -> tuple[list[dict], int]:
    """Page through every face-detection result. Returns (faces, duration_ms)."""
    faces: list[dict] = []
    duration_ms = 0
    next_token = None
    while True:
        kwargs = {"JobId": job_id, "MaxResults": 1000}
        if next_token:
            kwargs["NextToken"] = next_token
        page = rekognition.get_face_detection(**kwargs)
        faces.extend(page.get("Faces", []))
        duration_ms = duration_ms or page.get("VideoMetadata", {}).get("DurationMillis", 0)
        next_token = page.get("NextToken")
        if not next_token:
            break
    return faces, duration_ms


def _score(value: float) -> int:
    return max(0, min(100, round(value)))


def _visibility_percentage(timestamps: list[int], duration_ms: int) -> int:
    """How much of the recording the candidate was actually on camera.

    Rekognition only returns frames where it found a face, so absence has to be
    inferred. The smallest gap between consecutive detections is the sampling
    cadence — the interval seen when the face is continuously present — which
    gives the number of frames that *would* have been returned for full
    coverage.
    """
    if not timestamps or duration_ms <= 0:
        return 0
    if len(timestamps) == 1:
        return 0

    gaps = [b - a for a, b in zip(timestamps, timestamps[1:]) if b > a]
    period = min(gaps) if gaps else 0
    if period <= 0:
        return 0

    expected_frames = duration_ms / period
    return _score(len(timestamps) / expected_frames * 100) if expected_frames else 0


def summarise_faces(faces: list[dict], duration_ms: int, expect_avatar: bool) -> dict:
    """Reduce Rekognition detections to the report's proctoring metrics.

    Rekognition samples frames rather than returning every frame, so each entry
    is one face at one timestamp. Grouping by timestamp gives per-frame facts:
    how many people were visible, and where they were looking.
    """
    if not faces:
        return {
            "proctoring": {
                "eye_contact_score": 0,
                "attention_score": 0,
                "posture_score": 0,
                "background_noise_level": "unknown",
                "face_visibility_percentage": 0,
                "observations": ["No face was detected in the recording."],
            },
            "malpractice_flags": [
                {
                    "type": "no_face_detected",
                    "severity": "high",
                    "timestamp_approx": "throughout",
                    "description": "The candidate's face was never visible in the recording.",
                }
            ],
        }

    by_timestamp: dict[int, list[dict]] = {}
    for entry in faces:
        by_timestamp.setdefault(entry.get("Timestamp", 0), []).append(entry.get("Face", {}))

    timestamps = sorted(by_timestamp)
    total_frames = len(timestamps)

    # In avatar mode the composite shows the avatar alongside the candidate, so
    # two faces is the expected baseline rather than a second person in frame.
    baseline_faces = 2 if expect_avatar else 1

    looking_frames = 0
    upright_frames = 0
    extra_person_frames: list[int] = []
    yaw_values: list[float] = []

    for ts in timestamps:
        frame_faces = by_timestamp[ts]
        if len(frame_faces) > baseline_faces:
            extra_person_frames.append(ts)

        # The largest face is the one closest to camera — the candidate.
        candidate = max(
            frame_faces,
            key=lambda f: f.get("BoundingBox", {}).get("Width", 0)
            * f.get("BoundingBox", {}).get("Height", 0),
            default={},
        )
        pose = candidate.get("Pose", {})
        yaw, pitch, roll = pose.get("Yaw", 0), pose.get("Pitch", 0), pose.get("Roll", 0)
        yaw_values.append(abs(yaw))

        eyes_open = candidate.get("EyesOpen", {}).get("Value", True)
        if abs(yaw) <= 25 and abs(pitch) <= 25 and eyes_open:
            looking_frames += 1
        if abs(roll) <= 20:
            upright_frames += 1

    eye_contact = _score(looking_frames / total_frames * 100)
    posture = _score(upright_frames / total_frames * 100)

    # Steady head direction reads as sustained attention; constant swinging
    # away from the screen does not.
    mean_yaw = sum(yaw_values) / len(yaw_values)
    attention = _score(100 - min(mean_yaw * 2, 100))

    visibility = _visibility_percentage(timestamps, duration_ms)

    observations = [
        f"Face detected in {total_frames} sampled frames.",
        f"Looking at the camera in {eye_contact}% of frames.",
        f"Average head deviation {mean_yaw:.0f}° from centre.",
        f"On camera for roughly {visibility}% of the recording.",
    ]

    flags: list[dict] = []
    if visibility < 70:
        flags.append(
            {
                "type": "candidate_off_camera",
                "severity": "high" if visibility < 40 else "medium",
                "timestamp_approx": "throughout",
                "description": (
                    f"The candidate's face was only visible for about {visibility}% "
                    "of the recording."
                ),
            }
        )
    if extra_person_frames:
        share = len(extra_person_frames) / total_frames * 100
        first = extra_person_frames[0] / 1000
        flags.append(
            {
                "type": "additional_person_detected",
                "severity": "high" if share > 10 else "medium",
                "timestamp_approx": f"{int(first // 60):02d}:{int(first % 60):02d}",
                "description": (
                    f"More than the expected number of faces appeared in "
                    f"{share:.0f}% of sampled frames — someone else may have been present."
                ),
            }
        )
    if eye_contact < 40:
        flags.append(
            {
                "type": "low_screen_attention",
                "severity": "medium",
                "timestamp_approx": "throughout",
                "description": (
                    f"The candidate was looking away from the camera in "
                    f"{100 - eye_contact}% of sampled frames."
                ),
            }
        )

    return {
        "proctoring": {
            "eye_contact_score": eye_contact,
            "attention_score": attention,
            "posture_score": posture,
            "background_noise_level": "unknown",
            "face_visibility_percentage": visibility,
            "observations": observations,
        },
        "malpractice_flags": flags,
    }


def handle_rekognition_complete(message: dict) -> dict:
    job_id = message.get("JobId")
    interview_id = message.get("JobTag")
    status = message.get("Status")

    if status != "SUCCEEDED":
        logger.error("Rekognition job %s for %s ended as %s", job_id, interview_id, status)
        return {"interview_id": interview_id, "action": "rekognition_failed"}

    faces, duration_ms = _collect_faces(job_id)
    logger.info("Interview %s: %d face detections over %dms", interview_id, len(faces), duration_ms)

    # Avatar-mode recordings contain the avatar's face as well as the
    # candidate's; the video dimensions alone can't tell us which mode it was,
    # so infer from whether two faces are consistently present.
    expect_avatar = _looks_like_avatar_layout(faces)
    summary = summarise_faces(faces, duration_ms, expect_avatar)

    # Always persist next to the recording so the API can pull it (no public URL needed).
    video = message.get("Video") or {}
    bucket = video.get("S3Bucket")
    if bucket and interview_id:
        s3.put_object(
            Bucket=bucket,
            Key=f"interviews/{interview_id}/proctoring.json",
            Body=json.dumps(summary).encode("utf-8"),
            ContentType="application/json",
        )
        logger.info("Interview %s: saved proctoring.json", interview_id)

    if _push_enabled():
        _post(f"/api/results/{interview_id}/proctoring", summary)
        return {"interview_id": interview_id, "action": "proctoring_merged"}
    return {"interview_id": interview_id, "action": "proctoring_saved"}


def _looks_like_avatar_layout(faces: list[dict]) -> bool:
    """True when two faces are visible in most frames — the avatar grid."""
    if not faces:
        return False
    counts: dict[int, int] = {}
    for entry in faces:
        ts = entry.get("Timestamp", 0)
        counts[ts] = counts.get(ts, 0) + 1
    two_plus = sum(1 for n in counts.values() if n >= 2)
    return two_plus / len(counts) > 0.6


# ── Entry point ─────────────────────────────────────────────────────────────


def lambda_handler(event, _context):
    results = []

    for record in event.get("Records", []):
        source = record.get("eventSource") or record.get("EventSource")

        if source == "aws:s3":
            bucket = record["s3"]["bucket"]["name"]
            key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
            logger.info("S3 event: s3://%s/%s", bucket, key)

            if key.endswith("/transcript.json"):
                results.append(handle_transcript(bucket, key))
            elif key.endswith(".mp4"):
                results.append(handle_recording(bucket, key))
            else:
                logger.info("Ignoring unrelated object %s", key)

        elif source == "aws:sns":
            message = json.loads(record["Sns"]["Message"])
            logger.info("SNS event: job %s status %s", message.get("JobId"), message.get("Status"))
            results.append(handle_rekognition_complete(message))

        else:
            logger.warning("Unrecognised event source %r", source)

    return {"processed": results}
