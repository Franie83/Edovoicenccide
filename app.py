import hashlib
from werkzeug.exceptions import RequestEntityTooLarge
from flask import abort
from flask import Flask, render_template, request, redirect, url_for, session, jsonify, flash, send_from_directory, Response
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import datetime, timedelta

from models import db, User, Report, AuditTrail, DuplicateDecision
import cloudinary_storage
import cloudinary.utils
import cloudinary.api
from sqlalchemy import or_, text, inspect as sqlalchemy_inspect
import os
import secrets
import sys
import tempfile
import stat  # Added for file permission handling
import traceback  # Added for better error tracking
import uuid
import subprocess
import shutil
import math
import json
import difflib

# ========== Path handling for executable ==========
if getattr(sys, 'frozen', False):
    # Running as compiled executable
    BASE_DIR = os.path.dirname(sys.executable)
    # Use AppData for database persistence (writable location)
    APP_DATA = os.path.join(os.environ.get('LOCALAPPDATA', BASE_DIR), 'EdoVoice')
    INSTANCE_PATH = os.path.join(APP_DATA, 'instance')
    # Use temp folder for video uploads
    UPLOAD_FOLDER = os.path.join(tempfile.gettempdir(), 'EdoVoice_uploads')
else:
    # Running as a script during development or production.
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    INSTANCE_PATH = os.path.join(BASE_DIR, 'instance')

    configured_upload_folder = os.environ.get(
        "EDOVOICE_UPLOAD_FOLDER", ""
    ).strip()

    production_marker = (
        os.environ.get("EDOVOICE_ENV", "").strip().lower()
        in {"production", "prod"}
        or os.environ.get("RENDER", "").strip().lower() == "true"
    )

    if production_marker and not configured_upload_folder:
        # Render Free has no persistent disk. Use temporary staging
        # storage; Cloudinary remains the permanent video store.
        configured_upload_folder = os.path.join(
            tempfile.gettempdir(),
            "EdoVoice_uploads",
        )

    if configured_upload_folder:
        if production_marker and not os.path.isabs(
            configured_upload_folder
        ):
            raise RuntimeError(
                "Production EDOVOICE_UPLOAD_FOLDER must be an "
                "absolute path."
            )

        UPLOAD_FOLDER = os.path.abspath(configured_upload_folder)
    else:
        UPLOAD_FOLDER = os.path.join(
            BASE_DIR, "static", "uploads", "videos"
        )

# Create necessary folders
os.makedirs(INSTANCE_PATH, exist_ok=True)
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
# ======================================================

# 1. APP FIRST
app = Flask(__name__)

# Production must receive a strong secret from its environment.
APP_ENVIRONMENT = os.environ.get(
    "EDOVOICE_ENV", "development"
).strip().lower()

IS_PRODUCTION = (
    APP_ENVIRONMENT in {"production", "prod"}
    or os.environ.get("RENDER", "").strip().lower() == "true"
)

configured_secret = os.environ.get("SECRET_KEY")

if IS_PRODUCTION:
    if not configured_secret or len(configured_secret) < 32:
        raise RuntimeError(
            "Production requires SECRET_KEY with at least 32 characters."
        )
    flask_secret = configured_secret
else:
    # Persist a random local development key so sessions survive restarts.
    if configured_secret:
        flask_secret = configured_secret
    else:
        development_secret_path = os.path.join(
            INSTANCE_PATH, ".flask_secret_key"
        )

        try:
            with open(
                development_secret_path, "x", encoding="utf-8"
            ) as secret_file:
                secret_file.write(secrets.token_urlsafe(48))
        except FileExistsError:
            pass

        with open(
            development_secret_path, "r", encoding="utf-8"
        ) as secret_file:
            flask_secret = secret_file.read().strip()

        if len(flask_secret) < 32:
            raise RuntimeError(
                "Local development secret file is invalid. "
                "Remove instance/.flask_secret_key and restart."
            )

app.config["SECRET_KEY"] = flask_secret

# Secure session-cookie defaults.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    DEBUG=not IS_PRODUCTION,
)

# Local-only development quick-access accounts.
# Never load demo credentials in production.
QUICK_ACCESS_ACCOUNTS = []

if not IS_PRODUCTION:
    quick_access_definitions = [
        ("Super Admin", "SUPER_ADMIN"),
        ("Admin", "ADMIN"),
        ("User", "RESIDENT"),
    ]

    for label, account_key in quick_access_definitions:
        phone = os.environ.get(
            f"EDOVOICE_QUICK_{account_key}_PHONE", ""
        ).strip()
        password = os.environ.get(
            f"EDOVOICE_QUICK_{account_key}_PASSWORD", ""
        )

        if phone and password:
            QUICK_ACCESS_ACCOUNTS.append({
                "label": label,
                "phone": phone,
                "password": password,
            })

app.config["QUICK_ACCESS_ACCOUNTS"] = QUICK_ACCESS_ACCOUNTS

# ========== Database configuration ==========
# Local development defaults to SQLite.
# Production requires a PostgreSQL DATABASE_URL.
database_url = os.environ.get("DATABASE_URL", "").strip()

if database_url.startswith("postgres://"):
    database_url = "postgresql://" + database_url[len("postgres://"):]

if database_url.startswith("postgresql://"):
    database_url = "postgresql+psycopg://" + database_url[len("postgresql://"):]

if IS_PRODUCTION:
    if not database_url:
        raise RuntimeError(
            "Production requires DATABASE_URL pointing to PostgreSQL."
        )
    if not database_url.startswith("postgresql+psycopg://"):
        raise RuntimeError(
            "Production DATABASE_URL must use PostgreSQL."
        )
elif not database_url:
    database_url = (
        f'sqlite:///{os.path.join(INSTANCE_PATH, "edovoice.db")}'
    )

app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Attach models.db to this app
db.init_app(app)

# 2. VIDEO CONFIG
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB

# Video upload security limits.
MAX_VIDEO_SIZE_BYTES = 100 * 1024 * 1024
MAX_VIDEO_DURATION_SECONDS = 60

