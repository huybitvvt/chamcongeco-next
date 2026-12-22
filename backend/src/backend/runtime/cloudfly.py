"""Private CloudFly S3 evidence, independent of attendance database selection."""

from datetime import date
from hashlib import sha256
from uuid import UUID

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from botocore.session import get_session

from .errors import unavailable
from .settings import Settings


class CloudFlyPhotos:
    backend = "cloudfly"

    def __init__(self, settings: Settings, *, record=None):
        self.bucket = settings.cloudfly_bucket
        self.record = record
        self.client = get_session().create_client(
            "s3",
            endpoint_url="https://s3.cloudfly.vn",
            region_name="us-east-1",
            aws_access_key_id=settings.cloudfly_access_key_id,
            aws_secret_access_key=settings.cloudfly_secret_access_key,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=3,
                read_timeout=8,
                retries={"mode": "standard", "total_max_attempts": 2},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def initialize(self):
        self._require_private_bucket()

    def _require_private_bucket(self):
        # A bucket policy can grant access independently of its ACL. This
        # application uses a dedicated owner-only bucket with no policy.
        try:
            acl = self.client.get_bucket_acl(Bucket=self.bucket)
            owner = acl["Owner"]["ID"]
            if not owner or not acl["Grants"] or any(
                grant["Grantee"].get("ID") != owner for grant in acl["Grants"]
            ):
                raise unavailable()
            try:
                self.client.get_bucket_policy(Bucket=self.bucket)
            except ClientError as error:
                if error.response["Error"]["Code"] != "NoSuchBucketPolicy":
                    raise
            else:
                raise unavailable()
        except (BotoCoreError, ClientError, KeyError):
            raise unavailable() from None

    def save(self, request: dict, image: bytes) -> str:
        day = date.fromisoformat(request["attendance_date"])
        request_id = str(UUID(request["request_id"]))
        action = request["action"]
        if not image or action not in {"in", "out", "punch"}:
            raise unavailable()
        kind = "group" if request.get("group") else "single"
        key = f"{day}/{kind}/{action}/{request_id}.jpg"
        obj = {"Bucket": self.bucket, "Key": key}
        # An old UUID reused after a database reset must not bind another
        # employee's image. Keep identifiers out of the object name and tags.
        intent = sha256(f"{key}|{request['employee_id']}|{request.get('occurred_at', '')}".encode()).hexdigest()
        # Console ACL/policy edits can occur while the service is running.
        self._require_private_bucket()
        try:
            try:
                result = self.client.put_object(
                    **obj,
                    Body=image,
                    ContentType="image/jpeg",
                    ACL="private",
                    IfNoneMatch="*",
                    Metadata={"intent": intent},
                )
            except ClientError as error:
                if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                    raise
                # The first frame wins even if the DB commit failed after upload.
                result = None
            stored = self.client.head_object(**obj)
            size = stored["ContentLength"]
            etag = stored["ETag"]
            if (
                size <= 0 or not etag or stored["ContentType"] != "image/jpeg"
                or stored["Metadata"].get("intent") != intent
                or (result is not None and (result["ETag"] != etag or size != len(image)))
            ):
                raise unavailable()
        except (BotoCoreError, ClientError, KeyError):
            raise unavailable() from None

        path = f"s3://{self.bucket}/{key}"
        if self.record is not None and kind == "single":
            self.record(request_id, path, etag, size)
        return path

    def close(self):
        self.client.close()
