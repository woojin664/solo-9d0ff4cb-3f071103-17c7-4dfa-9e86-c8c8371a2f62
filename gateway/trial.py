"""The single in-memory trial/confirm state machine.

Safety rules implemented here:

* At most one trial may be open at a time.
* Starting a trial makes the management ingress route to the candidate target,
  but the candidate is never written to SQLite until confirmation.
* A confirmation needs a *successful* probe that was started and finished for
  this exact trial and before its deadline.  A late probe result is discarded
  even if a newer trial is open by then.
* Expiry, cancellation, or a process restart drops the in-memory trial, so the
  management ingress falls back to the last confirmed target in SQLite.
* Business-target updates go straight to SQLite and are never part of the
  management trial snapshot, so a management rollback cannot undo them.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass

from .config_store import ConfigStore
from .forwarding import build_upstream_url, request_upstream

logger = logging.getLogger(__name__)

MANAGEMENT_KEY = "management_target"
BUSINESS_KEY = "business_target"


class TrialError(Exception):
    """Base class for conflicts that should be shown to the operator."""

    http_status = 409
    code = "trial_conflict"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class TrialConflict(TrialError):
    http_status = 409
    code = "trial_conflict"


class ConfirmationRejected(TrialError):
    http_status = 409
    code = "confirmation_rejected"


class ProbeRejected(TrialError):
    http_status = 409
    code = "probe_rejected"


@dataclass
class ProbeRecord:
    trial_id: str
    sequence: int
    path: str
    url: str
    status: int | None
    ok: bool
    latency_ms: float
    error: str | None
    counts_for_confirmation: bool
    reason: str | None
    body_preview: str
    started_at: float
    finished_at: float
    started_mono: float
    finished_mono: float

    def public(self) -> dict:
        return {
            "trial_id": self.trial_id,
            "sequence": self.sequence,
            "path": self.path,
            "url": self.url,
            "status": self.status,
            "ok": self.ok,
            "latency_ms": round(self.latency_ms, 1),
            "error": self.error,
            "counts_for_confirmation": self.counts_for_confirmation,
            "reason": self.reason,
            "body_preview": self.body_preview,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass
class Trial:
    id: str
    candidate: str
    old_target: str
    deadline_seconds: float
    started_wall: float
    expires_wall: float
    started_mono: float
    expires_mono: float
    probe_count: int = 0
    probe_inflight_token: str | None = None
    last_probe: ProbeRecord | None = None

    @property
    def probe_inflight(self) -> bool:
        return self.probe_inflight_token is not None


class TrialManager:
    def __init__(
        self,
        store: ConfigStore,
        *,
        deadline_min_seconds: float,
        deadline_max_seconds: float,
        probe_timeout_seconds: float,
    ) -> None:
        self.store = store
        self.deadline_min_seconds = deadline_min_seconds
        self.deadline_max_seconds = deadline_max_seconds
        self.probe_timeout_seconds = probe_timeout_seconds
        self._lock = threading.RLock()
        self._trial: Trial | None = None
        self._last_summary: dict | None = None
        # A marker left in SQLite means the previous process stopped before
        # the trial was confirmed.  The trial itself is gone with that
        # process; record the fallback once, then clear the marker.
        discarded = self.store.discard_open_trial(
            "进程重启时试改尚未确认，候选目标已丢弃，管理入口恢复上次保存的目标"
        )
        if discarded is not None:
            self._last_summary = {
                "id": discarded["trial_id"],
                "outcome": "discarded_on_restart",
                "candidate": discarded["candidate"],
                "old_target": discarded["old_target"],
                "ended_at": time.time(),
                "reason": "进程重启，未确认的试改已丢弃",
            }

    # ------------------------------------------------------------------ state

    def management_target(self) -> str:
        return self.store.get(MANAGEMENT_KEY)

    def business_target(self) -> str:
        return self.store.get(BUSINESS_KEY)

    def effective_management_target(self) -> tuple[str, bool]:
        """Return (target, is_trial_candidate), expiring a stale trial first."""

        with self._lock:
            self._expire_locked(time.monotonic())
            if self._trial is not None:
                return self._trial.candidate, True
            return self.store.get(MANAGEMENT_KEY), False

    def management_route(self) -> tuple[str, str | None]:
        """Return (target, trial_id) atomically for one proxied request."""

        with self._lock:
            self._expire_locked(time.monotonic())
            if self._trial is not None:
                return self._trial.candidate, self._trial.id
            return self.store.get(MANAGEMENT_KEY), None

    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            self._expire_locked(now)
            confirmed = self.store.get(MANAGEMENT_KEY)
            trial = self._trial
            if trial is None:
                return {
                    "active": False,
                    "management_target": confirmed,
                    "effective_management_target": confirmed,
                    "trial": None,
                    "last_trial": self._last_summary,
                }
            last_probe = trial.last_probe.public() if trial.last_probe else None
            remaining = max(0.0, trial.expires_mono - now)
            can_confirm, blocker = self._confirmation_readiness_locked(trial, now)
            return {
                "active": True,
                "management_target": confirmed,
                "effective_management_target": trial.candidate,
                "trial": {
                    "id": trial.id,
                    "candidate": trial.candidate,
                    "old_target": trial.old_target,
                    "deadline_seconds": trial.deadline_seconds,
                    "started_at": trial.started_wall,
                    "expires_at": trial.expires_wall,
                    "remaining_seconds": round(remaining, 3),
                    "probe_count": trial.probe_count,
                    "probe_inflight": trial.probe_inflight,
                    "last_probe": last_probe,
                    "can_confirm": can_confirm,
                    "confirm_blocker": blocker,
                },
                "last_trial": self._last_summary,
            }

    def config_snapshot(self) -> dict:
        with self._lock:
            self._expire_locked(time.monotonic())
            return {
                "management_target": self.store.get(MANAGEMENT_KEY),
                "business_target": self.store.get(BUSINESS_KEY),
            }

    def _confirmation_readiness_locked(
        self, trial: Trial, now: float
    ) -> tuple[bool, str | None]:
        if now >= trial.expires_mono:
            return False, "确认时限已过"
        if trial.probe_inflight:
            return False, "探测仍在进行，等待结果"
        probe = trial.last_probe
        if probe is None:
            return False, "本笔试改尚未通过试改路径探测"
        if not probe.ok:
            return False, "最近一次探测未成功，请重新探测"
        # Belt-and-braces: the record itself must say it counts for this
        # trial.  This keeps a future change to probe bookkeeping from
        # silently weakening the confirmation rule.
        if not probe.counts_for_confirmation:
            return False, probe.reason or "最近一次探测不计入本笔试改"
        if probe.finished_mono > trial.expires_mono:
            return False, "成功的探测在确认时限之后才完成"
        return True, None

    def _expire_locked(self, now_mono: float) -> None:
        trial = self._trial
        if trial is None or now_mono < trial.expires_mono:
            return
        self._trial = None
        try:
            self.store.clear_open_trial(trial.id)
        except Exception:
            logger.exception("清理试改标记失败，trial=%s", trial.id)
        self._last_summary = {
            "id": trial.id,
            "outcome": "expired",
            "candidate": trial.candidate,
            "old_target": trial.old_target,
            "ended_at": time.time(),
            "reason": "确认时限已到，未确认；管理入口已恢复上次保存的目标",
        }
        try:
            self.store.record_event(
                "trial_expired",
                target_key=MANAGEMENT_KEY,
                old_value=trial.candidate,
                new_value=trial.old_target,
                detail=(
                    "试改超时，未保存候选目标；"
                    f"管理入口恢复为 {trial.old_target}"
                ),
            )
        except Exception:
            logger.exception("记录试改超时审计失败，trial=%s", trial.id)

    # ------------------------------------------------------------------ start

    def start_trial(self, candidate: str, deadline_seconds: float) -> dict:
        now_mono = time.monotonic()
        now_wall = time.time()
        with self._lock:
            self._expire_locked(now_mono)
            if self._trial is not None:
                raise TrialConflict(
                    "已有进行中的试改，同一时间只允许一笔试改"
                    f"（剩余 {max(0.0, self._trial.expires_mono - now_mono):.0f} 秒）"
                )
            old_target = self.store.get(MANAGEMENT_KEY)
            trial = Trial(
                id=secrets.token_hex(8),
                candidate=candidate,
                old_target=old_target,
                deadline_seconds=deadline_seconds,
                started_wall=now_wall,
                expires_wall=now_wall + deadline_seconds,
                started_mono=now_mono,
                expires_mono=now_mono + deadline_seconds,
            )
            self._trial = trial
            self._last_summary = None
            try:
                self.store.mark_trial_open(
                    trial.id,
                    trial.candidate,
                    trial.old_target,
                    trial.started_wall,
                    trial.expires_wall,
                )
                self.store.record_event(
                    "trial_started",
                    target_key=MANAGEMENT_KEY,
                    old_value=old_target,
                    new_value=candidate,
                    detail=json.dumps(
                        {
                            "trial_id": trial.id,
                            "deadline_seconds": deadline_seconds,
                            "note": "候选目标仅临时生效，确认前未写入配置库",
                        },
                        ensure_ascii=False,
                    ),
                )
            except Exception:
                # Losing an audit row is not a reason to keep an unaudited
                # trial alive.
                self._trial = None
                try:
                    self.store.clear_open_trial(trial.id)
                except Exception:
                    logger.exception("清理试改标记失败，trial=%s", trial.id)
                raise
            return self._trial_public_locked(trial, now_mono)

    def _trial_public_locked(self, trial: Trial, now_mono: float) -> dict:
        can_confirm, blocker = self._confirmation_readiness_locked(trial, now_mono)
        return {
            "id": trial.id,
            "candidate": trial.candidate,
            "old_target": trial.old_target,
            "deadline_seconds": trial.deadline_seconds,
            "started_at": trial.started_wall,
            "expires_at": trial.expires_wall,
            "remaining_seconds": round(
                max(0.0, trial.expires_mono - now_mono), 3
            ),
            "probe_count": trial.probe_count,
            "probe_inflight": trial.probe_inflight,
            "last_probe": trial.last_probe.public() if trial.last_probe else None,
            "can_confirm": can_confirm,
            "confirm_blocker": blocker,
        }

    # ------------------------------------------------------------------ probe

    def probe(self, trial_id: str, path: str) -> dict:
        """Probe the candidate through the trial path.

        The network request runs outside the state lock, but the result is
        only attached to the exact trial that was current when it started and
        only if it finished before that trial's deadline.  Therefore a late
        result can never authorize a later trial.
        """

        with self._lock:
            self._expire_locked(time.monotonic())
            trial = self._trial
            if trial is None:
                raise ProbeRejected("当前没有进行中的试改，无法探测")
            if trial.id != trial_id:
                raise ProbeRejected("试改编号不匹配，探测不能用于其他试改")
            if trial.probe_inflight:
                raise ProbeRejected("已有一笔探测在途，请等待结果")
            token = secrets.token_hex(6)
            trial.probe_inflight_token = token
            candidate = trial.candidate
            expires_mono = trial.expires_mono
            started_mono = time.monotonic()
            started_wall = time.time()

        url = build_upstream_url(candidate, path)
        try:
            response = request_upstream(
                url,
                method="GET",
                timeout=self.probe_timeout_seconds,
            )
            finished_mono = time.monotonic()
            finished_wall = time.time()
        except BaseException:
            # Never leave the trial permanently marked as "probe in flight";
            # that would make it unconfirmable until the deadline.
            with self._lock:
                current = self._trial
                if current is not None and current.probe_inflight_token == token:
                    current.probe_inflight_token = None
            raise

        with self._lock:
            current = self._trial
            if current is not None and current.probe_inflight_token == token:
                current.probe_inflight_token = None
            same_trial = current is not None and current.id == trial.id
            counts = bool(
                same_trial
                and response.ok
                and finished_mono <= expires_mono
                and finished_mono <= current.expires_mono
            )

            if same_trial and finished_mono > current.expires_mono:
                # Expire now so the management ingress immediately falls
                # back, even if nothing else has touched the manager yet.
                self._expire_locked(finished_mono)
                same_trial = False
                reason = "探测在确认时限之后才完成，结果不计入确认，试改已超时回退"
            elif not same_trial:
                reason = (
                    "探测完成时该试改已结束或已被另一笔试改取代，结果不计入确认"
                )
            elif not response.ok:
                reason = "目标未返回成功应答，结果不计入确认"
            else:
                reason = None

            record = ProbeRecord(
                trial_id=trial.id,
                sequence=(trial.probe_count + 1) if same_trial else trial.probe_count,
                path=path,
                url=url,
                status=response.status,
                ok=response.ok,
                latency_ms=response.latency_ms,
                error=response.error,
                counts_for_confirmation=counts,
                reason=reason,
                body_preview=response.body_text(limit=2000),
                started_at=started_wall,
                finished_at=finished_wall,
                started_mono=started_mono,
                finished_mono=finished_mono,
            )
            if same_trial:
                current.probe_count += 1
                record.sequence = current.probe_count
                current.last_probe = record

            try:
                self.store.record_event(
                    "trial_probe_success"
                    if response.ok
                    else "trial_probe_failed",
                    target_key=MANAGEMENT_KEY,
                    old_value=self.store.get(MANAGEMENT_KEY),
                    new_value=trial.candidate,
                    detail=json.dumps(
                        {
                            "trial_id": trial.id,
                            "path": path,
                            "status": response.status,
                            "latency_ms": round(response.latency_ms, 1),
                            "error": response.error,
                            "counts_for_confirmation": counts,
                            "reason": reason,
                        },
                        ensure_ascii=False,
                    ),
                )
            except Exception:
                logger.exception("记录探测审计失败，trial=%s", trial.id)

        result = record.public()
        result["counts_for_confirmation"] = counts
        result["reason"] = reason
        result["trial_active"] = same_trial
        return result

    # --------------------------------------------------------------- confirm

    def confirm(self, trial_id: str) -> dict:
        now_mono = time.monotonic()
        with self._lock:
            self._expire_locked(now_mono)
            trial = self._trial
            if trial is None:
                raise ConfirmationRejected(
                    "没有进行中的试改，无法确认（可能已超时、取消或重启）"
                )
            if trial.id != trial_id:
                raise ConfirmationRejected("试改编号不匹配，不能确认该笔试改")
            can_confirm, blocker = self._confirmation_readiness_locked(
                trial, now_mono
            )
            if not can_confirm:
                raise ConfirmationRejected(blocker or "当前不可确认")

            # Only the management key is written.  Business changes made
            # during the trial are in SQLite already and remain untouched.
            self.store.set_many(
                {MANAGEMENT_KEY: trial.candidate},
                event="trial_confirmed",
                target_key=MANAGEMENT_KEY,
                detail=json.dumps(
                    {
                        "trial_id": trial.id,
                        "old_target": trial.old_target,
                        "new_target": trial.candidate,
                        "probe_sequence": (
                            trial.last_probe.sequence
                            if trial.last_probe is not None
                            else None
                        ),
                    },
                    ensure_ascii=False,
                ),
            )
            self._trial = None
            try:
                self.store.clear_open_trial(trial.id)
            except Exception:
                logger.exception("清理试改标记失败，trial=%s", trial.id)
            self._last_summary = {
                "id": trial.id,
                "outcome": "confirmed",
                "candidate": trial.candidate,
                "old_target": trial.old_target,
                "ended_at": time.time(),
                "reason": "探测成功并在限时内确认，管理入口目标已保存",
            }
            return {
                "management_target": self.store.get(MANAGEMENT_KEY),
                "business_target": self.store.get(BUSINESS_KEY),
                "last_trial": self._last_summary,
            }

    def cancel(self, trial_id: str) -> dict:
        now_mono = time.monotonic()
        with self._lock:
            self._expire_locked(now_mono)
            trial = self._trial
            if trial is None:
                raise TrialConflict("没有进行中的试改，无需取消")
            if trial.id != trial_id:
                raise TrialConflict("试改编号不匹配，不能取消该笔试改")
            self._trial = None
            try:
                self.store.clear_open_trial(trial.id)
            except Exception:
                logger.exception("清理试改标记失败，trial=%s", trial.id)
            self._last_summary = {
                "id": trial.id,
                "outcome": "cancelled",
                "candidate": trial.candidate,
                "old_target": trial.old_target,
                "ended_at": time.time(),
                "reason": "已取消试改，管理入口恢复上次保存的目标",
            }
            try:
                self.store.record_event(
                    "trial_cancelled",
                    target_key=MANAGEMENT_KEY,
                    old_value=trial.candidate,
                    new_value=trial.old_target,
                    detail=f"试改 {trial.id} 由值班员取消；已保存的业务配置不受影响",
                )
            except Exception:
                logger.exception("记录试改取消审计失败，trial=%s", trial.id)
            return {
                "management_target": self.store.get(MANAGEMENT_KEY),
                "business_target": self.store.get(BUSINESS_KEY),
                "last_trial": self._last_summary,
            }

    # --------------------------------------------------------------- business

    def set_business_target(self, target: str) -> dict:
        with self._lock:
            self._expire_locked(time.monotonic())
            trial = self._trial
            detail = "业务入口目标更新"
            if trial is not None:
                detail += f"（管理试改 {trial.id} 进行中；业务配置独立保存）"
            self.store.set_many(
                {BUSINESS_KEY: target},
                event="business_target_updated",
                target_key=BUSINESS_KEY,
                detail=detail,
            )
            return {
                "business_target": self.store.get(BUSINESS_KEY),
                "management_target": self.store.get(MANAGEMENT_KEY),
                "during_trial": trial is not None,
                "trial_id": trial.id if trial is not None else None,
            }