# EDOVOICE_FFPROBE_STARTUP_DIAGNOSTIC
def log_ffprobe_startup_diagnostic():
    """Report FFprobe availability without blocking application startup."""
    print("[EdoVoice FFprobe diagnostic] Starting executable check.")

    try:
        executable = (
            os.environ.get("FFPROBE_PATH")
            or shutil.which("ffprobe")
        )

        if not executable or not os.path.isfile(executable):
            print(
                "[EdoVoice FFprobe diagnostic] "
                "NOT FOUND: FFprobe is unavailable."
            )
            return

        print(
            "[EdoVoice FFprobe diagnostic] "
            f"Executable: {executable}"
        )

        result = subprocess.run(
            [executable, "-version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        if result.returncode == 0:
            version_line = (
                result.stdout.strip().splitlines()[0]
                if result.stdout.strip()
                else "Version output unavailable."
            )
            print(
                "[EdoVoice FFprobe diagnostic] "
                f"PASS: {version_line}"
            )
        else:
            print(
                "[EdoVoice FFprobe diagnostic] "
                f"FAILED: exit code {result.returncode}"
            )

    except Exception as exc:
        print(
            "[EdoVoice FFprobe diagnostic] "
            f"ERROR: {type(exc).__name__}"
        )

    print("[EdoVoice FFprobe diagnostic] Startup check completed.")


log_ffprobe_startup_diagnostic()



ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'mov', 'avi', 'mkv', 'webm'}


def allowed_video_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_VIDEO_EXTENSIONS


# VIDEO SECURITY HELPERS

def valid_video_content(video_file, extension):
    """
    Check common container signatures.
    The extension alone is not sufficient validation.
    """
    try:
        video_file.stream.seek(0)
        header = video_file.stream.read(16)
        video_file.stream.seek(0)

        if extension in {"mp4", "mov"}:
            return len(header) >= 8 and header[4:8] == b"ftyp"

        if extension == "avi":
            return (
                len(header) >= 12
                and header[:4] == b"RIFF"
                and header[8:12] == b"AVI "
            )

        if extension in {"mkv", "webm"}:
            return header.startswith(bytes.fromhex("1A45DFA3"))

        return False

    except Exception:
        return False


def validate_video_file(video_path):
    """
    Validate the actual video file size and duration.

    Returns None when valid, otherwise a user-safe error message.
    """
    try:
        if not os.path.isfile(video_path):
            return "Uploaded video could not be found."

        file_size = os.path.getsize(video_path)

        if file_size <= 0:
            return "The uploaded video is empty."

        if file_size > MAX_VIDEO_SIZE_BYTES:
            return "Video file must not exceed 100 MB."

        ffprobe_path = (
            os.environ.get("FFPROBE_PATH")
            or shutil.which("ffprobe")
        )

        if not ffprobe_path or not os.path.isfile(ffprobe_path):
            print("FFprobe executable is unavailable.")
            return "Video inspection is temporarily unavailable."

        command = [
            ffprobe_path,
            "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,duration",
            "-of", "json",
            video_path,
        ]

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

        if result.returncode != 0:
            print(f"FFprobe failed: {result.stderr[:500]}")
            return "The uploaded file is not a readable video."

        metadata = json.loads(result.stdout or "{}")

        video_streams = [
            stream for stream in metadata.get("streams", [])
            if stream.get("codec_type") == "video"
        ]

        if not video_streams:
            return "The uploaded file contains no video stream."

        duration = None

        format_duration = (
            metadata.get("format", {}).get("duration")
        )

        if format_duration not in (None, "N/A"):
            try:
                duration = float(format_duration)
            except (TypeError, ValueError):
                duration = None

        if duration is None:
            stream_durations = []

            for stream in video_streams:
                value = stream.get("duration")

                if value not in (None, "N/A"):
                    try:
                        parsed = float(value)
                        if math.isfinite(parsed) and parsed > 0:
                            stream_durations.append(parsed)
                    except (TypeError, ValueError):
                        pass

            if stream_durations:
                duration = max(stream_durations)

        # Fallback for MP4 files without container or stream duration metadata.
        if (
            duration is None
            or not math.isfinite(duration)
            or duration <= 0
        ):
            try:
                frame_command = [
                    ffprobe_path,
                    "-v", "error",
                    "-select_streams", "v:0",
                    "-show_frames",
                    "-show_entries",
                    "frame=best_effort_timestamp_time",
                    "-of", "json",
                    video_path,
                ]

                frame_result = subprocess.run(
                    frame_command,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )

                if frame_result.returncode == 0:
                    frame_metadata = json.loads(
                        frame_result.stdout or "{}"
                    )
                    frames = frame_metadata.get("frames", [])
                    timestamps = []
                    timestamps_valid = len(frames) >= 2

                    for frame in frames:
                        raw_timestamp = frame.get(
                            "best_effort_timestamp_time"
                        )

                        try:
                            timestamp = float(raw_timestamp)
                        except (TypeError, ValueError):
                            timestamps_valid = False
                            break

                        if not math.isfinite(timestamp):
                            timestamps_valid = False
                            break

                        timestamps.append(timestamp)

                    if (
                        timestamps_valid
                        and len(timestamps) == len(frames)
                    ):
                        intervals = []
                        monotonic = True

                        for index in range(1, len(timestamps)):
                            interval = (
                                timestamps[index] - timestamps[index - 1]
                            )

                            if interval < 0:
                                monotonic = False
                                break

                            if interval > 0:
                                intervals.append(interval)

                        if monotonic and intervals:
                            ordered_intervals = sorted(intervals)
                            middle = len(ordered_intervals) // 2

                            if len(ordered_intervals) % 2 == 0:
                                median_interval = (
                                    ordered_intervals[middle - 1]
                                    + ordered_intervals[middle]
                                ) / 2.0
                            else:
                                median_interval = ordered_intervals[middle]

                            final_interval = (
                                timestamps[-1] - timestamps[-2]
                            )

                            tail_interval = max(
                                median_interval,
                                final_interval,
                            )

                            estimated_duration = (
                                timestamps[-1]
                                - timestamps[0]
                                + tail_interval
                            )

                            if (
                                math.isfinite(estimated_duration)
                                and estimated_duration > 0
                            ):
                                duration = estimated_duration
                                print(
                                    "Video duration estimated from "
                                    f"{len(frames)} decoded frames: "
                                    f"{duration:.3f} seconds."
                                )
                else:
                    print(
                        "FFprobe frame inspection failed: "
                        f"{(frame_result.stderr or '').strip()[:500]}"
                    )

            except (
                subprocess.TimeoutExpired,
                OSError,
                ValueError,
                TypeError,
            ) as exc:
                print(f"Frame-duration fallback failed: {exc}")

        if (
            duration is None
            or not math.isfinite(duration)
            or duration <= 0
        ):
            return "The video duration could not be verified."

        if duration > MAX_VIDEO_DURATION_SECONDS:
            return "Video duration must not exceed 60 seconds."

        return None

    except subprocess.TimeoutExpired:
        print("FFprobe timed out while inspecting an upload.")
        return "Video inspection timed out. Please try again."

    except (OSError, ValueError, TypeError) as exc:
        print(f"Video validation failed: {exc}")
        return "The uploaded video could not be validated."

    except Exception as exc:
        print(f"Unexpected video validation error: {exc}")
        return "Video validation failed. Please try again."



def stored_video_path(stored_url):
    """
    Resolve only filenames stored under the application's
    expected video URL prefix. Reject traversal and external paths.
    """
    prefix = "/static/uploads/videos/"

    if not isinstance(stored_url, str):
        return None

    if not stored_url.startswith(prefix):
        return None

    filename = stored_url[len(prefix):]

    if (
        not filename
        or filename in {".", ".."}
        or os.path.basename(filename) != filename
        or "/" in filename
        or chr(92) in filename
    ):
        return None

    upload_root = os.path.realpath(app.config["UPLOAD_FOLDER"])
    full_path = os.path.realpath(os.path.join(upload_root, filename))

    try:
        if os.path.commonpath([upload_root, full_path]) != upload_root:
            return None
    except ValueError:
        return None

    return full_path



# HELPERS
def get_user(phone):
    return User.query.get(phone)


def login_required(f):
    from functools import wraps

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_phone' not in session:
            return redirect(url_for('login'))

        user = get_user(session['user_phone'])
        if user is None:
            session.clear()
            flash(
                'Your session is no longer valid. Please login again.',
                'error'
            )
            return redirect(url_for('login'))

        return f(*args, **kwargs)

    return decorated_function


def role_required(*roles):
    def decorator(f):
        from functools import wraps

        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_phone' not in session:
                return redirect(url_for('login'))

            user = get_user(session['user_phone'])

            # Reject stale sessions whose user no longer exists.
            if user is None:
                session.clear()
                flash(
                    'Your session is no longer valid. Please login again.',
                    'error'
                )
                return redirect(url_for('login'))

            # Reject users whose role is not authorized.
            if user.role not in roles:
                flash('Access denied', 'error')
                return redirect(url_for('dashboard'))

            return f(*args, **kwargs)

        return decorated_function

    return decorator

@app.template_filter('datetimeformat')
def datetimeformat(value):
    return datetime.fromtimestamp(value).strftime('%Y-%m-%d %H:%M')


# USER API ROUTES
@app.route('/api/users', methods=['POST'])
@login_required
@role_required('SuperAdmin')
def api_create_user():
    data = request.json
    if not data or get_user(data['phoneNumber']):
        return jsonify({'error': 'Invalid data or user exists'}), 400
    user = User(
        phoneNumber=data['phoneNumber'],
        fullName=data['fullName'],
        password=generate_password_hash(data['password']),
        role=data['role'],
    )
    db.session.add(user)
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/users/<phone>', methods=['PUT'])
@login_required
@role_required('SuperAdmin')
def api_update_user(phone):
    user = User.query.get_or_404(phone)
    data = request.json
    if not data:
        return jsonify({'error': 'No JSON data'}), 400
    user.fullName = data['fullName']
    user.role = data['role']
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/users/<phone>', methods=['DELETE'])
@login_required
@role_required('SuperAdmin')
def api_delete_user(phone):
    if phone == '07000000001':
        return jsonify({'error': 'Cannot delete system admin'}), 403
    user = User.query.get_or_404(phone)
    db.session.delete(user)
    db.session.commit()
    return jsonify({'success': True})


# ========== UPDATED: Improved delete report with better error handling ==========
# ========== CORRECTED: Delete report with proper audit trail handling ==========
def get_verified_cloudinary_video(public_id):
    """Retrieve and verify an authenticated EdoVoice Cloudinary video."""
    prefix = "edovoice/reports/"

    if (
        not isinstance(public_id, str)
        or not public_id.startswith(prefix)
        or len(public_id) <= len(prefix)
    ):
        return None

    try:
        cloudinary_storage._configure_cloudinary()

        resource = cloudinary.api.resource(
            public_id,
            resource_type="video",
            type="authenticated",
        )

        if (
            not isinstance(resource, dict)
            or resource.get("public_id") != public_id
            or resource.get("resource_type") != "video"
            or resource.get("type") != "authenticated"
        ):
            return None

        return resource

    except Exception as exc:
        print(
            "Cloudinary resource verification failed: "
            f"{type(exc).__name__}"
        )
        return None


def validate_cloudinary_video_duration(
    public_id,
    video_format,
    expected_bytes,
):
    """
    Verify duration from the actual authenticated Cloudinary video.

    The video is streamed to a temporary file with a strict size limit.
    Neither the signed URL nor Cloudinary credentials are exposed.
    """
    temporary_path = None
    response = None
    bytes_written = 0

    try:
        response = cloudinary_storage.open_video_stream(
            public_id,
            video_format,
            method="GET",
        )

        if response is None or getattr(response, "status", None) != 200:
            return "The uploaded video could not be retrieved for inspection."

        headers = getattr(response, "headers", {}) or {}
        content_length = headers.get("Content-Length")

        if content_length is not None:
            try:
                declared_length = int(content_length)
            except (TypeError, ValueError):
                declared_length = None

            if (
                declared_length is not None
                and (
                    declared_length <= 0
                    or declared_length > MAX_VIDEO_SIZE_BYTES
                )
            ):
                return "Video file must not exceed 100 MB."

        with tempfile.NamedTemporaryFile(
            mode="wb",
            suffix=f".{video_format}",
            prefix="edovoice_verify_",
            delete=False,
        ) as temporary_file:
            temporary_path = temporary_file.name

            for chunk in response.stream(
                amt=64 * 1024,
                decode_content=False,
            ):
                if not isinstance(chunk, (bytes, bytearray)):
                    return "The uploaded video stream could not be verified."

                if not chunk:
                    continue

                bytes_written += len(chunk)

                if bytes_written > MAX_VIDEO_SIZE_BYTES:
                    return "Video file must not exceed 100 MB."

                temporary_file.write(chunk)

            temporary_file.flush()

        if bytes_written <= 0:
            return "The uploaded video is empty."

        if bytes_written != expected_bytes:
            return "The uploaded video size could not be verified."

        return validate_video_file(temporary_path)

    except Exception as exc:
        print(
            "Cloudinary video duration verification failed: "
            f"{type(exc).__name__}"
        )
        return "The uploaded video duration could not be verified."

    finally:
        if response is not None:
            try:
                cloudinary_storage.close_video_stream(response)
            except Exception as exc:
                print(
                    "Cloudinary verification stream cleanup failed: "
                    f"{type(exc).__name__}"
                )

        if temporary_path and os.path.exists(temporary_path):
            try:
                os.remove(temporary_path)
            except OSError as exc:
                print(
                    "Temporary video cleanup failed: "
                    f"{type(exc).__name__}"
                )


def verify_cloudinary_public_id(public_id):
    """Compatibility wrapper for authenticated video verification."""
    return get_verified_cloudinary_video(public_id)
@app.route('/api/reports/<report_id>', methods=['DELETE'])
@login_required
@role_required('SuperAdmin')
def delete_report(report_id):
    try:
        report = Report.query.get(report_id)

        if not report:
            return jsonify({
                'success': False,
                'error': 'Report not found',
            }), 404

        if report.is_deleted:
            return jsonify({
                'success': True,
                'message': 'Report was already deleted',
                'soft_deleted': True,
            }), 200

        current_user = get_user(session['user_phone'])

        report.is_deleted = True
        report.deleted_at = datetime.utcnow()
        report.deleted_by = current_user.phoneNumber if current_user else None

        db.session.add(AuditTrail(
            report_id=report.id,
            action='soft_delete',
            actor_name=(current_user.fullName if current_user else 'Unknown'),
            timestamp=datetime.utcnow(),
        ))

        db.session.commit()

        return jsonify({
            'success': True,
            'message': 'Report soft-deleted. Evidence retained for audit.',
            'soft_deleted': True,
        }), 200

    except Exception:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({
            'success': False,
            'error': 'Unable to delete report',
        }), 500

@app.route('/api/reports/<report_id>/status', methods=['POST'])
@login_required
@role_required('SuperAdmin', 'Admin')
def update_status(report_id):
    report = Report.query.get_or_404(report_id)
    if report.is_deleted:
        return jsonify({'error': 'Report access denied'}), 404

    current = get_user(session['user_phone'])

    if current is None:
        return jsonify({'error': 'Report access denied: User not found'}), 404

    if current.role == 'SuperAdmin':
        pass
    elif current.role == 'Admin':
        if report.mda_user_id != current.phoneNumber:
            return jsonify({'error': 'Report access denied: You are not the assigned MDA'}), 404
        if report.forwarded_from_user == current.phoneNumber:
            return jsonify({'error': 'Report access denied: You forwarded this report away'}), 404
    else:
        return jsonify({'error': 'Report access denied: Invalid role'}), 404

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            'success': False,
            'error': 'A valid JSON object is required',
        }), 400

    new_status = data.get('status')
    allowed_statuses = {'Pending', 'In Progress', 'Completed'}

    if (
        not isinstance(new_status, str)
        or new_status.strip() not in allowed_statuses
    ):
        return jsonify({
            'success': False,
            'error': (
                'Invalid status. Allowed values: '
                'Pending, In Progress, Completed'
            ),
        }), 400

    feedback = data.get('feedback', '')

    if not isinstance(feedback, str):
        return jsonify({
            'success': False,
            'error': 'Feedback must be text.',
        }), 400

    feedback = feedback.strip()

    if len(feedback) > 3000:
        return jsonify({
            'success': False,
            'error': 'Feedback cannot exceed 3000 characters.',
        }), 400

    if feedback and len(feedback) < 10:
        return jsonify({
            'success': False,
            'error': 'Feedback must contain at least 10 characters.',
        }), 400

    new_status = new_status.strip()
    old_status = report.status or 'Unspecified'
    old_resolution_url = None

    if (
        report.status == 'Completed'
        and new_status in ['Pending', 'In Progress']
    ):
        old_resolution_url = report.resolutionVideoUrl
        report.resolutionVideoUrl = None

    report.status = new_status

    # Record a transition or a meaningful feedback-only update.
    if old_status != new_status or feedback:
        audit = AuditTrail(
            report_id=report.id,
            action='status_changed',
            actor_name=current.fullName or current.phoneNumber,
            from_name=old_status,
            to_name=new_status,
            details=feedback or None,
            timestamp=datetime.utcnow(),
        )
        db.session.add(audit)

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({
            'success': False,
            'error': 'Status update failed. No changes were saved.',
        }), 500

    # Remove the previous resolution file only after a successful commit.
    if old_resolution_url:
        full_path = stored_video_path(old_resolution_url)

        if full_path and os.path.isfile(full_path):
            try:
                os.remove(full_path)
                print(f"Deleted resolution video: {full_path}")
            except OSError as exc:
                print(f"Resolution video cleanup failed: {exc}")

    return jsonify({
        'success': True,
        'status': new_status,
        'prompt_resolution_video': new_status == 'Completed',
    })


