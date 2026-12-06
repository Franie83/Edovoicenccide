"""Isolated regression tests for EdoVoice complaint Cloudinary uploads."""

import atexit
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Configure isolation BEFORE importing app.py.
_TEST_ROOT = tempfile.TemporaryDirectory(prefix="edovoice_complaint_tests_")
_TEST_PATH = Path(_TEST_ROOT.name)

_TEST_DATABASE = _TEST_PATH / "test_database.db"
_TEST_UPLOADS = _TEST_PATH / "uploads"

os.environ["DATABASE_URL"] = (
    "sqlite:///" + _TEST_DATABASE.as_posix()
)
os.environ["EDOVOICE_UPLOAD_FOLDER"] = str(_TEST_UPLOADS)

def _cleanup_test_environment():
    try:
        with app_module.app.app_context():
            app_module.db.session.remove()
            app_module.db.engine.dispose()
    finally:
        _TEST_ROOT.cleanup()


atexit.register(_cleanup_test_environment)

import app as app_module


class _FakeCloudinaryStreamResponse:
    def __init__(self, payload):
        self.payload = payload
        self.status = 200
        self.headers = {"Content-Length": str(len(payload))}
        self.closed = False
        self.released = False

    def stream(self, amt=65536, decode_content=False):
        yield self.payload

    def close(self):
        self.closed = True

    def release_conn(self):
        self.released = True


