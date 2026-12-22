from datetime import datetime
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
from botocore.exceptions import ClientError

from backend.runtime.cloudfly import CloudFlyPhotos
from backend.runtime.errors import AppError
from backend.runtime.gallery import Gallery
from backend.runtime.photos import BUCKET, SupabasePhotos
from backend.runtime.settings import Settings
from backend.runtime.supabase import SupabaseStore


class CloudFlyTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(
            photo_backend="cloudfly", cloudfly_bucket="test-photos",
            cloudfly_access_key_id="fixture-access", cloudfly_secret_access_key="fixture-secret",
        )
        self.request = dict(
            request_id=str(uuid4()), employee_id="emp_001", attendance_date="2026-12-22",
            action="in", occurred_at="2026-12-22T08:00:00+07:00",
        )
        self.record = Mock()
        with patch("backend.runtime.cloudfly.get_session") as session:
            self.photos = CloudFlyPhotos(self.settings, record=self.record)
        self.s3 = session.return_value.create_client.return_value
        self.s3.get_bucket_acl.return_value = {
            "Owner": {"ID": "owner"}, "Grants": [{"Grantee": {"ID": "owner"}}],
        }
        self.s3.get_bucket_policy.side_effect = self.failure("NoSuchBucketPolicy", 404)
        self.s3.put_object.return_value = {"ETag": "tag1"}
        self.s3.head_object.side_effect = lambda **_: {
            "ETag": "tag1", "ContentLength": 3, "ContentType": "image/jpeg",
            "Metadata": self.s3.put_object.call_args_list[0].kwargs["Metadata"],
        }

    @staticmethod
    def failure(code, status):
        return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "S3")

    def test_requires_credentials_and_redacts_them(self):
        with self.assertRaises(ValueError):
            Settings(photo_backend="cloudfly", cloudfly_bucket="test-photos")
        self.assertNotIn("fixture-", repr(self.settings))
        with self.assertRaises(ValueError):
            Settings(photo_backend="cloudfly", cloudfly_bucket="../invalid")

    def test_owner_only_acl_and_no_policy_required_even_after_startup(self):
        self.photos.initialize()
        self.s3.get_bucket_policy.side_effect = None
        with self.assertRaises(AppError):
            self.photos.initialize()
        self.s3.get_bucket_policy.side_effect = self.failure("NoSuchBucketPolicy", 404)
        self.s3.get_bucket_acl.return_value["Grants"].append({"Grantee": {"URI": "AllUsers"}})
        with self.assertRaises(AppError):
            self.photos.save(self.request, b"jpg")
        self.s3.put_object.assert_not_called()

    def test_conditional_write_checks_identity_and_records_first_frame(self):
        path = self.photos.save(self.request, b"jpg")
        self.assertEqual(path, f"s3://test-photos/2026-12-22/single/in/{self.request['request_id']}.jpg")
        args = self.s3.put_object.call_args.kwargs
        self.assertEqual((args["ACL"], args["IfNoneMatch"], args["ContentType"]), ("private", "*", "image/jpeg"))
        self.assertNotIn(self.request["employee_id"], str(args))
        self.record.assert_called_once_with(self.request["request_id"], path, "tag1", 3)
        self.s3.put_object.side_effect = self.failure("PreconditionFailed", 412)
        self.assertEqual(self.photos.save(self.request, b"new frame"), path)
        with self.assertRaises(AppError):
            self.photos.save({**self.request, "employee_id": "someone_else"}, b"jpg")
        self.assertEqual(self.record.call_count, 2)

    def test_group_uses_event_path_without_single_receipt(self):
        path = self.photos.save({**self.request, "group": True}, b"jpg")
        self.assertIn("/group/in/", path)
        self.record.assert_not_called()

    def test_unverified_uploads_never_complete(self):
        with self.assertRaises(AppError):
            self.photos.save(self.request, b"wrong size")
        self.s3.head_object.side_effect = self.failure("Forbidden", 403)
        with self.assertRaises(AppError):
            self.photos.save(self.request, b"jpg")
        self.s3.put_object.side_effect = self.failure("AccessDenied", 403)
        with self.assertRaises(AppError) as err:
            self.photos.save(self.request, b"jpg")
        self.assertEqual(err.exception.status, 503)
        self.record.assert_not_called()