@app.route('/api/reports/<report_id>/resolution-video', methods=['POST'])
@login_required
@role_required('SuperAdmin', 'Admin')
def upload_resolution_video(report_id):
    report = Report.query.get_or_404(report_id)
    if report.is_deleted:
        return jsonify({'error': 'Report access denied'}), 404

    current = get_user(session['user_phone'])

    # Preserve the existing report-level authorization rules.
    if current is None:
        return jsonify({'error': 'Report access denied: User not found'}), 404

    if current.role == 'SuperAdmin':
        pass
    elif current.role == 'Admin':
        if report.mda_user_id != current.phoneNumber:
            return jsonify({'error': 'Report access denied: You are not the assigned MDA'}), 404
        if report.forwarded_from_user == current.phoneNumber:
            return jsonify({'error': 'Report access denied: You forwarded this report away'}), 404
    else:
        return jsonify({'error': 'Report access denied: Invalid role'}), 404

    video_file = request.files.get('resolutionVideo')

    if not video_file or not video_file.filename:
        return jsonify({
            'success': False,
            'error': 'No video file provided',
        }), 400

    if not allowed_video_file(video_file.filename):
        return jsonify({
            'success': False,
            'error': 'Invalid video format',
        }), 400

    extension = video_file.filename.rsplit('.', 1)[1].lower()

    if not valid_video_content(video_file, extension):
        return jsonify({
            'success': False,
            'error': 'The uploaded file does not contain a valid video signature',
        }), 400

    filename = secure_filename(
        f"resolution_{report_id}_{uuid.uuid4().hex}.{extension}"
    )

    upload_folder = app.config['UPLOAD_FOLDER']
    os.makedirs(upload_folder, exist_ok=True)
    video_path = os.path.join(upload_folder, filename)

    old_resolution_url = report.resolutionVideoUrl
    old_status = report.status

    # The flat ID matches the existing Cloudinary storage ID validator.
    safe_report_id = secure_filename(str(report.id))
    if not safe_report_id:
        return jsonify({
            'success': False,
            'error': 'Invalid report identifier',
        }), 400

    requested_public_id = (
        f"edovoice/resolutions/{safe_report_id}_{uuid.uuid4().hex}"
    )

    cloudinary_upload_confirmed = False
    cloudinary_public_id = None
    committed = False

    try:
        video_file.save(video_path)

        validation_error = validate_video_file(video_path)
        if validation_error:
            return jsonify({
                'success': False,
                'error': validation_error,
            }), 400

        upload_result = cloudinary_storage.upload_video(
            video_path,
            requested_public_id,
        )

        # The storage helper validates the upstream Cloudinary response.
        # Only the exact requested asset may be referenced or compensated.
        if not isinstance(upload_result, dict):
            raise RuntimeError("Cloudinary returned invalid upload metadata")

        cloudinary_public_id = upload_result.get('public_id')
        cloudinary_upload_confirmed = (
            cloudinary_public_id == requested_public_id
        )

        stored_format = str(
            upload_result.get('format') or ''
        ).lower()

        if not cloudinary_upload_confirmed:
            raise RuntimeError("Cloudinary public ID did not match the request")

        if upload_result.get('resource_type') != 'video':
            raise RuntimeError("Cloudinary resource type is not video")

        if upload_result.get('delivery_type') != 'authenticated':
            raise RuntimeError("Cloudinary video is not authenticated")

        if stored_format not in {'mp4', 'mov', 'avi', 'mkv', 'webm'}:
            raise RuntimeError("Cloudinary returned an unsupported video format")

        report.resolutionVideoUrl = (
            f"cloudinary://{cloudinary_public_id}.{stored_format}"
        )
        report.status = 'Completed'

        resolution_audit = AuditTrail(
            report_id=report.id,
            action='resolution_video_uploaded',
            actor_name=current.fullName or current.phoneNumber,
            from_name=old_status,
            to_name='Completed',
            details='Resolution video evidence uploaded successfully.',
            timestamp=datetime.utcnow(),
        )

        db.session.add(resolution_audit)
        db.session.commit()
        committed = True

    except Exception as exc:
        db.session.rollback()

        # Compensate only for the exact confirmed new upload.
        if cloudinary_upload_confirmed and cloudinary_public_id:
            try:
                cloudinary_storage.delete_video(cloudinary_public_id)
            except Exception as cleanup_exc:
                print(
                    "New resolution Cloudinary cleanup failed: "
                    f"{cleanup_exc}"
                )

        print(f"Resolution upload failed: {exc}")

        return jsonify({
            'success': False,
            'error': 'File upload failed',
        }), 500

    finally:
        try:
            if os.path.isfile(video_path):
                os.remove(video_path)
        except OSError as cleanup_exc:
            print(f"Resolution staging cleanup failed: {cleanup_exc}")

    if not committed:
        return jsonify({
            'success': False,
            'error': 'File upload failed',
        }), 500

    # Remove an old Cloudinary asset only after the new DB reference commits.
    if isinstance(old_resolution_url, str) and old_resolution_url.startswith(
        'cloudinary://'
    ):
        old_reference = old_resolution_url[len('cloudinary://'):]
        if '.' in old_reference:
            old_public_id, old_format = old_reference.rsplit('.', 1)
            old_prefix = f"edovoice/resolutions/{safe_report_id}_"

            if (
                old_public_id.startswith(old_prefix)
                and old_format.lower() in {'mp4', 'mov', 'avi', 'mkv', 'webm'}
            ):
                try:
                    cloudinary_storage.delete_video(old_public_id)
                except Exception as cleanup_exc:
                    print(
                        "Old resolution Cloudinary cleanup failed: "
                        f"{cleanup_exc}"
                    )

    # Preserve cleanup for legacy local resolution videos.
    if old_resolution_url:
        old_path = stored_video_path(old_resolution_url)

        if old_path and old_path != os.path.realpath(video_path):
            try:
                if os.path.isfile(old_path):
                    os.remove(old_path)
            except OSError as cleanup_exc:
                print(f"Old resolution video cleanup failed: {cleanup_exc}")

    return jsonify({
        'success': True,
        'status': 'Completed',
        'message': 'Resolution video uploaded successfully',
    })


