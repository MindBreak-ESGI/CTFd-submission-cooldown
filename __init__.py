import math
import time
from functools import wraps

from flask import request

from CTFd.cache import cache
from CTFd.models import Ratelimiteds, db
from CTFd.utils import get_config
from CTFd.utils.user import (
    authed,
    get_current_team,
    get_current_user,
    get_ip,
    is_admin,
)

DEFAULT_COOLDOWN_ENABLED = True
DEFAULT_COOLDOWN_SECONDS = 300
ENABLED_CONFIG_KEY = "submission_cooldown_enabled"
SECONDS_CONFIG_KEY = "submission_cooldown_seconds"
ATTEMPT_RULE = "/api/v1/challenges/attempt"
CACHE_KEY = "submission_cooldown:user:{user_id}"


def _request_data():
    if request.is_json:
        return request.get_json(silent=True) or {}
    return request.form or {}


def _coerce_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _cooldown_enabled():
    return bool(get_config(ENABLED_CONFIG_KEY, default=DEFAULT_COOLDOWN_ENABLED))


def _cooldown_seconds():
    value = _coerce_int(get_config(SECONDS_CONFIG_KEY, default=DEFAULT_COOLDOWN_SECONDS))
    if value is None or value < 1:
        return DEFAULT_COOLDOWN_SECONDS
    return value


def _remaining_seconds(started_at, cooldown_seconds):
    try:
        elapsed = time.time() - float(started_at)
    except (TypeError, ValueError):
        return cooldown_seconds
    return max(1, int(math.ceil(cooldown_seconds - elapsed)))


def _cooldown_expired(started_at, now, cooldown_seconds):
    try:
        return now - float(started_at) >= cooldown_seconds
    except (TypeError, ValueError):
        return False


def _record_ratelimited_submission(user, team):
    data = _request_data()
    submission = Ratelimiteds(
        user_id=user.id,
        team_id=team.id if team else None,
        challenge_id=_coerce_int(data.get("challenge_id")),
        ip=get_ip(request),
        provided=data.get("submission", ""),
    )
    db.session.add(submission)
    db.session.commit()


def _cooldown_response(seconds):
    return (
        {
            "success": True,
            "data": {
                "status": "ratelimited",
                "message": (
                    "You're submitting flags too fast. "
                    f"Try again in {seconds} seconds."
                ),
            },
        },
        429,
    )


def _wrap_attempt_view(view_func):
    @wraps(view_func)
    def cooldown_wrapper(*args, **kwargs):
        if request.method != "POST" or authed() is False:
            return view_func(*args, **kwargs)

        if _cooldown_enabled() is False:
            return view_func(*args, **kwargs)

        user = get_current_user()
        if is_admin():
            return view_func(*args, **kwargs)

        cooldown_seconds = _cooldown_seconds()
        key = CACHE_KEY.format(user_id=user.id)
        now = time.time()
        started_at = cache.get(key)

        if started_at is not None and _cooldown_expired(
            started_at, now, cooldown_seconds
        ):
            cache.set(key, now, timeout=cooldown_seconds)
            return view_func(*args, **kwargs)

        if (
            started_at is not None
            or cache.add(key, now, timeout=cooldown_seconds) is False
        ):
            if started_at is None:
                started_at = cache.get(key)
            if started_at is None:
                cache.set(key, now, timeout=cooldown_seconds)
                return view_func(*args, **kwargs)
            try:
                _record_ratelimited_submission(user=user, team=get_current_team())
            except Exception:
                db.session.rollback()
            return _cooldown_response(_remaining_seconds(started_at, cooldown_seconds))

        return view_func(*args, **kwargs)

    return cooldown_wrapper


def load(app):
    for rule in app.url_map.iter_rules():
        if rule.rule == ATTEMPT_RULE:
            endpoint = rule.endpoint
            app.view_functions[endpoint] = _wrap_attempt_view(
                app.view_functions[endpoint]
            )
            return