class ComplaintCloudinaryTests(unittest.TestCase):

    def setUp(self):
        self.app = app_module.app
        self.app.config.update(
            TESTING=True,
            WTF_CSRF_ENABLED=False,
            MAX_CONTENT_LENGTH=100 * 1024 * 1024,
        )

        self.upload_folder = (
            _TEST_UPLOADS / self._testMethodName
        )
        self.upload_folder.mkdir(parents=True, exist_ok=True)

        self.app.config["UPLOAD_FOLDER"] = str(self.upload_folder)

        self.context = self.app.app_context()
        self.context.push()

        app_module.db.session.remove()
        app_module.db.drop_all()
        app_module.db.create_all()

        self.reporter = app_module.User(
            phoneNumber="08000000001",
            fullName="Test Reporter",
            password="test-password",
            role="User",
        )

        self.admin = app_module.User(
            phoneNumber="08000000002",
            fullName="Test MDA Admin",
            password="test-password",
            role="Admin",
        )

        app_module.db.session.add_all([
            self.reporter,
            self.admin,
        ])
        app_module.db.session.commit()

        self.client = self.app.test_client()

        with self.client.session_transaction() as session:
            session["user_phone"] = self.reporter.phoneNumber
            session["user_name"] = self.reporter.fullName

    def tearDown(self):
        app_module.db.session.remove()
        self.context.pop()

    def submit_report(self, description="A valid test complaint description"):
        # Perform the same duplicate check required by the production workflow.
        duplicate_response = self.client.post(
            "/api/reports/check-duplicates",
            json={
                "category": "Test MDA Admin",
                "description": description,
                "latitude": 6.3350,
                "longitude": 5.6037,
            },
        )

        if duplicate_response.status_code != 200:
            raise AssertionError(
                "Duplicate check failed: "
                f"{duplicate_response.status_code} "
                f"{duplicate_response.get_data(as_text=True)}"
            )

        duplicate_result = duplicate_response.get_json() or {}

        if not duplicate_result.get("success"):
            raise AssertionError(
                f"Duplicate check unsuccessful: {duplicate_result}"
            )

        if duplicate_result.get("review_required"):
            raise AssertionError(
                "Unexpected duplicate candidates in isolated Cloudinary test."
            )

        return self.client.post(
            "/new-report",
            data={
                "category": "Test MDA Admin",
                "description": description,
                "latitude": "6.3350",
                "longitude": "5.6037",
                "duplicate_review_status": "clear",
                "video": (
                    io.BytesIO(b"mock video content"),
                    "complaint.mp4",
                ),
            },
            content_type="multipart/form-data",
        )

    def submit_direct_report(
        self,
        metadata,
        direct_format="mp4",
        report_id="report-direct-test-001",
    ):
        description = "A valid direct upload test complaint"

        duplicate_response = self.client.post(
            "/api/reports/check-duplicates",
            json={
                "category": "Test MDA Admin",
                "description": description,
                "latitude": 6.3350,
                "longitude": 5.6037,
            },
        )

        if duplicate_response.status_code != 200:
            raise AssertionError(
                "Duplicate check failed: "
                f"{duplicate_response.status_code} "
                f"{duplicate_response.get_data(as_text=True)}"
            )

        public_id = metadata.get("public_id")
        if (
            not isinstance(public_id, str)
            or not public_id.startswith("edovoice/reports/")
        ):
            raise AssertionError(
                "Direct-upload test metadata has an invalid public_id."
            )

        report_id = public_id.rsplit("/", 1)[-1]


        with patch.object(
            app_module.cloudinary.api,
            "resource",
            return_value=metadata,
        ) as resource_mock, patch.object(
            app_module.cloudinary_storage,
            "_configure_cloudinary",
        ):
            response = self.client.post(
                "/new-report",
                data={
                    "category": "Test MDA Admin",
                    "description": description,
                    "latitude": "6.3350",
                    "longitude": "5.6037",
                    "duplicate_review_status": "clear",
                    "direct_public_id": public_id,
                    "direct_format": direct_format,
                    "direct_report_id": report_id,
                },
                content_type="multipart/form-data",
            )

        return response, resource_mock

    @staticmethod
    def valid_direct_metadata(public_id):
        return {
            "public_id": public_id,
            "resource_type": "video",
            "type": "authenticated",
            "format": "mp4",
            "bytes": 1024,
            "duration": 5,
        }

    def prepare_valid_video(self):
        return (
            patch.object(
                app_module,
                "valid_video_content",
                return_value=True,
            ),
            patch.object(
                app_module,
                "validate_video_file",
                return_value=None,
            ),
        )

    def test_successful_upload_saves_report_and_audit(self):
        valid_content, valid_video = self.prepare_valid_video()

        with valid_content, valid_video:
            with patch.object(
                app_module.cloudinary_storage,
                "upload_video",
                return_value={
                    "public_id": "mock-public-id",
                    "resource_type": "video",
                    "delivery_type": "authenticated",
                    "format": "mp4",
                    "bytes": 1024,
                    "duration": 5,
                },
            ) as upload_mock, patch.object(
                app_module.cloudinary_storage,
                "delete_video",
            ) as delete_mock:

                response = self.submit_report()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["success"])

        report_id = response.get_json()["report_id"]

        report = app_module.Report.query.get(report_id)
        self.assertIsNotNone(report)

        self.assertEqual(
            report.videoUrl,
            f"cloudinary://edovoice/reports/{report_id}.mp4",
        )
        self.assertEqual(
            report.mda_user_id,
            self.admin.phoneNumber,
        )
        self.assertEqual(
            report.mda_assigned,
            self.admin.fullName,
        )
        self.assertEqual(report.status, "Pending")
        self.assertEqual(report.latitude, 6.3350)
        self.assertEqual(report.longitude, 5.6037)

        audit = app_module.AuditTrail.query.filter_by(
            report_id=report_id,
            action="submitted",
        ).first()

        self.assertIsNotNone(audit)
        self.assertEqual(audit.actor_name, "Test Reporter")
        self.assertEqual(audit.to_name, "Test MDA Admin")

        upload_mock.assert_called_once()
        delete_mock.assert_not_called()

        self.assertEqual(
            list(self.upload_folder.iterdir()),
            [],
            "Staging video should be removed after successful commit.",
        )

    def test_invalid_video_after_staging_is_rejected(self):
        valid_content = patch.object(
            app_module,
            "valid_video_content",
            return_value=True,
        )

        invalid_video = patch.object(
            app_module,
            "validate_video_file",
            return_value="Video validation failed.",
        )

        with valid_content, invalid_video:
            with patch.object(
                app_module.cloudinary_storage,
                "upload_video",
            ) as upload_mock:

                response = self.submit_report()

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["success"])
        upload_mock.assert_not_called()

        self.assertEqual(
            list(self.upload_folder.iterdir()),
            [],
            "Rejected staging video should be removed.",
        )

        self.assertEqual(app_module.Report.query.count(), 0)
        self.assertEqual(app_module.AuditTrail.query.count(), 0)

    def test_unconfirmed_cloudinary_upload_is_not_deleted(self):
        valid_content, valid_video = self.prepare_valid_video()

        with valid_content, valid_video:
            with patch.object(
                app_module.cloudinary_storage,
                "upload_video",
                side_effect=RuntimeError("Simulated upload failure"),
            ) as upload_mock, patch.object(
                app_module.cloudinary_storage,
                "delete_video",
            ) as delete_mock:

                response = self.submit_report()

        self.assertEqual(response.status_code, 500)
        self.assertFalse(response.get_json()["success"])

        upload_mock.assert_called_once()
        delete_mock.assert_not_called()

        self.assertEqual(
            list(self.upload_folder.iterdir()),
            [],
            "Local staging video should be removed after upload failure.",
        )

        self.assertEqual(app_module.Report.query.count(), 0)
        self.assertEqual(app_module.AuditTrail.query.count(), 0)

    def test_database_commit_failure_deletes_confirmed_cloudinary_asset(self):
        valid_content, valid_video = self.prepare_valid_video()

        with valid_content, valid_video:
            with patch.object(
                app_module.cloudinary_storage,
                "upload_video",
                return_value={
                    "public_id": "mock-public-id",
                    "resource_type": "video",
                    "delivery_type": "authenticated",
                    "format": "mp4",
                    "bytes": 1024,
                    "duration": 5,
                },
            ) as upload_mock, patch.object(
                app_module.cloudinary_storage,
                "delete_video",
            ) as delete_mock, patch.object(
                app_module.db.session(),
                "commit",
                side_effect=RuntimeError("Simulated database commit failure"),
            ):

                response = self.submit_report()

        self.assertEqual(response.status_code, 500)
        self.assertFalse(response.get_json()["success"])

        upload_mock.assert_called_once()
        delete_mock.assert_called_once()

        public_id = delete_mock.call_args.args[0]
        self.assertTrue(public_id.startswith("edovoice/reports/report-"))

        self.assertEqual(
            list(self.upload_folder.iterdir()),
            [],
            "Staging video should be removed after database failure.",
        )

        self.assertEqual(app_module.Report.query.count(), 0)
        self.assertEqual(app_module.AuditTrail.query.count(), 0)

    def test_unsupported_cloudinary_format_deletes_confirmed_asset(self):
        valid_content, valid_video = self.prepare_valid_video()

        with valid_content, valid_video:
            with patch.object(
                app_module.cloudinary_storage,
                "upload_video",
                return_value={
                    "public_id": "mock-public-id",
                    "resource_type": "video",
                    "delivery_type": "authenticated",
                    "format": "exe",
                },
            ) as upload_mock, patch.object(
                app_module.cloudinary_storage,
                "delete_video",
            ) as delete_mock:

                response = self.submit_report()

        self.assertEqual(response.status_code, 500)
        self.assertFalse(response.get_json()["success"])

        upload_mock.assert_called_once()
        delete_mock.assert_called_once()

        self.assertEqual(app_module.Report.query.count(), 0)
        self.assertEqual(app_module.AuditTrail.query.count(), 0)

        self.assertEqual(
            list(self.upload_folder.iterdir()),
            [],
            "Staging video should be removed after format rejection.",
        )


    def test_direct_cloudinary_upload_saves_report_and_audit(self):
        report_id = "report-direct-valid-001"
        public_id = f"edovoice/reports/{report_id}"
        metadata = self.valid_direct_metadata(public_id)

        with patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response, resource_mock = self.submit_direct_report(metadata)

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertTrue(response.get_json()["success"])
        self.assertEqual(response.get_json()["report_id"], report_id)

        resource_mock.assert_called_once_with(
            public_id,
            resource_type="video",
            type="authenticated",
        )
        delete_mock.assert_not_called()

        report = app_module.Report.query.get(report_id)
        self.assertIsNotNone(report)
        self.assertEqual(
            report.videoUrl,
            f"cloudinary://{public_id}.mp4",
        )
        self.assertEqual(report.latitude, 6.3350)
        self.assertEqual(report.longitude, 5.6037)
        self.assertEqual(report.mda_user_id, self.admin.phoneNumber)

        audit = app_module.AuditTrail.query.filter_by(
            report_id=report_id,
            action="submitted",
        ).first()
        self.assertIsNotNone(audit)

    def test_direct_cloudinary_upload_rejects_file_over_100_mb(self):
        report_id = "report-direct-oversize-001"
        public_id = f"edovoice/reports/{report_id}"
        metadata = self.valid_direct_metadata(public_id)
        metadata["bytes"] = app_module.MAX_VIDEO_SIZE_BYTES + 1

        with patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response, _ = self.submit_direct_report(metadata)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["success"])
        delete_mock.assert_called_once_with(public_id)
        self.assertIsNone(app_module.Report.query.get(report_id))

    def test_direct_cloudinary_upload_rejects_video_over_60_seconds(self):
        report_id = "report-direct-duration-001"
        public_id = f"edovoice/reports/{report_id}"
        metadata = self.valid_direct_metadata(public_id)
        metadata["duration"] = 61

        with patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response, _ = self.submit_direct_report(metadata)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["success"])
        delete_mock.assert_called_once_with(public_id)
        self.assertIsNone(app_module.Report.query.get(report_id))

    def test_direct_cloudinary_upload_rejects_format_mismatch(self):
        report_id = "report-direct-format-001"
        public_id = f"edovoice/reports/{report_id}"
        metadata = self.valid_direct_metadata(public_id)
        metadata["format"] = "mov"

        with patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response, _ = self.submit_direct_report(
                metadata,
                direct_format="mp4",
            )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["success"])
        delete_mock.assert_called_once_with(public_id)
        self.assertIsNone(app_module.Report.query.get(report_id))

    def test_direct_cloudinary_upload_rejects_missing_size_metadata(self):
        report_id = "report-direct-missing-size-001"
        public_id = f"edovoice/reports/{report_id}"
        metadata = self.valid_direct_metadata(public_id)
        metadata.pop("bytes")

        with patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response, _ = self.submit_direct_report(metadata)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["success"])
        delete_mock.assert_called_once_with(public_id)
        self.assertIsNone(app_module.Report.query.get(report_id))

    def test_direct_cloudinary_upload_does_not_delete_unverified_asset(self):
        report_id = "report-direct-unverified-001"
        public_id = f"edovoice/reports/{report_id}"
        metadata = self.valid_direct_metadata(public_id)
        metadata["type"] = "upload"

        with patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response, resource_mock = self.submit_direct_report(metadata)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["success"])
        resource_mock.assert_called_once()
        delete_mock.assert_not_called()
        self.assertIsNone(app_module.Report.query.get(report_id))


    def test_missing_cloudinary_duration_validates_authenticated_webm_bytes(self):
        report_id = "report-direct-missing-duration-valid-001"
        public_id = f"edovoice/reports/{report_id}"
        payload = b"w" * 37307

        metadata = self.valid_direct_metadata(public_id)
        metadata.update({
            "format": "webm",
            "bytes": len(payload),
            "duration": None,
        })

        upstream = _FakeCloudinaryStreamResponse(payload)
        inspected_paths = []

        def inspect_actual_video(path):
            video_path = Path(path)
            self.assertTrue(video_path.exists())
            self.assertEqual(video_path.stat().st_size, len(payload))
            inspected_paths.append(video_path)
            return None

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ) as stream_mock, patch.object(
            app_module,
            "validate_video_file",
            side_effect=inspect_actual_video,
        ) as validator_mock, patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response, _ = self.submit_direct_report(
                metadata,
                direct_format="webm",
            )

        self.assertEqual(
            response.status_code,
            200,
            response.get_data(as_text=True),
        )
        self.assertTrue(response.get_json()["success"])
        self.assertEqual(response.get_json()["report_id"], report_id)

        stream_mock.assert_called_once_with(
            public_id,
            "webm",
            method="GET",
        )
        validator_mock.assert_called_once()
        self.assertEqual(len(inspected_paths), 1)
        self.assertFalse(inspected_paths[0].exists())
        self.assertTrue(upstream.closed)
        self.assertTrue(upstream.released)
        delete_mock.assert_not_called()

        self.assertIsNotNone(app_module.Report.query.get(report_id))
        self.assertIsNotNone(
            app_module.AuditTrail.query.filter_by(
                report_id=report_id,
                action="submitted",
            ).first()
        )

    def test_missing_cloudinary_duration_rejects_video_over_60_seconds(self):
        report_id = "report-direct-missing-duration-long-001"
        public_id = f"edovoice/reports/{report_id}"
        payload = b"w" * 37307

        metadata = self.valid_direct_metadata(public_id)
        metadata.update({
            "format": "webm",
            "bytes": len(payload),
            "duration": None,
        })

        upstream = _FakeCloudinaryStreamResponse(payload)
        inspected_paths = []

        def reject_long_video(path):
            video_path = Path(path)
            self.assertTrue(video_path.exists())
            inspected_paths.append(video_path)
            return "Video duration must not exceed 60 seconds."

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ), patch.object(
            app_module,
            "validate_video_file",
            side_effect=reject_long_video,
        ), patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response, _ = self.submit_direct_report(
                metadata,
                direct_format="webm",
            )

        self.assertEqual(
            response.status_code,
            400,
            response.get_data(as_text=True),
        )
        self.assertFalse(response.get_json()["success"])
        delete_mock.assert_called_once_with(public_id)

        self.assertTrue(upstream.closed)
        self.assertTrue(upstream.released)
        self.assertEqual(len(inspected_paths), 1)
        self.assertFalse(inspected_paths[0].exists())

        self.assertIsNone(app_module.Report.query.get(report_id))
        self.assertEqual(
            app_module.AuditTrail.query.filter_by(
                report_id=report_id,
            ).count(),
            0,
        )