@app.route('/')
def index():
    return redirect(url_for('register'))


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        phone = request.form['phoneNumber']
        password = request.form['password']
        full_name = request.form['fullName']
        if get_user(phone):
            flash('Phone number already registered', 'error')
            return render_template('register.html')
        user = User(
            phoneNumber=phone,
            fullName=full_name,
            password=generate_password_hash(password),
            role='User',
        )
        db.session.add(user)
        db.session.commit()
        flash('Account created! Please login.', 'success')
        return redirect(url_for('login'))
    return render_template('register.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        phone = request.form['phoneNumber']
        password = request.form['password']
        user = get_user(phone)
        if user and check_password_hash(user.password, password):
            session['user_phone'] = phone
            session['user_name'] = user.fullName
            session['user_role'] = user.role
            return redirect(url_for('dashboard'))
        flash('Invalid credentials', 'error')
    return render_template('login.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


# ========== PASSWORD RESET ROUTES ==========
@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """Handle password reset requests"""
    if request.method == 'POST':
        phone = request.form.get('phoneNumber', '').strip()

        if not phone or not phone.isdigit() or len(phone) != 11:
            flash('Please enter a valid 11-digit phone number', 'error')
            return render_template('forgot_password.html')

        user = get_user(phone)

        # Always show same message for security (don't reveal if user exists)
        if user:
            # Generate reset token
            token = user.generate_reset_token()

            # In production, send SMS via Africa's Talking, Twilio, etc.
            # For demo, we'll log to console and show on screen
            reset_link = url_for('reset_password', token=token, _external=True)
            print(f"\nðŸ” PASSWORD RESET LINK for {phone}: {reset_link}\n")

            # Flash different messages based on environment
            if app.debug:
                flash(f'ðŸ” DEMO MODE: Reset link: {reset_link}', 'success')
            else:
                flash('âœ… Password reset link has been sent to your phone via SMS', 'success')
        else:
            # Still show success message for security
            flash('âœ… If this phone number exists, a reset link will be sent', 'success')

        return redirect(url_for('forgot_password'))

    return render_template('forgot_password.html')


@app.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    """Reset password using token"""
    # Find user with this token
    user = User.query.filter_by(reset_token=token).first()

    if not user or not user.verify_reset_token(token):
        flash('Invalid or expired reset link. Please request a new one.', 'error')
        return redirect(url_for('forgot_password'))

    if request.method == 'POST':
        password = request.form.get('password', '')
        confirm = request.form.get('confirm_password', '')

        # Validate password
        if len(password) < 6:
            flash('Password must be at least 6 characters', 'error')
            return render_template('reset_password.html', token=token)

        if password != confirm:
            flash('Passwords do not match', 'error')
            return render_template('reset_password.html', token=token)

        # Update password
        user.password = generate_password_hash(password)
        user.clear_reset_token()  # Remove token after use

        flash('âœ… Password reset successful! Please login with your new password.', 'success')
        return redirect(url_for('login'))

    return render_template('reset_password.html', token=token)


@app.route('/resend-reset-link', methods=['POST'])
def resend_reset_link():
    """Resend password reset link (API endpoint)"""
    phone = request.json.get('phoneNumber', '')
    user = get_user(phone)

    if user:
        token = user.generate_reset_token()
        reset_link = url_for('reset_password', token=token, _external=True)

        # Log for demo
        print(f"\nðŸ” NEW RESET LINK for {phone}: {reset_link}\n")

        return jsonify({
            'success': True,
            'message': 'Reset link resent successfully',
            'debug_link': reset_link if app.debug else None
        })

    return jsonify({'success': False, 'error': 'User not found'}), 404
# ========== END PASSWORD RESET ROUTES ==========


@app.route('/dashboard')
@login_required
def dashboard():
    session.pop("_flashes", None)  # Clear stale error messages
    user = get_user(session['user_phone'])
    if user is None:
        session.clear()
        flash(
            'Your session is no longer valid. Please login again.',
            'error'
        )
        return redirect(url_for('login'))

    page = request.args.get('page', 1, type=int)
    status = request.args.get('status')
    search = request.args.get('search', '')

    query = Report.query


    query = query.filter(Report.is_deleted.is_(False))
    # SuperAdmin: sees everything
    if user.role == 'SuperAdmin':
        pass

    # User: only own reports, excluding ones they forwarded away
    elif user.role == 'User':
        query = query.filter(
            Report.userPhoneNumber == user.phoneNumber,
            or_(
                Report.forwarded_from_user.is_(None),
                Report.forwarded_from_user != user.phoneNumber,
            ),
        )

    # Admin: reports in their category or assigned to them, excluding ones they forwarded away
    elif user.role == 'Admin':
        query = query.filter(
            or_(
                Report.mda_user_id == user.phoneNumber,
                (
                    or_(
                        Report.mda_user_id.is_(None),
                        Report.mda_user_id == '',
                    )
                    & (Report.category == user.fullName)
                ),
            ),
            or_(
                Report.forwarded_from_user.is_(None),
                Report.forwarded_from_user != user.phoneNumber,
            ),
        )

    if status:
        query = query.filter_by(status=status)
    if search:
        query = query.filter(
            or_(
                Report.description.contains(search),
                Report.category.contains(search),
            )
        )

    reports = query.order_by(Report.timestamp.desc()).paginate(
        page=page, per_page=10, error_out=False
    )

    # report.history is available via backref on AuditTrail.report

    admin_users = (
        db.session.query(User)
        .filter(User.role == 'Admin')
        .order_by(User.fullName)
        .all()
    )

    return render_template('dashboard.html', reports=reports, admin_users=admin_users)




# =========================================================
# DUPLICATE INCIDENT PREVENTION
# =========================================================

def _edovoice_duplicate_fingerprint(category, description, latitude, longitude):
    """Bind a duplicate review to the exact report details checked."""
    payload = {
        "category": category.strip().casefold(),
        "description": " ".join(description.casefold().split()),
        "latitude": round(float(latitude), 6),
        "longitude": round(float(longitude), 6),
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _edovoice_distance_metres(lat1, lon1, lat2, lon2):
    """Calculate great-circle distance between two GPS points."""
    earth_radius = 6371000.0

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    value = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1)
        * math.cos(phi2)
        * math.sin(delta_lambda / 2) ** 2
    )

    value = min(1.0, max(0.0, value))
    return 2 * earth_radius * math.atan2(
        math.sqrt(value),
        math.sqrt(1.0 - value),
    )


def _edovoice_find_duplicate_reports(category, description, latitude, longitude):
    """
    Find possible duplicate incidents.

    GPS proximity alone is never sufficient. A candidate must also
    have a similar description and the same MDA category.
    """
    now = datetime.utcnow().timestamp()
    maximum_age_seconds = 30 * 24 * 60 * 60
    maximum_distance_metres = 500
    minimum_similarity = 0.45

    normalized_description = " ".join(description.casefold().split())

    candidates = (
        Report.query
        .filter(
            Report.is_deleted.is_(False),
            Report.category == category,
            Report.latitude.isnot(None),
            Report.longitude.isnot(None),
        )
        .all()
    )

    matches = []

    for report in candidates:
        try:
            report_latitude = float(report.latitude)
            report_longitude = float(report.longitude)

            if (
                not math.isfinite(report_latitude)
                or not math.isfinite(report_longitude)
                or not -90 <= report_latitude <= 90
                or not -180 <= report_longitude <= 180
            ):
                continue

            report_timestamp = report.timestamp

            if isinstance(report_timestamp, datetime):
                report_timestamp = report_timestamp.timestamp()
            else:
                report_timestamp = float(report_timestamp)

            age_seconds = abs(now - report_timestamp)

            if age_seconds > maximum_age_seconds:
                continue

            distance = _edovoice_distance_metres(
                latitude,
                longitude,
                report_latitude,
                report_longitude,
            )

            if distance > maximum_distance_metres:
                continue

            existing_description = " ".join(
                (report.description or "").casefold().split()
            )

            similarity = difflib.SequenceMatcher(
                None,
                normalized_description,
                existing_description,
            ).ratio()

            if similarity < minimum_similarity:
                continue

            matches.append({
                "report": report,
                "distance": distance,
                "similarity": similarity,
                "age": age_seconds,
            })

        except (TypeError, ValueError, OverflowError):
            continue

    matches.sort(
        key=lambda item: (
            -item["similarity"],
            item["distance"],
            item["age"],
        )
    )

    return matches[:10]


@app.route('/api/reports/check-duplicates', methods=['POST'])
def check_duplicate_reports():
    """Check for possible duplicate incidents before video upload."""
    if 'user_phone' not in session:
        abort(404)

    current_user = get_user(session['user_phone'])

    if current_user is None or current_user.role != 'User':
        abort(404)

    data = request.get_json(silent=True) or {}

    category = str(data.get('category') or '').strip()
    description = str(data.get('description') or '').strip()

    if not category or len(category) > 100:
        return jsonify({
            'success': False,
            'error': 'Select a valid MDA category.',
        }), 400

    selected_admin = User.query.filter_by(
        role='Admin',
        fullName=category,
    ).first()

    if selected_admin is None:
        return jsonify({
            'success': False,
            'error': 'Selected MDA category is invalid.',
        }), 400

    if len(description) < 10 or len(description) > 5000:
        return jsonify({
            'success': False,
            'error': 'Description must contain 10 to 5000 characters.',
        }), 400

    try:
        latitude = float(data.get('latitude'))
        longitude = float(data.get('longitude'))
    except (TypeError, ValueError):
        return jsonify({
            'success': False,
            'error': 'Valid GPS coordinates are required.',
        }), 400

    if (
        not math.isfinite(latitude)
        or not math.isfinite(longitude)
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        return jsonify({
            'success': False,
            'error': 'GPS coordinates are outside valid ranges.',
        }), 400

    matches = _edovoice_find_duplicate_reports(
        category,
        description,
        latitude,
        longitude,
    )

    candidate_ids = [
        item["report"].id
        for item in matches
    ]

    checked_at = datetime.utcnow().timestamp()

    fingerprint = _edovoice_duplicate_fingerprint(
        category,
        description,
        latitude,
        longitude,
    )

    session['duplicate_review'] = {
        'fingerprint': fingerprint,
        'candidate_ids': candidate_ids,
        'checked_at': checked_at,
        'status': 'review' if candidate_ids else 'clear',
    }

    # This signed Flask session allowlist grants temporary access
    # to candidate evidence videos, not to the candidate report pages.
    session['duplicate_preview_ids'] = candidate_ids
    session['duplicate_preview_at'] = checked_at

    response_candidates = []

    for item in matches:
        report = item["report"]

        try:
            report_date = datetime.fromtimestamp(
                float(report.timestamp)
            ).strftime("%d %b %Y, %I:%M %p")
        except (TypeError, ValueError, OverflowError, OSError):
            report_date = "Date unavailable"

        response_candidates.append({
            'id': report.id,
            'category': report.category,
            'description': report.description,
            'status': report.status,
            'date': report_date,
            'distance_metres': round(item["distance"]),
            'similarity_percent': round(item["similarity"] * 100),
            'video_url': url_for(
                'protected_report_video',
                report_id=report.id,
                video_type='evidence',
                duplicate_preview='1',
            ),
        })

    return jsonify({
        'success': True,
        'review_required': bool(candidate_ids),
        'candidate_count': len(candidate_ids),
        'candidates': response_candidates,
        'message': (
            'Possible matching reports were found. Review them before proceeding.'
            if candidate_ids
            else 'No likely matching report was found.'
        ),
    })


@app.route('/api/reports/duplicate-decision', methods=['POST'])
def record_duplicate_decision():
    """Record a resident's confirmation that an incident is the same."""
    if 'user_phone' not in session:
        abort(404)

    current_user = get_user(session['user_phone'])

    if current_user is None or current_user.role != 'User':
        abort(404)

    data = request.get_json(silent=True) or {}
    report_id = str(data.get('report_id') or '').strip()

    review = session.get('duplicate_review') or {}
    candidate_ids = review.get('candidate_ids') or []
    checked_at = review.get('checked_at')

    if (
        not report_id
        or report_id not in candidate_ids
        or not checked_at
        or datetime.utcnow().timestamp() - float(checked_at) > 600
    ):
        return jsonify({
            'success': False,
            'error': 'This duplicate review has expired. Please check again.',
        }), 409

    existing_report = db.session.get(Report, report_id)

    if existing_report is None:
        return jsonify({
            'success': False,
            'error': 'The matching report is no longer available.',
        }), 404

    try:
        decision = DuplicateDecision(
            resident_phone=current_user.phoneNumber,
            existing_report_id=existing_report.id,
            decision='same_incident',
            timestamp=datetime.utcnow(),
        )

        db.session.add(decision)
        db.session.commit()

        session.pop('duplicate_review', None)
        session.pop('duplicate_preview_ids', None)
        session.pop('duplicate_preview_at', None)

        return jsonify({
            'success': True,
            'duplicate_confirmed': True,
            'submission_blocked': True,
            'message': (
                'Submission stopped. You confirmed that this is the same '
                'incident as the existing report. No new report was created.'
            ),
        })

    except Exception:
        db.session.rollback()
        traceback.print_exc()

        return jsonify({
            'success': False,
            'error': 'Unable to record your decision. Please try again.',
        }), 500


@app.route('/new-report', methods=['GET', 'POST'])
@login_required
def new_report():
    admin_users = (
        db.session.query(User)
        .filter(User.role == 'Admin')
        .order_by(User.fullName)
        .all()
    )

    if request.method == 'POST':
        video_path = None
        cloudinary_public_id = None
        cloudinary_upload_confirmed = False

        try:
            selected_admin_name = (
                request.form.get('category') or ''
            ).strip()

            if not selected_admin_name:
                return jsonify({
                    'success': False,
                    'error': 'Issue Category (MDA admin) is required.',
                }), 400

            if len(selected_admin_name) > 100:
                return jsonify({
                    'success': False,
                    'error': 'Selected MDA admin name is too long.',
                }), 400

            # The submitted category must identify an existing Admin.
            selected_admin = User.query.filter_by(
                role='Admin',
                fullName=selected_admin_name,
            ).first()

            if selected_admin is None:
                return jsonify({
                    'success': False,
                    'error': 'Selected MDA admin is invalid.',
                }), 400

            # Validate and normalize the report description.
            description = (
                request.form.get('description') or ''
            ).strip()

            if len(description) < 10:
                return jsonify({
                    'success': False,
                    'error': 'Description must contain at least 10 characters.',
                }), 400

            if len(description) > 5000:
                return jsonify({
                    'success': False,
                    'error': 'Description must not exceed 5000 characters.',
                }), 400

            # GPS coordinates are mandatory for every new report.
            raw_latitude = (
                request.form.get('latitude') or ''
            ).strip()
            raw_longitude = (
                request.form.get('longitude') or ''
            ).strip()

            if not raw_latitude or not raw_longitude:
                return jsonify({
                    'success': False,
                    'error': (
                        'GPS location is required. Enable location services '
                        'and capture your location before submitting.'
                    ),
                }), 400

            try:
                latitude = float(raw_latitude)
                longitude = float(raw_longitude)
            except (TypeError, ValueError):
                return jsonify({
                    'success': False,
                    'error': 'GPS coordinates must be valid numbers.',
                }), 400

            if (
                not math.isfinite(latitude)
                or not math.isfinite(longitude)
            ):
                return jsonify({
                    'success': False,
                    'error': 'GPS coordinates must be finite numbers.',
                }), 400

            if not -90 <= latitude <= 90:
                return jsonify({
                    'success': False,
                    'error': 'Latitude must be between -90 and 90.',
                }), 400

            if not -180 <= longitude <= 180:
                return jsonify({
                    'success': False,
                    'error': 'Longitude must be between -180 and 180.',
                }), 400

            # Require a recent duplicate review bound to these exact details.
            review = session.get('duplicate_review') or {}
            review_age = (
                datetime.utcnow().timestamp()
                - float(review.get('checked_at') or 0)
            )

            fingerprint = _edovoice_duplicate_fingerprint(
                selected_admin_name,
                description,
                latitude,
                longitude,
            )

            if (
                review_age < 0
                or review_age > 600
                or review.get('fingerprint') != fingerprint
            ):
                return jsonify({
                    'success': False,
                    'error': (
                        'Please check for existing reports again before '
                        'submitting this incident.'
                    ),
                    'duplicate_check_required': True,
                }), 409

            # Repeat the search to detect reports created after the first check.
            latest_matches = _edovoice_find_duplicate_reports(
                selected_admin_name,
                description,
                latitude,
                longitude,
            )

            latest_ids = [
                item['report'].id
                for item in latest_matches
            ]

            reviewed_ids = review.get('candidate_ids') or []

            if latest_ids != reviewed_ids:
                session.pop('duplicate_review', None)
                session.pop('duplicate_preview_ids', None)
                session.pop('duplicate_preview_at', None)

                return jsonify({
                    'success': False,
                    'error': (
                        'The matching reports have changed. Please review '
                        'the latest duplicate-check results.'
                    ),
                    'duplicate_check_required': True,
                }), 409

            expected_review_status = (
                'different_incident'
                if latest_ids
                else 'clear'
            )

            submitted_review_status = (
                request.form.get('duplicate_review_status') or ''
            ).strip()

            if submitted_review_status != expected_review_status:
                return jsonify({
                    'success': False,
                    'error': (
                        'Review the possible matching reports and confirm '
                        'whether this is a different incident.'
                    ),
                    'duplicate_review_required': bool(latest_ids),
                }), 409

            direct_public_id = (request.form.get('direct_public_id') or '').strip()
            direct_format    = (request.form.get('direct_format') or '').strip().lower()
            direct_report_id = (request.form.get('direct_report_id') or '').strip()

            if direct_public_id or direct_report_id or direct_format:
                if (
                    not direct_public_id.startswith('edovoice/reports/')
                    or not direct_report_id.startswith('report-')
                    or direct_format not in {'mp4', 'mov', 'avi', 'mkv', 'webm'}
                ):
                    return jsonify({'success': False, 'error': 'Invalid direct upload metadata.'}), 400
                if direct_public_id != f'edovoice/reports/{direct_report_id}':
                    return jsonify({'success': False, 'error': 'Upload metadata mismatch.'}), 400
                cloudinary_metadata = get_verified_cloudinary_video(
                    direct_public_id
                )

                if cloudinary_metadata is None:
                    return jsonify({
                        'success': False,
                        'error': 'Uploaded video could not be verified.',
                    }), 400

                cloudinary_public_id = direct_public_id
                cloudinary_upload_confirmed = True

                actual_format = cloudinary_metadata.get("format")
                actual_bytes = cloudinary_metadata.get("bytes")
                actual_duration = cloudinary_metadata.get("duration")

                format_is_valid = (
                    isinstance(actual_format, str)
                    and actual_format.lower() in ALLOWED_VIDEO_EXTENSIONS
                )

                format_matches_browser = (
                    isinstance(actual_format, str)
                    and actual_format.lower() == direct_format
                )

                size_has_valid_type = (
                    isinstance(actual_bytes, int)
                    and not isinstance(actual_bytes, bool)
                )

                size_is_within_limit = (
                    size_has_valid_type
                    and 0 < actual_bytes <= MAX_VIDEO_SIZE_BYTES
                )

                duration_has_valid_type = (
                    isinstance(actual_duration, (int, float))
                    and not isinstance(actual_duration, bool)
                    and math.isfinite(actual_duration)
                )

                duration_is_within_limit = (
                    duration_has_valid_type
                    and 0 < actual_duration <= MAX_VIDEO_DURATION_SECONDS
                )

                duration_verification_error = None

                # Cloudinary may omit duration for browser-recorded WebM.
                # In that case, inspect the actual authenticated video bytes.
                if (
                    actual_duration is None
                    and format_is_valid
                    and format_matches_browser
                    and size_is_within_limit
                ):
                    duration_verification_error = (
                        validate_cloudinary_video_duration(
                            cloudinary_public_id,
                            actual_format.lower(),
                            actual_bytes,
                        )
                    )

                    duration_is_within_limit = (
                        duration_verification_error is None
                    )

                    print(
                        "[Cloudinary duration fallback] "
                        f"verified={duration_is_within_limit}; "
                        f"reason={duration_verification_error!r}"
                    )

                metadata_valid = all((
                    format_is_valid,
                    format_matches_browser,
                    size_is_within_limit,
                    duration_is_within_limit,
                ))

                # Diagnostic only: never log credentials or the Cloudinary public ID.
                print(
                    "[Cloudinary upload validation] "
                    f"actual_format={actual_format!r}; "
                    f"browser_format={direct_format!r}; "
                    f"format_allowed={format_is_valid}; "
                    f"format_matches={format_matches_browser}; "
                    f"bytes={actual_bytes!r}; "
                    f"bytes_type={type(actual_bytes).__name__}; "
                    f"size_type_valid={size_has_valid_type}; "
                    f"size_within_limit={size_is_within_limit}; "
                    f"duration={actual_duration!r}; "
                    f"duration_type={type(actual_duration).__name__}; "
                    f"duration_type_valid={duration_has_valid_type}; "
                    f"duration_within_limit={duration_is_within_limit}; "
                    f"metadata_valid={metadata_valid}"
                )

                if not metadata_valid:
                    try:
                        cloudinary_storage.delete_video(
                            cloudinary_public_id
                        )
                        cloudinary_upload_confirmed = False
                    except Exception as cleanup_error:
                        print(
                            "Rejected direct-upload cleanup failed: "
                            f"{type(cleanup_error).__name__}"
                        )

                    return jsonify({
                        'success': False,
                        'error': (
                            'The uploaded video failed server-side '
                            'validation. Videos must be an allowed format, '
                            'no larger than 100 MB, and no longer than '
                            '60 seconds.'
                        ),
                    }), 400

                report_id = direct_report_id
                stored_format = actual_format.lower()
                video_url = f"cloudinary://{cloudinary_public_id}.{stored_format.lower()}"
                report = Report(
                    id=report_id,
                    userPhoneNumber=session['user_phone'],
                    category=selected_admin_name,
                    description=description,
                    videoUrl=video_url,
                    latitude=latitude,
                    longitude=longitude,
                    status='Pending',
                    mda_user_id=selected_admin.phoneNumber,
                    mda_assigned=selected_admin.fullName,
                    forwarded_from_user=None,
                )
                db.session.add(report)
                db.session.add(AuditTrail(
                    report_id=report.id,
                    action='submitted',
                    actor_name=session.get('user_name') or session['user_phone'],
                    from_name=session.get('user_name') or session['user_phone'],
                    to_name=selected_admin_name,
                    timestamp=datetime.utcnow(),
                ))
                db.session.commit()
                session.pop('duplicate_review', None)
                session.pop('duplicate_preview_ids', None)
                session.pop('duplicate_preview_at', None)
                return jsonify({'success': True, 'report_id': report.id})

            video_file = request.files.get('video')

            if not video_file or not video_file.filename:
                return jsonify({
                    'error': 'No video file received',
                }), 400

            original_filename = video_file.filename

            if not allowed_video_file(original_filename):
                return jsonify({
                    'error': 'Invalid video format',
                }), 400

            extension = original_filename.rsplit('.', 1)[1].lower()

            # Verify actual file content, not just its extension.
            if not valid_video_content(video_file, extension):
                return jsonify({
                    'error': 'Uploaded file is not a valid video',
                }), 400

            # Generate collision-resistant filenames.
            unique_id = uuid.uuid4().hex
            filename = f"report_{unique_id}.{extension}"

            os.makedirs(
                app.config['UPLOAD_FOLDER'],
                exist_ok=True,
            )

            video_path = os.path.join(
                app.config['UPLOAD_FOLDER'],
                filename,
            )

            # Save the video before creating its database reference.
            video_file.save(video_path)

            validation_error = validate_video_file(video_path)

            if validation_error:
                try:
                    os.remove(video_path)
                except OSError:
                    pass

                return jsonify({
                    'success': False,
                    'error': validation_error,
                }), 400

            report_id = (
                f"report-{int(datetime.now().timestamp())}-{unique_id}"
            )

            cloudinary_public_id = (
                f"edovoice/reports/{report_id}"
            )

            uploaded_asset = cloudinary_storage.upload_video(
                video_path,
                cloudinary_public_id,
            )
            cloudinary_upload_confirmed = True

            stored_format = uploaded_asset.get("format")

            if (
                not isinstance(stored_format, str)
                or stored_format.lower() not in {
                    "mp4", "mov", "avi", "mkv", "webm"
                }
            ):
                raise RuntimeError(
                    "Cloudinary returned an unsupported video format."
                )

            video_url = (
                f"cloudinary://{cloudinary_public_id}."
                f"{stored_format.lower()}"
            )

            report = Report(
                id=report_id,
                userPhoneNumber=session['user_phone'],
                category=selected_admin_name,
                description=description,
                videoUrl=video_url,
                latitude=latitude,
                longitude=longitude,
                status='Pending',

                # Assign the report directly to the validated MDA Admin.
                mda_user_id=selected_admin.phoneNumber,
                mda_assigned=selected_admin.fullName,

                # A newly submitted report has not been forwarded.
                forwarded_from_user=None,
            )

            db.session.add(report)

            audit = AuditTrail(
                report_id=report.id,
                action='submitted',
                actor_name=session.get('user_name') or session['user_phone'],
                from_name=session.get('user_name') or session['user_phone'],
                to_name=selected_admin_name,
                timestamp=datetime.utcnow(),
            )

            db.session.add(audit)

            # Report and audit record are committed together.
            db.session.commit()

            session.pop('duplicate_review', None)
            session.pop('duplicate_preview_ids', None)
            session.pop('duplicate_preview_at', None)

            # Cloudinary now holds the video; remove the staging copy.
            try:
                if video_path and os.path.isfile(video_path):
                    os.remove(video_path)
            except OSError as cleanup_error:
                print(
                    "Temporary complaint video cleanup failed: "
                    f"{cleanup_error}"
                )

            return jsonify({
                'success': True,
                'report_id': report.id,
            })

        except RequestEntityTooLarge:
            db.session.rollback()

            if cloudinary_upload_confirmed:
                try:
                    cloudinary_storage.delete_video(
                        cloudinary_public_id
                    )
                except Exception as cleanup_error:
                    print(
                        "New Cloudinary report video cleanup failed: "
                        f"{cleanup_error}"
                    )

            if video_path and os.path.isfile(video_path):
                try:
                    os.remove(video_path)
                except OSError:
                    pass

            return jsonify({
                'success': False,
                'error': (
                    'Upload is too large. '
                    'The maximum request size is 100 MB.'
                ),
            }), 413

        except Exception as exc:
            db.session.rollback()

            if cloudinary_upload_confirmed:
                try:
                    cloudinary_storage.delete_video(
                        cloudinary_public_id
                    )
                except Exception as cleanup_error:
                    print(
                        "New Cloudinary report video cleanup failed: "
                        f"{cleanup_error}"
                    )

            # Remove the new upload if the database operation fails.
            if video_path and os.path.isfile(video_path):
                try:
                    os.remove(video_path)
                except OSError as cleanup_error:
                    print(
                        "New report video cleanup failed: "
                        f"{cleanup_error}"
                    )

            print(f"New report submission failed: {exc}")

            return jsonify({
                'success': False,
                'error': 'Report submission failed. Please try again.',
            }), 500

    return render_template(
        'report_form.html',
        admin_users=admin_users,
    )



@app.route('/report/<report_id>')
@login_required
def report_card(report_id):
    report = Report.query.get_or_404(report_id)

    if report.is_deleted:
        _u = get_user(session['user_phone'])
        if not _u or _u.role != 'SuperAdmin':
            abort(404)
    current_user = get_user(session['user_phone'])

    # Enforce report-level access permissions.
    if current_user is None:
        abort(404)

    if current_user.role == 'SuperAdmin':
        allowed = True

    elif current_user.role == 'Admin':
        allowed = (
            (
                report.mda_user_id == current_user.phoneNumber
                or (
                    not report.mda_user_id
                    and report.category == current_user.fullName
                )
            )
            and report.forwarded_from_user != current_user.phoneNumber
        )

    elif current_user.role == 'User':
        allowed = (
            report.userPhoneNumber == current_user.phoneNumber
            and report.forwarded_from_user != current_user.phoneNumber
        )

    else:
        allowed = False

    if not allowed:
        abort(404)

    admin_users = User.query.filter_by(
        role='Admin'
    ).order_by(User.fullName.asc()).all()

    # Load full audit history only after authorization.
    history = AuditTrail.query.filter_by(report_id=report.id) \
        .order_by(AuditTrail.timestamp.asc()).all()

    return render_template(
        'report_card.html',
        report=report,
        current_user=current_user,
        history=history,
        admin_users=admin_users,
    )


# ======================================================
# PROTECTED REPORT VIDEO DELIVERY
# ======================================================

@app.route('/static/uploads/videos/<path:filename>', methods=['GET', 'HEAD'])
def block_public_video_access(filename):
    # Uploaded videos must only be served through the
    # report-authorized endpoint below.
    abort(404)


@app.route(
    '/media/reports/<report_id>/<video_type>',
    methods=['GET', 'HEAD']
)
def protected_report_video(report_id, video_type):
    # Do not redirect unauthenticated visitors to login.
    # Return 404 so the private resource is not disclosed.
    if 'user_phone' not in session:
        abort(404)

    current_user = get_user(session['user_phone'])

    if current_user is None:
        abort(404)

    report = db.session.get(Report, report_id)

    if report is None:
        abort(404)

    # Apply the existing report-level authorization rules.
    if current_user.role == 'SuperAdmin':
        allowed = True

    elif current_user.role == 'Admin':
        allowed = (
            (
                report.mda_user_id == current_user.phoneNumber
                or (
                    not report.mda_user_id
                    and report.category == current_user.fullName
                )
            )
            and report.forwarded_from_user != current_user.phoneNumber
        )

    elif current_user.role == 'User':
        normal_access = (
            report.userPhoneNumber == current_user.phoneNumber
            and report.forwarded_from_user != current_user.phoneNumber
        )

        preview_ids = session.get('duplicate_preview_ids') or []
        preview_time = session.get('duplicate_preview_at')

        preview_access = False

        if video_type == 'evidence' and report.id in preview_ids and preview_time:
            try:
                preview_age = (
                    datetime.utcnow().timestamp() - float(preview_time)
                )
                preview_access = 0 <= preview_age <= 300
            except (TypeError, ValueError):
                preview_access = False

        allowed = normal_access or preview_access

    else:
        allowed = False

    if not allowed:
        abort(404)

    # Select the requested video field.
    if video_type == 'evidence':
        stored_url = report.videoUrl

    elif video_type == 'resolution':
        stored_url = report.resolutionVideoUrl

    else:
        abort(404)

    if not isinstance(stored_url, str) or not stored_url:
        abort(404)

    # --------------------------------------------------
    # LEGACY LOCAL VIDEO DELIVERY
    # --------------------------------------------------

    video_prefix = '/static/uploads/videos/'

    if stored_url.startswith(video_prefix):
        filename = stored_url[len(video_prefix):]

        if (
            not filename
            or filename in ('.', '..')
            or os.path.basename(filename) != filename
            or '/' in filename
            or chr(92) in filename
        ):
            abort(404)

        full_path = os.path.join(
            app.config['UPLOAD_FOLDER'],
            filename
        )

        if not os.path.isfile(full_path):
            abort(404)

        response = send_from_directory(
            app.config['UPLOAD_FOLDER'],
            filename,
            conditional=True,
        )

        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'

        return response

    # --------------------------------------------------
    # PRIVATE CLOUDINARY VIDEO DELIVERY
    # Reference format:
    # cloudinary://edovoice/reports/REPORT_ID.mp4
    # cloudinary://edovoice/resolutions/REPORT_ID.mp4
    # --------------------------------------------------

    cloudinary_prefix = 'cloudinary://'

    if not stored_url.startswith(cloudinary_prefix):
        abort(404)

    asset_reference = stored_url[len(cloudinary_prefix):]

    public_id, separator, video_format = asset_reference.rpartition('.')

    allowed_formats = {
        'mp4',
        'mov',
        'avi',
        'mkv',
        'webm',
    }

    if (
        not separator
        or not public_id
        or video_format.lower() not in allowed_formats
    ):
        abort(404)

    upstream = None

    try:
        upstream = cloudinary_storage.open_video_stream(
            public_id=public_id,
            video_format=video_format.lower(),
            range_header=request.headers.get('Range'),
            method=request.method,
        )

    except ValueError:
        abort(404)

    except Exception as exc:
        print(f"Cloudinary video connection failed: {exc}")
        abort(502)

    upstream_status = upstream.status

    # Forward only the headers needed for browser playback.
    safe_headers = {}

    for header_name in (
        'Content-Type',
        'Content-Length',
        'Content-Range',
        'Accept-Ranges',
    ):
        header_value = upstream.headers.get(header_name)

        if header_value is not None:
            safe_headers[header_name] = header_value

    safe_headers['Cache-Control'] = 'private, no-store'
    safe_headers['X-Content-Type-Options'] = 'nosniff'

    # An unsatisfied Range request must retain HTTP 416
    # and its Content-Range header.
    if upstream_status == 416:
        response = Response(
            status=416,
            headers=safe_headers,
        )

        response.call_on_close(
            lambda: cloudinary_storage.close_video_stream(upstream)
        )

        return response

    # Only successful full or partial video responses are streamed.
    if upstream_status not in (200, 206):
        cloudinary_storage.close_video_stream(upstream)

        if upstream_status in (401, 403, 404):
            abort(404)

        abort(502)

    # HEAD returns headers without a response body.
    if request.method == 'HEAD':
        response = Response(
            status=upstream_status,
            headers=safe_headers,
        )

        response.call_on_close(
            lambda: cloudinary_storage.close_video_stream(upstream)
        )

        return response

    # Stream video in chunks. Do not load the entire video into memory.
    response = Response(
        cloudinary_storage.iter_video_chunks(upstream),
        status=upstream_status,
        headers=safe_headers,
        direct_passthrough=True,
    )

    # Also close the upstream connection if the downstream
    # response is closed before its generator starts or finishes.
    response.call_on_close(
        lambda: cloudinary_storage.close_video_stream(upstream)
    )

    return response



@app.route('/map')
@login_required
def map_view():
    current_user = get_user(session['user_phone'])

    if current_user is None:
        abort(404)

    query = Report.query


    query = query.filter(Report.is_deleted.is_(False))
    if current_user.role == 'SuperAdmin':
        pass

    elif current_user.role == 'Admin':
        query = query.filter(
            or_(
                Report.mda_user_id == current_user.phoneNumber,
                (
                    or_(
                        Report.mda_user_id.is_(None),
                        Report.mda_user_id == '',
                    )
                    & (Report.category == current_user.fullName)
                ),
            ),
            or_(
                Report.forwarded_from_user.is_(None),
                Report.forwarded_from_user != current_user.phoneNumber,
            ),
        )

    elif current_user.role == 'User':
        query = query.filter(
            Report.userPhoneNumber == current_user.phoneNumber,
            or_(
                Report.forwarded_from_user.is_(None),
                Report.forwarded_from_user != current_user.phoneNumber,
            ),
        )

    else:
        abort(404)

    reports = query.all()

    # Only reports with valid GPS coordinates belong on this map.
    # Older reports without coordinates remain available elsewhere.
    mapped_reports = [
        r for r in reports
        if (
            r.latitude is not None
            and r.longitude is not None
            and -90 <= r.latitude <= 90
            and -180 <= r.longitude <= 180
        )
    ]

    if mapped_reports:
        lats = [r.latitude for r in mapped_reports]
        lons = [r.longitude for r in mapped_reports]

        if lats and lons and len(set(lons)) > 1:
            min_lat, max_lat = min(lats) - 0.01, max(lats) + 0.01
            min_lon, max_lon = min(lons) - 0.01, max(lons) + 0.01
        else:
            min_lat, max_lat = 6.5244 - 0.5, 6.5244 + 0.5
            min_lon, max_lon = 5.6254 - 0.5, 5.6254 + 0.5
    else:
        min_lat, max_lat = 6.5244 - 0.5, 6.5244 + 0.5
        min_lon, max_lon = 5.6254 - 0.5, 5.6254 + 0.5

    return render_template(
        'map.html',
        reports=mapped_reports,
        min_lat=min_lat,
        max_lat=max_lat,
        min_lon=min_lon,
        max_lon=max_lon,
    )


@app.route('/api/upload-signature', methods=['POST'])
@login_required
def generate_upload_signature():
    import time as _time
    if not cloudinary_storage.cloudinary_is_configured():
        return jsonify({'success': False, 'error': 'Upload service is not configured.'}), 503
    cloudinary_storage._configure_cloudinary()
    timestamp = int(_time.time())
    unique_id = uuid.uuid4().hex
    report_id = f"report-{timestamp}-{unique_id}"
    public_id = f"edovoice/reports/{report_id}"
    signature = cloudinary.utils.api_sign_request(
        {'timestamp': timestamp, 'public_id': public_id, 'type': 'authenticated'},
        os.environ['CLOUDINARY_API_SECRET'].strip(),
    )
    return jsonify({
        'success': True, 'signature': signature, 'timestamp': timestamp,
        'public_id': public_id, 'report_id': report_id,
        'api_key': os.environ['CLOUDINARY_API_KEY'].strip(),
        'cloud_name': os.environ['CLOUDINARY_CLOUD_NAME'].strip(),
    }), 200

@app.route('/api/reports/<report_id>/forward-mda', methods=['POST'])
@login_required
@role_required('SuperAdmin', 'Admin')
def forward_to_mda(report_id):
    report = Report.query.get_or_404(report_id)
    if report.is_deleted:
        return jsonify({'error': 'Report access denied'}), 404

    current = get_user(session['user_phone'])

    if current is None:
        return jsonify({'error': 'Report access denied: User not found'}), 404

    if current.role == 'SuperAdmin':
        pass
    elif current.role == 'Admin':
        if report.mda_user_id != current.phoneNumber:
            return jsonify({'error': 'Report access denied: You are not the assigned MDA'}), 404
        if report.forwarded_from_user == current.phoneNumber:
            return jsonify({'error': 'Report access denied: You forwarded this report away'}), 404
    else:
        return jsonify({'error': 'Report access denied: Invalid role'}), 404

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            'success': False,
            'error': 'A valid JSON object is required.',
        }), 400

    mda_user_id = data.get('mda_user_id')
    reason = data.get('reason')

    if not isinstance(mda_user_id, str) or not mda_user_id.strip():
        return jsonify({
            'success': False,
            'error': 'Select a receiving MDA Admin.',
        }), 400

    if not isinstance(reason, str):
        return jsonify({
            'success': False,
            'error': 'A transfer reason is required.',
        }), 400

    reason = reason.strip()

    if len(reason) < 10 or len(reason) > 2000:
        return jsonify({
            'success': False,
            'error': 'Transfer reason must contain 10 to 2000 characters.',
        }), 400

    target_user = db.session.get(User, mda_user_id.strip())

    if target_user is None or target_user.role != 'Admin':
        return jsonify({
            'success': False,
            'error': 'The selected receiving account is not an MDA Admin.',
        }), 400

    if report.mda_user_id == target_user.phoneNumber:
        return jsonify({
            'success': False,
            'error': 'This report is already assigned to that MDA Admin.',
        }), 400

    previous_handler_name = report.mda_assigned or report.category
    previous_handler_phone = report.mda_user_id

    # Support older reports whose assignment is represented by category/name.
    if not previous_handler_phone and previous_handler_name:
        previous_handler = User.query.filter_by(
            fullName=previous_handler_name,
            role='Admin',
        ).first()

        if previous_handler:
            previous_handler_phone = previous_handler.phoneNumber

    # The former handler must not retain access after reassignment.
    if current.role == 'Admin':
        report.forwarded_from_user = current.phoneNumber
    elif previous_handler_phone:
        report.forwarded_from_user = previous_handler_phone

    target_name = target_user.fullName

    report.mda_user_id = target_user.phoneNumber
    report.mda_assigned = target_name

    # Reassignment does not change the report's status.
    audit = AuditTrail(
        report_id=report.id,
        action='forwarded',
        actor_name=current.fullName or current.phoneNumber,
        from_name=previous_handler_name or 'Unassigned',
        to_name=target_name,
        to_phone=target_user.phoneNumber,
        details=reason,
        timestamp=datetime.utcnow(),
    )

    db.session.add(audit)

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({
            'success': False,
            'error': 'Report forwarding failed. No changes were saved.',
        }), 500

    return jsonify({
        'success': True,
        'mda': report.mda_assigned,
        'mda_user_id': report.mda_user_id,
        'status': report.status,
    })


