"""Flask application: local operator panel, HTTP gateway and trial API."""

from __future__ import annotations

import json
import os
from typing import Any

from flask import Flask, Response, jsonify, render_template, request

from .config_store import ConfigStore
from .forwarding import (
    HOP_BY_HOP_HEADERS,
    build_upstream_url,
    request_headers_for_forwarding,
    request_upstream,
)
from .instance_lock import acquire_instance_lock
from .trial import (
    BUSINESS_KEY,
    MANAGEMENT_KEY,
    TrialError,
    TrialManager,
)
from .validation import (
    ValidationError,
    validate_deadline_seconds,
    validate_probe_path,
    validate_target_url,
)

DEFAULT_PRESETS = [
    {
        "name": "正常目标",
        "url": "http://mock-normal:8080",
        "expect": "快速返回 200，可立即确认",
    },
    {
        "name": "慢响应目标",
        "url": "http://mock-slow:8080",
        "expect": "约 5 秒后返回，用于观察超时",
    },
    {
        "name": "不可达目标",
        "url": "http://mock-unreachable:8080",
        "expect": "连接被拒绝，探测失败",
    },
]

ALL_PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _parse_presets(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = DEFAULT_PRESETS
    if not isinstance(raw, list):
        raw = DEFAULT_PRESETS
    presets: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            url = validate_target_url(item.get("url"))
        except ValidationError:
            continue
        presets.append(
            {
                "name": str(item.get("name") or url),
                "url": url,
                "expect": str(item.get("expect") or ""),
            }
        )
    return presets or list(DEFAULT_PRESETS)


def create_app(config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config.from_mapping(
        DATABASE_PATH=os.environ.get("GATEWAY_DB", "/data/gateway.db"),
        DEFAULT_MANAGEMENT_TARGET=os.environ.get(
            "DEFAULT_MANAGEMENT_TARGET", "http://mock-normal:8080"
        ),
        DEFAULT_BUSINESS_TARGET=os.environ.get(
            "DEFAULT_BUSINESS_TARGET", "http://mock-normal:8080"
        ),
        PRESET_TARGETS=os.environ.get("PRESET_TARGETS", DEFAULT_PRESETS),
        DEADLINE_MIN_SECONDS=_float_env("DEADLINE_MIN_SECONDS", 5.0),
        DEADLINE_MAX_SECONDS=_float_env("DEADLINE_MAX_SECONDS", 300.0),
        PROBE_TIMEOUT_SECONDS=_float_env("PROBE_TIMEOUT_SECONDS", 10.0),
        FORWARD_TIMEOUT_SECONDS=_float_env("FORWARD_TIMEOUT_SECONDS", 20.0),
        JSON_AS_ASCII=False,
        ENFORCE_SINGLE_INSTANCE=True,
    )
    if config:
        app.config.update(config)
    # Keep API output human-readable for curl-based checks.  (Flask 3 ignores
    # the legacy JSON_AS_ASCII config key.)
    app.json.ensure_ascii = False

    management_default = validate_target_url(
        app.config["DEFAULT_MANAGEMENT_TARGET"]
    )
    business_default = validate_target_url(app.config["DEFAULT_BUSINESS_TARGET"])

    # One process only: the trial state machine lives in memory.  Tests can
    # disable this so several app objects may share a temp directory.
    if app.config.get("ENFORCE_SINGLE_INSTANCE", True):
        acquire_instance_lock(app.config["DATABASE_PATH"])

    store = ConfigStore(app.config["DATABASE_PATH"])
    store.seed_defaults(
        {
            MANAGEMENT_KEY: management_default,
            BUSINESS_KEY: business_default,
        }
    )
    manager = TrialManager(
        store,
        deadline_min_seconds=float(app.config["DEADLINE_MIN_SECONDS"]),
        deadline_max_seconds=float(app.config["DEADLINE_MAX_SECONDS"]),
        probe_timeout_seconds=float(app.config["PROBE_TIMEOUT_SECONDS"]),
    )
    presets = _parse_presets(app.config["PRESET_TARGETS"])
    app.extensions["config_store"] = store
    app.extensions["trial_manager"] = manager
    app.extensions["presets"] = presets

    # ------------------------------------------------------------ error shape

    @app.errorhandler(ValidationError)
    def _handle_validation_error(error: ValidationError):
        return (
            jsonify({"error": str(error), "code": "validation_error"}),
            400,
        )

    @app.errorhandler(TrialError)
    def _handle_trial_error(error: TrialError):
        return (
            jsonify({"error": error.message, "code": error.code}),
            error.http_status,
        )

    # ------------------------------------------------------------- panel / API

    @app.get("/")
    def panel():
        return render_template("panel.html")

    @app.get("/api/health")
    def health():
        store.get(MANAGEMENT_KEY)
        return jsonify({"ok": True})

    @app.get("/api/status")
    def status():
        return jsonify(
            {
                "status": manager.status(),
                "config": manager.config_snapshot(),
                "presets": presets,
                "limits": {
                    "deadline_min_seconds": manager.deadline_min_seconds,
                    "deadline_max_seconds": manager.deadline_max_seconds,
                    "probe_timeout_seconds": manager.probe_timeout_seconds,
                },
            }
        )

    @app.get("/api/history")
    def history():
        try:
            limit = int(request.args.get("limit", "20"))
        except ValueError:
            limit = 20
        return jsonify({"history": store.history(limit)})

    @app.post("/api/trials")
    def start_trial():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValidationError("请求体必须是 JSON 对象")
        target = validate_target_url(payload.get("target"))
        deadline = validate_deadline_seconds(
            payload.get("deadline_seconds"),
            minimum=manager.deadline_min_seconds,
            maximum=manager.deadline_max_seconds,
        )
        manager.start_trial(target, deadline)
        return jsonify({"status": manager.status()}), 201

    @app.post("/api/trials/<trial_id>/confirm")
    def confirm_trial(trial_id: str):
        manager.confirm(trial_id)
        return jsonify({"status": manager.status()})

    @app.post("/api/trials/<trial_id>/cancel")
    def cancel_trial(trial_id: str):
        manager.cancel(trial_id)
        return jsonify({"status": manager.status()})

    @app.post("/api/config/business")
    def update_business():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValidationError("请求体必须是 JSON 对象")
        target = validate_target_url(payload.get("target"))
        result = manager.set_business_target(target)
        return jsonify({"result": result, "status": manager.status()})

    # The only probe route that counts: it is bound to one live trial id and
    # forwards through this gateway to that trial's candidate.  A direct call
    # to the candidate or a stale trial id can never authorize a confirmation.
    @app.get("/mgmt-trial/<trial_id>/probe")
    def trial_probe(trial_id: str):
        path = validate_probe_path(request.args.get("path"))
        record = manager.probe(trial_id, path)
        return jsonify(
            {
                "probe": record,
                "status": manager.status(),
            }
        )

    # ---------------------------------------------------------- HTTP gateway

    def _proxy(target: str, path: str, *, route: str, trial_id: str | None):
        query = request.query_string.decode("latin-1")
        url = build_upstream_url(target, path, query)
        body = request.get_data() if request.method not in ("GET", "HEAD") else None
        upstream = request_upstream(
            url,
            method=request.method,
            headers=request_headers_for_forwarding(request.headers),
            body=body or None,
            timeout=float(app.config["FORWARD_TIMEOUT_SECONDS"]),
        )
        if upstream.error:
            return (
                jsonify(
                    {
                        "error": "upstream_unreachable",
                        "target": target,
                        "url": url,
                        "detail": upstream.error,
                    }
                ),
                502,
            )
        headers: list[tuple[str, str]] = []
        for key, value in upstream.headers:
            if key.lower() in HOP_BY_HOP_HEADERS or key.lower() in {
                "content-length",
            }:
                continue
            headers.append((key, value))
        headers.append(("X-Gateway-Target", target))
        headers.append(("X-Gateway-Route", route))
        if trial_id:
            headers.append(("X-Gateway-Trial", trial_id))
        return Response(
            upstream.body,
            status=upstream.status or 502,
            headers=headers,
        )

    @app.route("/mgmt/", defaults={"path": ""}, methods=ALL_PROXY_METHODS)
    @app.route("/mgmt/<path:path>", methods=ALL_PROXY_METHODS)
    def management_proxy(path: str):
        target, trial_id = manager.management_route()
        return _proxy(
            target,
            path,
            route="management-trial" if trial_id else "management",
            trial_id=trial_id,
        )

    @app.route("/app/", defaults={"path": ""}, methods=ALL_PROXY_METHODS)
    @app.route("/app/<path:path>", methods=ALL_PROXY_METHODS)
    def business_proxy(path: str):
        target = manager.business_target()
        return _proxy(target, path, route="business", trial_id=None)

    return app


if __name__ == "__main__":
    create_app().run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        threaded=True,
    )