class TransportTests(unittest.TestCase):
    def client(self, handler):
        client = httpx.Client(
            base_url="https://synthetic.supabase.co",
            headers={"apikey": "synthetic-secret", "Authorization": "Bearer synthetic-secret"},
            transport=httpx.MockTransport(handler),
        )
        self.addCleanup(client.close)
        return client

    def test_supabase_cloudfly_receipt_uses_insert_only_with_verified_metadata(self):
        request_id = str(uuid4())
        path = f"s3://test-photos/2026-12-22/single/in/{request_id}.jpg"

        def handler(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/rest/v1/cloudfly_evidence")
            self.assertEqual(request.headers["prefer"], "resolution=ignore-duplicates,return=minimal")
            self.assertEqual(
                json.loads(request.content),
                {"request_id": request_id, "photo_path": path, "etag": "tag1", "size_bytes": 123},
            )
            return httpx.Response(201)

        SupabaseStore(self.client(handler)).record_cloudfly_receipt(request_id, path, "tag1", 123)

    def test_write_timeout_is_not_automatically_retried_or_leaked(self):
        calls = []

        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout("sensitive remote diagnostic", request=request)

        store = SupabaseStore(self.client(handler))
        with self.assertRaises(AppError) as result:
            store.reserve(
                str(uuid4()), "emp_001", "auto", datetime.fromisoformat("2026-11-14T08:30:00+07:00"), "test", {}
            )
        self.assertEqual(result.exception.status, 503)
        self.assertNotIn("sensitive", result.exception.message)
        self.assertEqual(len(calls), 1)

    def test_rpc_returns_safe_domain_error_and_get_uses_projection(self):
        def handler(request):
            self.assertEqual(request.headers["apikey"], "synthetic-secret")
            if request.method == "GET":
                self.assertNotIn("face_encoding", request.url.params["select"])
                return httpx.Response(200, json=[])
            return httpx.Response(
                200, json={"error": {"code": "punch_pending", "message": "Lượt đang xử lý.", "status": 409}}
            )

        store = SupabaseStore(self.client(handler))
        self.assertEqual(store.list_attendance("2026-11-14"), [])
        with self.assertRaises(AppError) as result:
            store.complete(str(uuid4()), "test.jpg")
        self.assertEqual(result.exception.code, "punch_pending")

    def test_gallery_paginates_and_bad_remote_data_fails_closed(self):
        def handler(request):
            return httpx.Response(
                200,
                json=[{"employee_id": str(i)} for i in range(500)]
                if request.url.params["offset"] == "0"
                else [{"employee_id": "last"}],
            )

        self.assertEqual(len(SupabaseStore(self.client(handler)).list_employees()), 501)
        store = SupabaseStore(self.client(lambda _: httpx.Response(200, json={"unexpected": True})))
        with self.assertRaises(AppError):
            store.get_request(str(uuid4()))

    def test_gallery_poll_reuses_unchanged_vectors_and_applies_roster_by_id(self):
        a = dict(employee_id="a", name="A", templates=[[1, 0], [1, 0]])
        b = dict(employee_id="b", name="B", templates=[[0, 1]])
        replies = iter(
            [
                {"revision": 2, "employees": [a, b]},
                {"revision": 2},
                {
                    "revision": 4,
                    "employees": [
                        dict(b, templates=[[-1, 0]]),
                        dict(a, name="Renamed", templates=None),
                    ],
                },
                {"revision": 5, "employees": [dict(a, templates=[])]},
                {"revision": 6, "employees": []},
            ]
        )
        calls = []

        def handler(request):
            self.assertEqual(request.url.path, "/rest/v1/rpc/sync_attendance_gallery")
            calls.append(json.loads(request.content))
            return httpx.Response(200, json=next(replies))

        store = SupabaseStore(self.client(handler))
        gallery = Gallery(store, SimpleNamespace(model_id="m", dimensions=2))
        with patch("backend.runtime.gallery.monotonic", return_value=10.0) as clock:
            gallery.refresh()
            original = gallery.snapshot()
            clock.return_value = 100.0
            gallery.refresh()
            clock.return_value = 140.0
            self.assertIs(gallery.snapshot().matrix, original.matrix)
            self.assertIs(gallery.snapshot().template_person_idx, original.template_person_idx)
            gallery.refresh()
            self.assertEqual(gallery.snapshot().identities, ("b", "a", "a"))
            self.assertEqual(gallery.snapshot().matrix.tolist(), [[-1, 0], [1, 0], [1, 0]])
            matches = gallery.match_batch([[1, 0], [-1, 0]], thresholds=0.5, margin=0.08)
            self.assertEqual([match[:2] for match in matches], [("a", "Renamed"), ("b", "B")])
            gallery.refresh()
            self.assertFalse(gallery.snapshot().employees[0]["compatible"])
            self.assertEqual(gallery.snapshot().matrix.shape, (0, 2))
            gallery.refresh()
            self.assertEqual(gallery.snapshot().employees, ())
        self.assertEqual(calls, [{"p_model_id": "m", "p_since": rev} for rev in (None, 2, 2, 4, 5)])

    def test_gallery_failed_poll_cannot_renew_ttl_or_publish_an_invalid_revision(self):
        a = dict(employee_id="a", name="A", templates=[[1, 0]])
        replies = iter(
            [
                httpx.Response(200, json={"revision": 1, "employees": [a]}),
                httpx.Response(503),
                httpx.Response(200, json={"revision": True}),
                httpx.Response(200, json={"revision": 2}),
                httpx.Response(200, json={"revision": 2, "employees": [a, a]}),
                httpx.Response(200, json={"revision": 2, "employees": [dict(a, employee_id="b", templates=None)]}),
                httpx.Response(200, json={"revision": 2, "employees": [dict(a, templates=[[0, 0]])]}),
                httpx.Response(200, json={"revision": 2, "employees": [dict(a, templates=[[0, 1]])]}),
            ]
        )
        cursors = []

        def handler(request):
            cursors.append(json.loads(request.content)["p_since"])
            return next(replies)

        store = SupabaseStore(self.client(handler))
        gallery = Gallery(store, SimpleNamespace(model_id="m", dimensions=2))
        with patch("backend.runtime.gallery.monotonic", return_value=0.0) as clock:
            gallery.refresh()
            original = gallery.snapshot()
            clock.return_value = 100.0
            for _ in range(6):
                with self.assertRaises(AppError):
                    gallery.refresh()
                self.assertIs(gallery.snapshot(), original)
            clock.return_value = 121.0
            with self.assertRaises(AppError) as expired:
                gallery.snapshot()
            self.assertEqual(expired.exception.code, "gallery_unavailable")
            gallery.refresh()
            self.assertEqual(gallery.snapshot().matrix.tolist(), [[0, 1]])
        self.assertEqual(cursors, [None] + [1] * 7)

    def test_duplicate_evidence_preserves_object_and_requires_authenticated_verification(self):
        calls = []

        def handler(request):
            calls.append(request)
            if request.method == "POST":
                self.assertEqual(request.headers["x-upsert"], "false")
                return httpx.Response(400, json={"statusCode": "409", "error": "Duplicate"})
            self.assertIn("/object/authenticated/", request.url.path)
            return httpx.Response(200, content=b"first-frame")

        photos = SupabasePhotos(self.client(handler))
        request = dict(employee_id="emp_001", attendance_date="2026-11-14", action="in", request_id=str(uuid4()))
        self.assertTrue(photos.save(request, b"second-frame").endswith(".jpg"))
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("/object/public/" not in str(call.url) for call in calls))

    def test_storage_timeout_and_unverified_conflict_never_acknowledged(self):
        for status in [403, 503, 409]:
            with self.subTest(status=status):
                photos = SupabasePhotos(self.client(lambda _, status=status: httpx.Response(status, json={})))
                with self.assertRaises(AppError):
                    photos.save(
                        dict(employee_id="emp_001", attendance_date="2026-11-14", action="in", request_id=str(uuid4())),
                        b"frame",
                    )

    def test_public_bucket_refused_and_private_bucket_created(self):
        photos = SupabasePhotos(self.client(lambda _: httpx.Response(200, json={"id": BUCKET, "public": True})))
        with self.assertRaises(RuntimeError):
            photos.initialize()
        created = False

        def handler(request):
            nonlocal created
            if request.method == "POST":
                self.assertIn(b'"public":false', request.content)
                created = True
                return httpx.Response(200, json={"id": BUCKET})
            return (
                httpx.Response(200, json={"id": BUCKET, "public": False}) if created else httpx.Response(404, json={})
            )

        SupabasePhotos(self.client(handler)).initialize()
        self.assertTrue(created)

    def test_missing_bucket_wrapped_in_http_400_is_created_private(self):
        created = False

        def handler(request):
            nonlocal created
            if request.method == "POST":
                self.assertIn(b'"public":false', request.content)
                self.assertIn(b'"allowed_mime_types":["image/jpeg"]', request.content)
                created = True
                return httpx.Response(200, json={"id": BUCKET})
            if created:
                return httpx.Response(200, json={"id": BUCKET, "public": False})
            return httpx.Response(400, json={"statusCode": "404", "error": "Bucket not found", "code": "NoSuchBucket"})

        SupabasePhotos(self.client(handler)).initialize()
        self.assertTrue(created)

    def test_other_http_400_bucket_errors_do_not_create_bucket(self):
        for body in [{"code": "AccessDenied"}, {"code": "InvalidRequest"}, [], "invalid JSON"]:
            with self.subTest(body=body):
                methods = []

                def handler(request, body=body, methods=methods):
                    methods.append(request.method)
                    return httpx.Response(400, text=body) if isinstance(body, str) else httpx.Response(400, json=body)

                with self.assertRaises(AppError):
                    SupabasePhotos(self.client(handler)).initialize()
                self.assertEqual(methods, ["GET"])

    def test_supabase_store_v2_cameras_events_webhooks_and_outbox(self):
        def handler(request):
            path = request.url.path
            if path.endswith("/cameras") and request.method == "POST":
                return httpx.Response(201, json=[{"camera_id": "gate_1", "name": "Cổng 1", "enabled": True}])
            if path.endswith("/attendance_events") and request.method == "GET":
                return httpx.Response(200, json=[{"seq": 1, "event_id": "e1", "is_masked": True}])
            if path.endswith("/webhook_endpoints") and request.method == "POST":
                return httpx.Response(
                    201,
                    json=[
                        {
                            "endpoint_id": "wh_1",
                            "name": "ERP",
                            "url": "https://erp.local/hook",
                            "secret": "hidden-secret",
                            "events": ["attendance.recorded"],
                            "enabled": True,
                            "created_at": "2026-11-14T00:00:00Z",
                            "updated_at": "2026-11-14T00:00:00Z",
                        }
                    ],
                )
            if path.endswith("/integration_outbox") and request.method == "GET":
                return httpx.Response(200, json=[{"status": "delivered"}, {"status": "pending"}])
            return httpx.Response(200, json=[])

        store = SupabaseStore(self.client(handler))
        cam = store.upsert_camera(
            camera_id="gate_1",
            name="Cổng 1",
            source_type="rtsp",
            source_url="rtsp://127.0.0.1/s",
            direction="auto",
            liveness_mode="crowd_balanced",
            enabled=True,
            now_iso="2026-11-14T00:00:00Z",
        )
        self.assertEqual(cam["camera_id"], "gate_1")
        self.assertEqual(len(store.list_events(masked_only=True)), 1)
        wh = store.create_webhook(
            name="ERP",
            url="https://erp.local/hook",
            secret="hidden-secret",
            events=["attendance.recorded"],
            enabled=True,
            now_iso="2026-11-14T00:00:00Z",
        )
        self.assertTrue(wh["has_secret"])
        self.assertNotIn("secret", wh)
        self.assertEqual(store.outbox_summary(), {"pending": 1, "delivered": 1, "failed": 0, "dead": 0})