@app.route('/users')
@login_required
def users():
    user = get_user(session['user_phone'])

    if user is None or user.role not in ['SuperAdmin', 'Admin']:
        flash('Access denied', 'error')
        return redirect(url_for('dashboard'))

    is_super_admin = user.role == 'SuperAdmin'
    search = request.args.get('search', '').strip()
    query = User.query

    # Admins receive a restricted directory without Super Admin accounts.
    if not is_super_admin:
        query = query.filter(User.role != 'SuperAdmin')

    if search:
        like = f"%{search}%"

        if is_super_admin:
            query = query.filter(
                or_(
                    User.fullName.ilike(like),
                    User.phoneNumber.ilike(like),
                )
            )
        else:
            # Admin search is limited to names, never phone numbers.
            query = query.filter(User.fullName.ilike(like))

    users = query.order_by(User.fullName).all()

    return render_template(
        'users.html',
        users=users,
        search=search,
        current_user=user,
        is_super_admin=is_super_admin,
    )

@app.errorhandler(413)
def handle_request_too_large(error):
    message = (
        'Upload is too large. '
        'The maximum request size is 100 MB.'
    )

    if (
        request.headers.get('Accept') == 'application/json'
        or request.is_json
    ):
        return jsonify({
            'success': False,
            'error': message,
        }), 413

    return message, 413

    return message, 413


