"""Self-tests for the trial/confirm safety rules.

These tests run the real Flask app with a real SQLite file and real local HTTP
upstreams; nothing about the forwarding path is mocked.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest

from gateway.app import create_app
from gateway.config_store import ConfigStore
from gateway.trial import BUSINESS_KEY, MANAGEMENT_KEY
from tests.helpers import MockServer, RawFaultyServer


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def upstreams():
    normal = MockServer("normal").__enter__()
    alt = MockServer("alt").__enter__()
    fail = MockServer("fail").__enter__()
    slow = MockServer("slow", delay=2.0).__enter__()
    unreachable_port = free_port()
    try:
        yield {
            "normal": normal.url,
            "alt": alt.url,
            "fail": fail.url,
            "slow": slow.url,
            "unreachable": f"http://127.0.0.1:{unreachable_port}",
        }
    finally:
        normal.__exit__(None, None, None)
        alt.__exit__(None, None, None)
        fail.__exit__(None, None, None)
        slow.__exit__(None, None, None)


@pytest.fixture()
def app(tmp_path, upstreams):
    application = create_app(
        {
            "TESTING": True,
            "DATABASE_PATH": str(tmp_path / "gateway.db"),
            "DEFAULT_MANAGEMENT_TARGET": upstreams["normal"],
            "DEFAULT_BUSINESS_TARGET": upstreams["normal"],
            "DEADLINE_MIN_SECONDS": 0.5,
            "DEADLINE_MAX_SECONDS": 60.0,
            "PROBE_TIMEOUT_SECONDS": 3.0,
            "FORWARD_TIMEOUT_SECONDS": 5.0,
            "ENFORCE_SINGLE_INSTANCE": False,
        }
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def store(app):
    return app.extensions["config_store"]


def start_trial(client, target, deadline=5.0):
    response = client.post(
        "/api/trials", json={"target": target, "deadline_seconds": deadline}
    )
    assert response.status_code == 201, response.get_json()
    return response.get_json()["status"]["trial"]


def probe(client, trial_id, path="/"):
    return client.get(f"/mgmt-trial/{trial_id}/probe?path={path}")


# --------------------------------------------------------------- happy path


def test_confirmed_target_is_saved_and_used(client, store, upstreams):
    trial = start_trial(client, upstreams["alt"])
    assert client.get("/api/status").get_json()["status"]["active"] is True
    # Candidate is effective for ingress but not yet persisted.
    assert store.get(MANAGEMENT_KEY) == upstreams["normal"]

    result = probe(client, trial["id"], "/health")
    body = result.get_json()
    assert body["probe"]["ok"] is True
    assert body["probe"]["counts_for_confirmation"] is True
    assert body["probe"]["url"] == upstreams["alt"] + "/health"

    confirm = client.post(f"/api/trials/{trial['id']}/confirm")
    assert confirm.status_code == 200, confirm.get_json()
    assert store.get(MANAGEMENT_KEY) == upstreams["alt"]
    status = client.get("/api/status").get_json()["status"]
    assert status["active"] is False
    assert status["effective_management_target"] == upstreams["alt"]


def test_probe_requires_active_trial(client, upstreams):
    response = probe(client, "deadbeef", "/")
    assert response.status_code == 409


def test_probe_rejects_absolute_url(client, upstreams):
    trial = start_trial(client, upstreams["normal"])
    response = client.get(
        f"/mgmt-trial/{trial['id']}/probe",
        query_string={"path": "http://evil.invalid/"},
    )
    assert response.status_code == 400


def test_single_trial_at_a_time(client, upstreams):
    start_trial(client, upstreams["normal"])
    response = client.post(
        "/api/trials",
        json={"target": upstreams["fail"], "deadline_seconds": 10},
    )
    assert response.status_code == 409
    assert "一笔试改" in response.get_json()["error"]


def test_cannot_confirm_without_probe(client, upstreams):
    trial = start_trial(client, upstreams["normal"])
    response = client.post(f"/api/trials/{trial['id']}/confirm")
    assert response.status_code == 409
    assert "探测" in response.get_json()["error"]


def test_failed_probe_cannot_be_confirmed(client, upstreams):
    trial = start_trial(client, upstreams["unreachable"], deadline=30)
    result = probe(client, trial["id"])
    body = result.get_json()
    assert body["probe"]["ok"] is False
    assert body["probe"]["counts_for_confirmation"] is False
    assert body["status"]["trial"]["can_confirm"] is False
    response = client.post(f"/api/trials/{trial['id']}/confirm")
    assert response.status_code == 409


def test_http_error_answer_is_not_successful(client, upstreams):
    trial = start_trial(client, upstreams["fail"])
    body = probe(client, trial["id"]).get_json()
    assert body["probe"]["status"] == 500
    assert body["probe"]["ok"] is False
    assert body["probe"]["counts_for_confirmation"] is False


# --------------------------------------------------------------- time limits


def test_expired_trial_falls_back_and_cannot_confirm(client, store, upstreams):
    trial = start_trial(client, upstreams["fail"], deadline=0.5)
    time.sleep(0.8)
    status = client.get("/api/status").get_json()["status"]
    assert status["active"] is False
    assert status["effective_management_target"] == upstreams["normal"]
    assert store.get(MANAGEMENT_KEY) == upstreams["normal"]
    response = client.post(f"/api/trials/{trial['id']}/confirm")
    assert response.status_code == 409


def test_late_probe_result_is_discarded(client, store, upstreams):
    # The slow upstream takes 2 s while the trial only allows 1 s.
    trial = start_trial(client, upstreams["slow"], deadline=1.0)
    started = time.monotonic()
    body = probe(client, trial["id"]).get_json()
    elapsed = time.monotonic() - started
    assert elapsed >= 2.0
    assert body["probe"]["ok"] is True
    assert body["probe"]["counts_for_confirmation"] is False
    assert body["status"]["active"] is False
    assert store.get(MANAGEMENT_KEY) == upstreams["normal"]
    response = client.post(f"/api/trials/{trial['id']}/confirm")
    assert response.status_code == 409


def test_entry_restored_after_restart(app, upstreams):
    store = app.extensions["config_store"]
    client = app.test_client()
    trial = start_trial(client, upstreams["alt"])
    probe(client, trial["id"])
    client.post(f"/api/trials/{trial['id']}/confirm")
    assert store.get(MANAGEMENT_KEY) == upstreams["alt"]

    # A second fresh app over the same database is what a restart looks like.
    restarted = create_app(
        {
            "TESTING": True,
            "DATABASE_PATH": store.database_path,
            "DEFAULT_MANAGEMENT_TARGET": upstreams["normal"],
            "DEFAULT_BUSINESS_TARGET": upstreams["normal"],
            "ENFORCE_SINGLE_INSTANCE": False,
        }
    )
    status = restarted.test_client().get("/api/status").get_json()["status"]
    assert status["active"] is False
    assert status["management_target"] == upstreams["alt"]


def test_restart_during_trial_restores_saved_target(app, upstreams):
    store = app.extensions["config_store"]
    client = app.test_client()
    # Confirm a first change so "saved" is not the seed value.
    first = start_trial(client, upstreams["alt"])
    probe(client, first["id"])
    client.post(f"/api/trials/{first['id']}/confirm")

    # Open an unconfirmed trial, then simulate a restart.
    start_trial(client, upstreams["normal"], deadline=60)
    restarted = create_app(
        {
            "TESTING": True,
            "DATABASE_PATH": store.database_path,
            "DEFAULT_MANAGEMENT_TARGET": upstreams["normal"],
            "DEFAULT_BUSINESS_TARGET": upstreams["normal"],
            "ENFORCE_SINGLE_INSTANCE": False,
        }
    )
    status = restarted.test_client().get("/api/status").get_json()["status"]
    assert status["active"] is False
    assert status["effective_management_target"] == upstreams["alt"]


def test_late_probe_cannot_authorize_next_trial(client, upstreams):
    """A slow probe from trial A must not count for trial B.

    The probe request is issued against trial A, trial A is then cancelled and
    trial B is opened while the request is still in flight.  When the result
    arrives it must be discarded.
    """

    trial_a = start_trial(client, upstreams["slow"], deadline=30)
    results: dict[bytes, object] = {}

    def run_probe():
        results["a"] = probe(client, trial_a["id"]).get_json()

    thread = threading.Thread(target=run_probe)
    thread.start()
    time.sleep(0.4)  # request is now in flight against the slow upstream
    cancel = client.post(f"/api/trials/{trial_a['id']}/cancel")
    assert cancel.status_code == 200
    trial_b = start_trial(client, upstreams["normal"], deadline=30)
    thread.join(timeout=10)
    assert not thread.is_alive()

    probe_a = results["a"]["probe"]
    assert probe_a["ok"] is True
    assert probe_a["counts_for_confirmation"] is False
    assert results["a"]["status"]["active"] is True

    status = client.get("/api/status").get_json()["status"]
    assert status["trial"]["id"] == trial_b["id"]
    assert status["trial"]["can_confirm"] is False
    response = client.post(f"/api/trials/{trial_b['id']}/confirm")
    assert response.status_code == 409


# ------------------------------------------------------------------ business


def test_business_change_survives_management_rollback(client, store, upstreams):
    trial = start_trial(client, upstreams["fail"], deadline=30)
    update = client.post(
        "/api/config/business", json={"target": upstreams["slow"]}
    )
    assert update.status_code == 200
    assert update.get_json()["result"]["during_trial"] is True
    assert store.get(BUSINESS_KEY) == upstreams["slow"]

    client.post(f"/api/trials/{trial['id']}/cancel")
    assert store.get(MANAGEMENT_KEY) == upstreams["normal"]
    assert store.get(BUSINESS_KEY) == upstreams["slow"]


def test_business_change_survives_expiry(client, store, upstreams):
    start_trial(client, upstreams["fail"], deadline=0.5)
    client.post("/api/config/business", json={"target": upstreams["slow"]})
    time.sleep(0.8)
    status = client.get("/api/status").get_json()["status"]
    assert status["active"] is False
    assert store.get(BUSINESS_KEY) == upstreams["slow"]
    assert store.get(MANAGEMENT_KEY) == upstreams["normal"]


# ------------------------------------------------------------------ gateway


def test_management_gateway_follows_trial_then_saved_target(
    client, store, upstreams
):
    direct = client.get("/mgmt/ping")
    assert direct.headers["X-Gateway-Route"] == "management"
    assert direct.get_json()["mock"] == "normal"

    trial = start_trial(client, upstreams["alt"], deadline=30)
    during = client.get("/mgmt/ping")
    assert during.headers["X-Gateway-Route"] == "management-trial"
    assert during.headers["X-Gateway-Trial"] == trial["id"]
    assert during.get_json()["mock"] == "alt"

    probe(client, trial["id"])
    client.post(f"/api/trials/{trial['id']}/confirm")
    after = client.get("/mgmt/ping")
    assert after.headers["X-Gateway-Route"] == "management"
    assert after.get_json()["mock"] == "alt"


def test_business_gateway_uses_business_target(client, upstreams):
    client.post("/api/config/business", json={"target": upstreams["fail"]})
    response = client.get("/app/ping")
    assert response.get_json()["mock"] == "fail"
    assert response.headers["X-Gateway-Route"] == "business"

    # A management trial does not move the business route.
    start_trial(client, upstreams["slow"], deadline=30)
    assert client.get("/app/ping").get_json()["mock"] == "fail"


def test_gateway_reports_unreachable_upstream(client, upstreams):
    client.post("/api/config/business", json={"target": upstreams["unreachable"]})
    response = client.get("/app/ping")
    assert response.status_code == 502
    assert response.get_json()["error"] == "upstream_unreachable"


# --------------------------------------------------- upstream body integrity


def _point_business_at(client, target: str) -> None:
    saved = client.post("/api/config/business", json={"target": target})
    assert saved.status_code == 200, saved.get_json()


def test_app_forwards_complete_answer_including_error_status(client, upstreams):
    # A complete 4xx answer keeps its real status and full body.
    with RawFaultyServer("complete-404") as faulty:
        _point_business_at(client, faulty.url)
        response = client.get("/app/missing")
        assert response.status_code == 404
        assert response.data == b'{"detail":"full 404 body"}'
        assert response.headers["X-Gateway-Route"] == "business"

    # A complete 5xx answer is relayed as-is too.
    _point_business_at(client, upstreams["fail"])
    response = client.get("/app/ping")
    assert response.status_code == 500
    assert response.get_json()["mock"] == "fail"


def test_app_truncated_content_length_becomes_502(client):
    with RawFaultyServer("truncated") as faulty:
        _point_business_at(client, faulty.url)
        response = client.get("/app/truncated")
    assert response.status_code == 502
    assert response.get_json()["error"] == "upstream_unreachable"
    # The half-sent payload (20 x-bytes) must never be forwarded as an answer.
    assert b"xxxxxxxxxxxxxxxxxxxx" not in response.data


def test_app_half_sent_404_becomes_502_not_empty_404(client):
    with RawFaultyServer("truncated-404") as faulty:
        _point_business_at(client, faulty.url)
        response = client.get("/app/truncated-404")
    assert response.status_code == 502
    body = response.get_json()
    assert body["error"] == "upstream_unreachable"
    assert "协议错误" in body["detail"]


def test_app_chunked_response_without_terminator_becomes_502(client):
    with RawFaultyServer("chunked-cut") as faulty:
        _point_business_at(client, faulty.url)
        response = client.get("/app/chunked-cut")
    assert response.status_code == 502
    body = response.get_json()
    assert body["error"] == "upstream_unreachable"
    assert b"hello" not in response.data


def test_app_slow_drip_hits_overall_body_deadline(client):
    # Data keeps arriving (one byte every 0.2 s) so a per-read timeout would
    # never fire; the overall body deadline must still end the request at the
    # configured FORWARD_TIMEOUT_SECONDS.
    with RawFaultyServer("slow-drip", drip_interval=0.2) as faulty:
        _point_business_at(client, faulty.url)
        started = time.monotonic()
        response = client.get("/app/slow-drip")
        elapsed = time.monotonic() - started
    assert response.status_code == 502
    body = response.get_json()
    assert body["error"] == "upstream_unreachable"
    assert "超时" in body["detail"]
    # Must give up at the ~5 s forward timeout, not after the full 6 s drip.
    assert elapsed < 5.8, elapsed


def test_app_complete_body_before_deadline_is_forwarded_intact(client):
    # A body delivered in several chunks but fully within the timeout is fine.
    with MockServer("normal") as normal:
        _point_business_at(client, normal.url)
        response = client.get("/app/ping")
    assert response.status_code == 200
    assert response.get_json()["mock"] == "normal"


def test_management_route_also_enforces_body_integrity(client, upstreams):
    # The fix lives in the shared forwarding helper, so /mgmt gets it too.
    with RawFaultyServer("truncated") as faulty:
        trial = start_trial(client, faulty.url, deadline=30)
        response = client.get("/mgmt/truncated")
        assert response.status_code == 502
        client.post(f"/api/trials/{trial['id']}/cancel")


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize(
    "target",
    [
        "",
        "mock-normal:8080",
        "ftp://example.com",
        "http://",
        "http://user:pass@example.com",
        "http://example.com/#frag",
        "http://example.com/a b",
    ],
)
def test_invalid_targets_rejected(client, target):
    response = client.post(
        "/api/trials", json={"target": target, "deadline_seconds": 10}
    )
    assert response.status_code == 400


@pytest.mark.parametrize("deadline", [0, -1, 0.1, 99999, "abc", None, True])
def test_invalid_deadlines_rejected(client, upstreams, deadline):
    response = client.post(
        "/api/trials",
        json={"target": upstreams["normal"], "deadline_seconds": deadline},
    )
    assert response.status_code == 400


def test_audit_history_records_trial_lifecycle(client, upstreams):
    trial = start_trial(client, upstreams["alt"])
    probe(client, trial["id"])
    client.post(f"/api/trials/{trial['id']}/confirm")
    events = [row["event"] for row in client.get("/api/history").get_json()["history"]]
    for expected in ("trial_started", "trial_probe_success", "trial_confirmed"):
        assert expected in events


def test_seed_does_not_overwrite_confirmed_values(tmp_path, upstreams):
    path = tmp_path / "seed.db"
    store = ConfigStore(path)
    store.seed_defaults({MANAGEMENT_KEY: upstreams["normal"], BUSINESS_KEY: upstreams["normal"]})
    store.set(MANAGEMENT_KEY, upstreams["fail"], event="trial_confirmed")
    store.seed_defaults({MANAGEMENT_KEY: upstreams["normal"], BUSINESS_KEY: upstreams["normal"]})
    assert ConfigStore(path).get(MANAGEMENT_KEY) == upstreams["fail"]


# ------------------------------------------------------------- single process


def test_second_process_on_same_database_is_refused(tmp_path, upstreams):
    from gateway.instance_lock import SingleInstanceError, acquire_instance_lock

    database = str(tmp_path / "locked.db")
    acquire_instance_lock(database)
    with pytest.raises(SingleInstanceError):
        acquire_instance_lock(database)


def test_single_instance_can_be_disabled_for_tests(app, store, upstreams):
    assert app.config["ENFORCE_SINGLE_INSTANCE"] is False


def test_encoded_and_unicode_paths_are_forwarded(client, upstreams):
    response = client.get("/mgmt/a%20b/%E4%B8%AD?q=%E4%B8%AD&x=1")
    assert response.status_code == 200
    forwarded = response.get_json()
    assert forwarded["path"] == "/a%20b/%E4%B8%AD?q=%E4%B8%AD&x=1"


def test_probe_exception_does_not_wedge_the_trial(client, upstreams, monkeypatch):
    """If the HTTP layer raises unexpectedly, the in-flight flag must clear."""

    import gateway.trial as trial_module

    trial = start_trial(client, upstreams["normal"])

    def boom(*args, **kwargs):
        raise RuntimeError("simulated transport failure")

    monkeypatch.setattr(trial_module, "request_upstream", boom)
    # TESTING=True makes Flask re-raise instead of returning a 500 page.
    with pytest.raises(RuntimeError, match="simulated transport failure"):
        client.get(f"/mgmt-trial/{trial['id']}/probe?path=/")

    monkeypatch.undo()
    status = client.get("/api/status").get_json()["status"]
    assert status["trial"]["probe_inflight"] is False
    # A fresh probe can still succeed and authorize the confirmation.
    assert probe(client, trial["id"]).get_json()["probe"]["counts_for_confirmation"]
    assert client.post(f"/api/trials/{trial['id']}/confirm").status_code == 200