class ResolutionVideoPlaybackTests(unittest.TestCase):

    def setUp(self):
        ComplaintCloudinaryTests.setUp(self)

        self.super_admin = app_module.User(
            phoneNumber="08000000003",
            fullName="Test Super Admin",
            password="test-password",
            role="SuperAdmin",
        )

        self.other_user = app_module.User(
            phoneNumber="08000000004",
            fullName="Other Reporter",
            password="test-password",
            role="User",
        )

        self.other_admin = app_module.User(
            phoneNumber="08000000005",
            fullName="Other MDA Admin",
            password="test-password",
            role="Admin",
        )

        app_module.db.session.add_all([
            self.super_admin,
            self.other_user,
            self.other_admin,
        ])
        app_module.db.session.commit()

    def tearDown(self):
        ComplaintCloudinaryTests.tearDown(self)

    def login_as(self, user):
        with self.client.session_transaction() as session:
            session["user_phone"] = user.phoneNumber
            session["user_name"] = user.fullName

    def create_report(
        self,
        report_id="playback-report",
        owner=None,
        assigned_admin=None,
        forwarded_from=None,
        evidence_url="cloudinary://edovoice/reports/playback-report.mp4",
        resolution_url="cloudinary://edovoice/resolutions/playback-report.mp4",
    ):
        owner = owner or self.reporter
        assigned_admin = assigned_admin or self.admin

        report = app_module.Report(
            id=report_id,
            userPhoneNumber=owner.phoneNumber,
            category=assigned_admin.fullName,
            description="Playback access-control test report",
            videoUrl=evidence_url,
            resolutionVideoUrl=resolution_url,
            status="Resolved",
            mda_user_id=assigned_admin.phoneNumber,
            mda_assigned=assigned_admin.fullName,
            forwarded_from_user=forwarded_from,
        )

        app_module.db.session.add(report)
        app_module.db.session.commit()

        return report

    def make_upstream(
        self,
        status=200,
        headers=None,
        chunks=None,
    ):
        class FakeUpstream:
            def __init__(self):
                self.status = status
                self.headers = headers or {
                    "Content-Type": "video/mp4",
                    "Content-Length": "6",
                    "Accept-Ranges": "bytes",
                }
                self.chunks = chunks or [b"abc", b"def"]
                self.closed = False
                self.stream_calls = []

            def stream(self, amt, decode_content):
                self.stream_calls.append((amt, decode_content))
                yield from self.chunks

            def close(self):
                self.closed = True

        return FakeUpstream()

    def test_unauthenticated_playback_is_rejected(self):
        self.create_report()

        with self.client.session_transaction() as session:
            session.clear()

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/evidence"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_unknown_user_cannot_access_video(self):
        self.create_report()

        with self.client.session_transaction() as session:
            session["user_phone"] = "09999999999"

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/evidence"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_report_owner_can_access_evidence_and_resolution(self):
        self.create_report()

        upstream = self.make_upstream()

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ) as open_mock:
            evidence = self.client.get(
                "/media/reports/playback-report/evidence"
            )
            evidence_body = b"".join(evidence.response)
            evidence.close()

            resolution = self.client.get(
                "/media/reports/playback-report/resolution"
            )
            resolution_body = b"".join(resolution.response)
            resolution.close()

        self.assertEqual(evidence.status_code, 200)
        self.assertEqual(evidence_body, b"abcdef")
        self.assertEqual(resolution.status_code, 200)
        self.assertEqual(resolution_body, b"abcdef")
        self.assertEqual(open_mock.call_count, 2)

        self.assertEqual(
            open_mock.call_args_list[0].kwargs["public_id"],
            "edovoice/reports/playback-report",
        )
        self.assertEqual(
            open_mock.call_args_list[1].kwargs["public_id"],
            "edovoice/resolutions/playback-report",
        )

    def test_assigned_mda_admin_can_access_report_video(self):
        self.create_report()
        self.login_as(self.admin)

        upstream = self.make_upstream()

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )
            body = b"".join(response.response)
            response.close()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(body, b"abcdef")
        open_mock.assert_called_once()

    def test_unassigned_report_owner_cannot_access_another_users_video(self):
        self.create_report(owner=self.other_user)

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/evidence"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_unassigned_mda_admin_cannot_access_report_video(self):
        self.create_report()
        self.login_as(self.other_admin)

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_forwarding_removes_previous_admin_access(self):
        self.create_report(
            forwarded_from=self.admin.phoneNumber
        )
        self.login_as(self.admin)

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_forwarding_removes_reporter_access(self):
        self.create_report(
            forwarded_from=self.reporter.phoneNumber
        )

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/evidence"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_super_admin_can_access_report_video(self):
        self.create_report()
        self.login_as(self.super_admin)

        upstream = self.make_upstream()

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )
            body = b"".join(response.response)
            response.close()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(body, b"abcdef")
        open_mock.assert_called_once()

    def test_range_request_preserves_partial_response_headers(self):
        self.create_report()

        upstream = self.make_upstream(
            status=206,
            headers={
                "Content-Type": "video/mp4",
                "Content-Length": "3",
                "Content-Range": "bytes 0-2/6",
                "Accept-Ranges": "bytes",
            },
            chunks=[b"abc"],
        )

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/resolution",
                headers={"Range": "bytes=0-2"},
            )
            body = b"".join(response.response)
            response.close()

        self.assertEqual(response.status_code, 206)
        self.assertEqual(body, b"abc")
        self.assertEqual(response.headers.get("Content-Range"), "bytes 0-2/6")
        self.assertEqual(response.headers.get("Accept-Ranges"), "bytes")
        self.assertEqual(response.headers.get("Content-Type"), "video/mp4")
        self.assertEqual(response.headers.get("Cache-Control"), "private, no-store")
        self.assertEqual(
            open_mock.call_args.kwargs["range_header"],
            "bytes=0-2",
        )
        self.assertTrue(upstream.closed)

    def test_head_request_returns_headers_without_video_body(self):
        self.create_report()

        upstream = self.make_upstream()

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ) as open_mock:
            response = self.client.head(
                "/media/reports/playback-report/resolution"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(), b"")
        self.assertEqual(response.headers.get("Content-Type"), "video/mp4")
        self.assertEqual(response.headers.get("Content-Length"), "6")
        self.assertEqual(
            open_mock.call_args.kwargs["method"],
            "HEAD",
        )

        response.close()
        self.assertTrue(upstream.closed)

    def test_unsatisfied_range_preserves_416_and_content_range(self):
        self.create_report()

        upstream = self.make_upstream(
            status=416,
            headers={
                "Content-Range": "bytes */6",
                "Accept-Ranges": "bytes",
            },
        )

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ):
            response = self.client.get(
                "/media/reports/playback-report/resolution",
                headers={"Range": "bytes=99-120"},
            )

        self.assertEqual(response.status_code, 416)
        self.assertEqual(
            response.headers.get("Content-Range"),
            "bytes */6",
        )
        response.close()
        self.assertTrue(upstream.closed)

    def test_missing_cloudinary_asset_returns_404(self):
        self.create_report()

        upstream = self.make_upstream(status=404)

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ):
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )

        self.assertEqual(response.status_code, 404)
        self.assertTrue(upstream.closed)

    def test_cloudinary_server_failure_returns_502(self):
        self.create_report()

        upstream = self.make_upstream(status=500)

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            return_value=upstream,
        ):
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )

        self.assertEqual(response.status_code, 502)
        self.assertTrue(upstream.closed)

    def test_cloudinary_connection_exception_returns_502(self):
        self.create_report()

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
            side_effect=RuntimeError("Simulated connection failure"),
        ):
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )

        self.assertEqual(response.status_code, 502)

    def test_invalid_video_type_is_rejected_before_cloudinary_access(self):
        self.create_report()

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/unknown"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_invalid_cloudinary_reference_is_rejected(self):
        self.create_report(
            resolution_url="https://example.com/private-video.mp4"
        )

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_missing_resolution_video_is_rejected(self):
        self.create_report(resolution_url=None)

        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/playback-report/resolution"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_unknown_report_is_rejected(self):
        with patch.object(
            app_module.cloudinary_storage,
            "open_video_stream",
        ) as open_mock:
            response = self.client.get(
                "/media/reports/does-not-exist/resolution"
            )

        self.assertEqual(response.status_code, 404)
        open_mock.assert_not_called()

    def test_public_static_video_path_is_blocked(self):
        response = self.client.get(
            "/static/uploads/videos/private-test.mp4"
        )

        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)