@app.errorhandler(404)
@app.errorhandler(500)
def handle_error(error):
    status_code = error.code or 500

    if (
        request.headers.get('Accept') == 'application/json'
        or request.is_json
    ):
        return (
            jsonify({'error': str(error), 'success': False}),
            status_code,
        )

    if status_code == 404:
        return "Page not found.", 404

    return "An internal server error occurred.", 500




# ===== WSGI-COMPATIBLE DATABASE AND AUDIT INITIALIZATION =====
def initialize_database():
    """
    Initialize database tables, apply backward-compatible column
    migrations, and install append-only audit protection.

    Safe for WSGI imports and direct application launches.
    """
    db.create_all()

    dialect = db.engine.dialect.name

    required_columns = {
        "audit_trail": {
            "details": "TEXT",
        },
        "users": {
            "reset_token": "VARCHAR(100)",
            "reset_token_expiry": "TIMESTAMP",
        },
        "reports": {
            "resolutionVideoUrl": "VARCHAR(500)",
            "mda_user_id": "VARCHAR(20)",
            "mda_assigned": "VARCHAR(100)",
            "forwarded_from_user": "VARCHAR(20)",
            "is_deleted": "BOOLEAN NOT NULL DEFAULT FALSE",
            "deleted_at": "TIMESTAMP",
            "deleted_by": "VARCHAR(20)",
        },
    }

    # Add only columns that are missing. Existing records and values
    # are preserved; all definitions are fixed application constants.
    with db.engine.begin() as connection:
        inspector = sqlalchemy_inspect(connection)

        for table_name, columns in required_columns.items():
            if not inspector.has_table(table_name):
                raise RuntimeError(
                    f"Required database table is missing: {table_name}"
                )

            existing_columns = {
                column["name"]
                for column in inspector.get_columns(table_name)
            }

            for column_name, column_type in columns.items():
                if column_name not in existing_columns:
                    statement = (
                        f'ALTER TABLE "{table_name}" '
                        f'ADD COLUMN "{column_name}" {column_type}'
                    )
                    connection.exec_driver_sql(statement)
                    print(
                        f"Added missing column: "
                        f"{table_name}.{column_name}"
                    )

    # Optional production Super Admin bootstrap.
    # Credentials are supplied only through deployment environment variables.
    if IS_PRODUCTION:
        bootstrap_phone = os.environ.get(
            "EDOVOICE_BOOTSTRAP_SUPERADMIN_PHONE", ""
        ).strip()
        bootstrap_name = os.environ.get(
            "EDOVOICE_BOOTSTRAP_SUPERADMIN_NAME", ""
        ).strip()
        bootstrap_password = os.environ.get(
            "EDOVOICE_BOOTSTRAP_SUPERADMIN_PASSWORD", ""
        )

        bootstrap_values = (
            bootstrap_phone,
            bootstrap_name,
            bootstrap_password,
        )

        if any(bootstrap_values):
            if not all(bootstrap_values):
                raise RuntimeError(
                    "Super Admin bootstrap requires PHONE, NAME, "
                    "and PASSWORD."
                )

            if (
                len(bootstrap_phone) != 11
                or not bootstrap_phone.isdigit()
            ):
                raise RuntimeError(
                    "Super Admin bootstrap phone must contain 11 digits."
                )

            if len(bootstrap_password) < 16:
                raise RuntimeError(
                    "Super Admin bootstrap password must be "
                    "at least 16 characters."
                )

            existing_admin = db.session.get(User, bootstrap_phone)

            if existing_admin is None:
                try:
                    bootstrap_admin = User(
                        phoneNumber=bootstrap_phone,
                        fullName=bootstrap_name,
                        password=generate_password_hash(
                            bootstrap_password
                        ),
                        role="SuperAdmin",
                    )
                    db.session.add(bootstrap_admin)
                    db.session.commit()

                    print(
                        "Initial Super Admin account created from "
                        "deployment environment configuration."
                    )
                except Exception:
                    db.session.rollback()
                    raise

            elif existing_admin.role != "SuperAdmin":
                print(
                    "WARNING: Bootstrap phone already belongs to "
                    "a non-SuperAdmin account. No account changes made."
                )

            else:
                print(
                    "Super Admin account already exists. "
                    "Existing password and account details unchanged."
                )

    # Install append-only protection after the audit table is ready.
    with db.engine.begin() as connection:

        if dialect == "sqlite":
            connection.exec_driver_sql("""
                CREATE TRIGGER IF NOT EXISTS
                audit_trail_prevent_update
                BEFORE UPDATE ON audit_trail
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'Audit trail is append-only: UPDATE prohibited'
                    );
                END;
            """)

            connection.exec_driver_sql("""
                CREATE TRIGGER IF NOT EXISTS
                audit_trail_prevent_delete
                BEFORE DELETE ON audit_trail
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'Audit trail is append-only: DELETE prohibited'
                    );
                END;
            """)

        elif dialect == "postgresql":
            connection.exec_driver_sql("""
                CREATE OR REPLACE FUNCTION
                prevent_audit_trail_mutation()
                RETURNS TRIGGER AS $$
                BEGIN
                    RAISE EXCEPTION
                    'Audit trail is append-only: mutation prohibited';
                END;
                $$ LANGUAGE plpgsql;
            """)

            connection.exec_driver_sql("""
                DROP TRIGGER IF EXISTS
                audit_trail_prevent_update ON audit_trail;
            """)

            connection.exec_driver_sql("""
                DROP TRIGGER IF EXISTS
                audit_trail_prevent_delete ON audit_trail;
            """)

            connection.exec_driver_sql("""
                CREATE TRIGGER audit_trail_prevent_update
                BEFORE UPDATE ON audit_trail
                FOR EACH ROW
                EXECUTE FUNCTION prevent_audit_trail_mutation();
            """)

            connection.exec_driver_sql("""
                CREATE TRIGGER audit_trail_prevent_delete
                BEFORE DELETE ON audit_trail
                FOR EACH ROW
                EXECUTE FUNCTION prevent_audit_trail_mutation();
            """)

        else:
            raise RuntimeError(
                f"Unsupported database dialect: {dialect}"
            )

    print(
        "Database schema and append-only audit protection "
        f"initialized for {dialect}."
    )


