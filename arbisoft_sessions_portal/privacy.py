"""Keep user data out of exception emails, application logs and telemetry."""

import logging
import re
import traceback

from django.views.debug import ExceptionReporter, SafeExceptionReporterFilter


class SafeLog(logging.Filter):
    def filter(self, record):
        if record.name.startswith(("django.", "gunicorn.")) or hasattr(record, "request"):
            record.msg = "HTTP request status=%s"
            record.args = (getattr(record, "status_code", "unknown"),)
        elif record.name == "asp_api":
            # Only event categories and non-sensitive numeric/UUID identifiers belong in logs.
            template = str(record.msg)
            generated_part = re.fullmatch(
                r"upload_orphan_remove_failed file=[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}[.]part",
                record.getMessage(),
            )
            if not generated_part and any(
                word in template.lower()
                for word in (
                    "file=",
                    "source=",
                    "target=",
                    "output=",
                    "stderr=",
                    "name=",
                    "?",
                    "authorization",
                    "password",
                    "secret",
                    "token",
                    "search",
                    "credential",
                )
            ):
                record.msg = "Media or authentication operation"
                record.args = ()
        if record.name == "asp_api" and record.levelno >= logging.ERROR and record.exc_info:
            frames = traceback.walk_tb(record.exc_info[2])
            record.safe_frames = "\n".join(
                f"  {frame.f_globals.get('__name__', '?')}.{frame.f_code.co_name}:{line}"
                for frame, line in frames
            )
        record.exc_info = record.stack_info = None
        record.exc_text = getattr(record, "safe_frames", None)
        record.__dict__.pop("request", None)
        return True


class PrivateReporterFilter(SafeExceptionReporterFilter):
    def get_post_parameters(self, request):
        return {}

    def get_traceback_frame_variables(self, request, tb_frame):
        return []

    def get_safe_request_meta(self, request):
        return {}


class PrivateReporter(ExceptionReporter):
    def get_traceback_text(self):
        return "Request failed. See sanitized server logs."

    def get_traceback_html(self):
        return "<p>Request failed. See sanitized server logs.</p>"


def before_send(event, hint=None):
    """Rebuild from an allowlist. Frame locals, exception text and request data can all contain grants."""
    clean = {
        key: event[key]
        for key in (
            "event_id",
            "timestamp",
            "level",
            "platform",
            "environment",
            "release",
            "type",
            "start_timestamp",
        )
        if key in event
    }
    if event.get("type") == "transaction":
        clean["transaction"] = "HTTP request"
        trace = event.get("contexts", {}).get("trace", {})
        clean["contexts"] = {
            "trace": {key: trace[key] for key in ("trace_id", "span_id", "op", "status") if key in trace}
        }
        clean["spans"] = []
    else:
        clean["message"] = "Backend error"
        values = []
        for error in event.get("exception", {}).get("values", []):
            frames = error.get("stacktrace", {}).get("frames", [])
            values.append(
                {
                    "type": error.get("type", "Error"),
                    "stacktrace": {
                        "frames": [
                            {key: frame[key] for key in ("module", "function", "lineno", "in_app") if key in frame}
                            for frame in frames
                        ]
                    },
                }
            )
        if values:
            clean["exception"] = {"values": values}
    return clean


def before_breadcrumb(crumb, hint):
    return None