class ResolutionVideoUploadTests(ComplaintCloudinaryTests):
    """Regression tests for authenticated Cloudinary resolution uploads."""

    def setUp(self):
        super().setUp()

        self.report = app_module.Report(
            id="resolution-upload-report",
            userPhoneNumber=self.reporter.phoneNumber,
            category=self.admin.fullName,
            description="Resolution upload regression test",
            videoUrl=None,
            resolutionVideoUrl=None,
            status="In Progress",
            mda_user_id=self.admin.phoneNumber,
            mda_assigned=self.admin.fullName,
            forwarded_from_user=None,
        )
        app_module.db.session.add(self.report)
        app_module.db.session.commit()
        self.login_as(self.admin)

    def login_as(self, user):
        with self.client.session_transaction() as session:
            session["user_phone"] = user.phoneNumber
            session["user_name"] = user.fullName

    def submit_resolution(self):
        return self.client.post(
            f"/api/reports/{self.report.id}/resolution-video",
            data={
                "resolutionVideo": (
                    io.BytesIO(b"mock video content"),
                    "resolution.mp4",
                ),
            },
            content_type="multipart/form-data",
        )

    def cloudinary_metadata(self, file_path, public_id):
        return {
            "public_id": public_id,
            "resource_type": "video",
            "delivery_type": "authenticated",
            "format": "mp4",
            "bytes": 1024,
            "duration": 5,
        }

    def test_successful_resolution_upload_saves_cloudinary_reference(self):
        with patch.object(
            app_module,
            "valid_video_content",
            return_value=True,
        ), patch.object(
            app_module,
            "validate_video_file",
            return_value=None,
        ), patch.object(
            app_module.cloudinary_storage,
            "upload_video",
            side_effect=self.cloudinary_metadata,
        ) as upload_mock, patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response = self.submit_resolution()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["success"])

        app_module.db.session.refresh(self.report)
        self.assertTrue(
            self.report.resolutionVideoUrl.startswith("cloudinary://")
        )
        self.assertTrue(
            self.report.resolutionVideoUrl.endswith(".mp4")
        )
        self.assertEqual(self.report.status, "Completed")

        audit = app_module.AuditTrail.query.filter_by(
            report_id=self.report.id,
            action="resolution_video_uploaded",
        ).first()
        self.assertIsNotNone(audit)

        uploaded_id = upload_mock.call_args.args[1]
        self.assertTrue(
            uploaded_id.startswith(
                f"edovoice/resolutions/{self.report.id}_"
            )
        )
        delete_mock.assert_not_called()
        self.assertEqual(list(self.upload_folder.iterdir()), [])

    def test_unauthorized_user_cannot_upload_resolution_video(self):
        self.login_as(self.reporter)

        with patch.object(
            app_module.cloudinary_storage,
            "upload_video",
        ) as upload_mock:
            response = self.submit_resolution()

        self.assertNotEqual(response.status_code, 200)
        upload_mock.assert_not_called()

    def test_invalid_video_signature_prevents_cloudinary_upload(self):
        with patch.object(
            app_module,
            "valid_video_content",
            return_value=False,
        ), patch.object(
            app_module.cloudinary_storage,
            "upload_video",
        ) as upload_mock:
            response = self.submit_resolution()

        self.assertEqual(response.status_code, 400)
        upload_mock.assert_not_called()
        self.assertEqual(list(self.upload_folder.iterdir()), [])

    def test_video_validation_failure_prevents_cloudinary_upload(self):
        with patch.object(
            app_module,
            "valid_video_content",
            return_value=True,
        ), patch.object(
            app_module,
            "validate_video_file",
            return_value="Video validation failed",
        ), patch.object(
            app_module.cloudinary_storage,
            "upload_video",
        ) as upload_mock:
            response = self.submit_resolution()

        self.assertEqual(response.status_code, 400)
        upload_mock.assert_not_called()
        self.assertEqual(list(self.upload_folder.iterdir()), [])

    def test_cloudinary_upload_failure_does_not_delete_unconfirmed_asset(self):
        with patch.object(
            app_module,
            "valid_video_content",
            return_value=True,
        ), patch.object(
            app_module,
            "validate_video_file",
            return_value=None,
        ), patch.object(
            app_module.cloudinary_storage,
            "upload_video",
            side_effect=RuntimeError("Simulated Cloudinary failure"),
        ), patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response = self.submit_resolution()

        self.assertEqual(response.status_code, 500)
        delete_mock.assert_not_called()
        self.assertEqual(list(self.upload_folder.iterdir()), [])

    def test_database_commit_failure_deletes_confirmed_new_asset(self):
        with patch.object(
            app_module,
            "valid_video_content",
            return_value=True,
        ), patch.object(
            app_module,
            "validate_video_file",
            return_value=None,
        ), patch.object(
            app_module.cloudinary_storage,
            "upload_video",
            side_effect=self.cloudinary_metadata,
        ) as upload_mock, patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock, patch.object(
            app_module.db.session(),
            "commit",
            side_effect=RuntimeError("Simulated database commit failure"),
        ):
            response = self.submit_resolution()

        self.assertEqual(response.status_code, 500)
        uploaded_id = upload_mock.call_args.args[1]
        delete_mock.assert_called_once_with(uploaded_id)
        self.assertEqual(list(self.upload_folder.iterdir()), [])

    def test_old_cloudinary_resolution_is_deleted_after_successful_commit(self):
        old_public_id = (
            f"edovoice/resolutions/{self.report.id}_previous"
        )
        self.report.resolutionVideoUrl = (
            f"cloudinary://{old_public_id}.mp4"
        )
        app_module.db.session.commit()

        with patch.object(
            app_module,
            "valid_video_content",
            return_value=True,
        ), patch.object(
            app_module,
            "validate_video_file",
            return_value=None,
        ), patch.object(
            app_module.cloudinary_storage,
            "upload_video",
            side_effect=self.cloudinary_metadata,
        ), patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response = self.submit_resolution()

        self.assertEqual(response.status_code, 200)
        delete_mock.assert_called_once_with(old_public_id)

    def test_unsupported_cloudinary_format_is_rejected_and_cleaned_up(self):
        def unsupported_metadata(file_path, public_id):
            return {
                "public_id": public_id,
                "resource_type": "video",
                "delivery_type": "authenticated",
                "format": "exe",
                "bytes": 1024,
                "duration": 5,
            }

        with patch.object(
            app_module,
            "valid_video_content",
            return_value=True,
        ), patch.object(
            app_module,
            "validate_video_file",
            return_value=None,
        ), patch.object(
            app_module.cloudinary_storage,
            "upload_video",
            side_effect=unsupported_metadata,
        ) as upload_mock, patch.object(
            app_module.cloudinary_storage,
            "delete_video",
        ) as delete_mock:
            response = self.submit_resolution()

        self.assertEqual(response.status_code, 500)
        delete_mock.assert_called_once_with(upload_mock.call_args.args[1])
        self.assertEqual(list(self.upload_folder.iterdir()), [])