# Initialize schema and audit protection for WSGI and direct launch.
with app.app_context():
    initialize_database()

# ===== END WSGI-COMPATIBLE INITIALIZATION =====


@app.route('/api/reports/delete-all', methods=['POST'])
@login_required
@role_required('SuperAdmin')
def delete_all_reports():
    try:
        reports = Report.query.filter(Report.is_deleted.is_(False)).all()
        count = len(reports)
        if count == 0:
            return jsonify({'success': True, 'message': 'No reports to delete.', 'count': 0})

        current_user = get_user(session['user_phone'])
        now = datetime.utcnow()

        for report in reports:
            report.is_deleted = True
            report.deleted_at = now
            report.deleted_by = current_user.phoneNumber if current_user else 'System'

            db.session.add(AuditTrail(
                report_id=report.id,
                action='soft_delete',
                actor_name=current_user.fullName if current_user else 'System',
                details='Bulk delete all reports',
                timestamp=now,
            ))

        db.session.commit()
        return jsonify({'success': True, 'message': f'{count} reports deleted.', 'count': count})
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'success': False, 'error': 'Failed to delete reports.'}), 500

# ===== AUDIT AND RESTORE (SuperAdmin only) =====
@app.route('/audit')
@login_required
@role_required('SuperAdmin')
def audit_log():
    from sqlalchemy import desc

    page = request.args.get('page', 1, type=int)
    action_filter = (request.args.get('action') or '').strip()
    report_filter = (request.args.get('report_id') or '').strip()
    show_deleted = request.args.get('deleted') == '1'

    query = AuditTrail.query

    if action_filter:
        query = query.filter(AuditTrail.action == action_filter)

    if report_filter:
        query = query.filter(AuditTrail.report_id == report_filter)

    if show_deleted:
        deleted_ids = {
            r.id for r in Report.query.filter(Report.is_deleted.is_(True)).all()
        }
        if not deleted_ids:
            query = query.filter(AuditTrail.id == -1)  # force empty
        else:
            query = query.filter(AuditTrail.report_id.in_(deleted_ids))

    entries = query.order_by(desc(AuditTrail.timestamp)).paginate(
        page=page, per_page=50, error_out=False
    )

    actions = [
        row[0]
        for row in db.session.query(AuditTrail.action).distinct().all()
    ]
    actions.sort()

    return render_template(
        'audit.html',
        entries=entries,
        actions=actions,
        action_filter=action_filter,
        report_filter=report_filter,
        show_deleted=show_deleted,
    )


@app.route('/api/reports/<report_id>/restore', methods=['POST'])
@login_required
@role_required('SuperAdmin')
def restore_report(report_id):
    try:
        report = db.session.get(Report, report_id)

        if not report:
            return jsonify({'success': False, 'error': 'Report not found'}), 404

        if not report.is_deleted:
            return jsonify({
                'success': True,
                'message': 'Report is not deleted',
                'restored': False,
            }), 200

        current_user = get_user(session['user_phone'])

        report.is_deleted = False
        report.deleted_at = None
        report.deleted_by = None

        db.session.add(AuditTrail(
            report_id=report.id,
            action='restored',
            actor_name=(current_user.fullName if current_user else 'Unknown'),
            timestamp=datetime.utcnow(),
        ))

        db.session.commit()

        return jsonify({
            'success': True,
            'message': 'Report restored',
            'restored': True,
        }), 200

    except Exception:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({
            'success': False,
            'error': 'Unable to restore report',
        }), 500
# ===== END AUDIT AND RESTORE =====

if __name__ == '__main__':
    with app.app_context():
        db.create_all()

        print(f"Database type: {db.engine.dialect.name}")
        print(f"ðŸ“ Upload folder: {app.config['UPLOAD_FOLDER']}")



    print('=' * 50)
    print('ðŸš€ EdoVoice Server Ready!')
    print('=' * 50)
    print(f'ðŸ“ Web: http://127.0.0.1:5000')
    print(f'ðŸ” Password reset: http://127.0.0.1:5000/forgot-password')
    print('=' * 50)

    # Production deployments must use a production WSGI server.
    if IS_PRODUCTION:
        raise RuntimeError(
            "Do not launch EdoVoice with app.py in production. "
            "Use a production WSGI server."
        )

    if getattr(sys, "frozen", False):
        app.run(debug=False, host="127.0.0.1", port=5000)
    else:
        app.run(
            debug=app.config["DEBUG"],
            host="127.0.0.1",
            port=5000,
        )