# ResolutionVideoUploadTests reuses the complaint fixture helpers, but must
# not inherit and rerun the complaint test cases against its own report setup.
for _inherited_test_name in dir(ComplaintCloudinaryTests):
    if _inherited_test_name.startswith("test_"):
        setattr(
            ResolutionVideoUploadTests,
            _inherited_test_name,
            None,
        )

class UsersDirectoryAccessTests(unittest.TestCase):

    def setUp(self):
        ComplaintCloudinaryTests.setUp(self)

        self.super_admin = app_module.User(
            phoneNumber="08000000003",
            fullName="Test Super Admin",
            password="test-password",
            role="SuperAdmin",
        )

        self.other_admin = app_module.User(
            phoneNumber="08000000005",
            fullName="Other MDA Admin",
            password="test-password",
            role="Admin",
        )

        app_module.db.session.add_all([
            self.super_admin,
            self.other_admin,
        ])
        app_module.db.session.commit()

    def tearDown(self):
        ComplaintCloudinaryTests.tearDown(self)

    def login_as(self, user):
        with self.client.session_transaction() as session:
            session["user_phone"] = user.phoneNumber
            session["user_name"] = user.fullName

    def test_admin_directory_hides_super_admin_and_all_phone_numbers(self):
        self.login_as(self.admin)

        response = self.client.get("/users")

        self.assertEqual(response.status_code, 200)

        page = response.get_data(as_text=True)

        self.assertIn("View the user directory", page)

        self.assertIn("Test Reporter", page)
        self.assertIn("Test MDA Admin", page)
        self.assertIn("Other MDA Admin", page)

        self.assertNotIn("Test Super Admin", page)

        self.assertNotIn(self.reporter.phoneNumber, page)
        self.assertNotIn(self.admin.phoneNumber, page)
        self.assertNotIn(self.other_admin.phoneNumber, page)
        self.assertNotIn(self.super_admin.phoneNumber, page)

        self.assertIn("Read-only directory access", page)
        self.assertNotIn("Add New User", page)
        self.assertNotIn("addUserForm", page)
        self.assertNotIn("editUserForm", page)
        self.assertNotIn("deleteConfirmModal", page)

    def test_admin_cannot_search_directory_by_phone_number(self):
        self.login_as(self.admin)

        response = self.client.get(
            "/users",
            query_string={"search": self.reporter.phoneNumber},
        )

        self.assertEqual(response.status_code, 200)

        page = response.get_data(as_text=True)

        self.assertNotIn("Test Reporter", page)
        # The submitted search term may remain in the search input.
        # It must not produce the matching user's directory record.
        self.assertIn(
            f'value="{self.reporter.phoneNumber}"',
            page,
        )
        self.assertNotIn("Test Super Admin", page)

    def test_super_admin_retains_full_directory_and_management_controls(self):
        self.login_as(self.super_admin)

        response = self.client.get("/users")

        self.assertEqual(response.status_code, 200)

        page = response.get_data(as_text=True)

        self.assertIn("Manage all system users", page)

        self.assertIn("Test Reporter", page)
        self.assertIn("Test MDA Admin", page)
        self.assertIn("Other MDA Admin", page)
        self.assertIn("Test Super Admin", page)

        self.assertIn(self.reporter.phoneNumber, page)
        self.assertIn(self.admin.phoneNumber, page)
        self.assertIn(self.other_admin.phoneNumber, page)
        self.assertIn(self.super_admin.phoneNumber, page)

        self.assertIn("Add New User", page)
        self.assertIn("addUserForm", page)
        self.assertIn("editUserForm", page)
        self.assertIn("deleteConfirmModal", page)
