import datetime
import logging
import os

import flask
import werkzeug.wrappers

from ship import content
from ship.auth import Role
from ship.cache import cached

bp = flask.Blueprint("ship", __name__)
logger = logging.getLogger(__name__)


@bp.route("/healthz")
def healthz() -> flask.Response:
    return flask.jsonify({"status": "ok", "git_sha": os.environ.get("GIT_SHA", "unknown")})


@bp.route("/")
def index() -> werkzeug.wrappers.Response:
    role: Role = flask.g.role
    if role >= Role.CAPTAIN:
        return flask.redirect(flask.url_for("ship.bridge"))
    if role >= Role.OFFICERS:
        return flask.redirect(flask.url_for("ship.observation_deck"))
    return flask.redirect(flask.url_for("ship.porthole"))


@bp.route("/bridge")
def bridge() -> str:
    vault_path = flask.current_app.config["VAULT_PATH"]
    return flask.render_template(
        "bridge.html",
        role=flask.g.role,
        actual_role=flask.g.actual_role,
        user=flask.g.user,
        **_active_work_context(vault_path),
        daily_entries=cached("daily_entries", content.get_daily_entries, vault_path),
    )


def _active_work_context(vault_path: str) -> dict[str, object]:
    """The `wt` snapshot when there is one, else the INDEX.md ledger."""
    snapshot_error = None
    try:
        snapshot = cached("active_work_snapshot", content.get_active_work_snapshot, vault_path)
    except content.SnapshotError as e:
        logger.warning("Unreadable active-work snapshot, falling back to INDEX.md: %s", e)
        snapshot, snapshot_error = None, str(e)
    if snapshot is None:
        return {
            "snapshot": None,
            "snapshot_error": snapshot_error,
            "active_work": cached("active_work", content.get_active_work, vault_path),
        }
    age = datetime.datetime.now(datetime.UTC) - snapshot["generated_at"]
    return {
        "snapshot": snapshot,
        "snapshot_age": content.snapshot_age_label(age),
        "snapshot_stale": age > content.SNAPSHOT_STALE_AFTER,
    }


@bp.route("/porthole")
def porthole() -> str:
    vault_path = flask.current_app.config["VAULT_PATH"]
    limit = 10
    return flask.render_template(
        "porthole.html",
        role=flask.g.role,
        actual_role=flask.g.actual_role,
        user=flask.g.user,
        timeline=cached(f"timeline:{limit}", content.get_timeline, vault_path, limit=limit),
    )


@bp.route("/observation-deck")
def observation_deck() -> str:
    vault_path = flask.current_app.config["VAULT_PATH"]
    period = flask.request.args.get("period", "week")
    highlight_week = flask.request.args.get("week")
    feed = cached(f"feed:{period}", content.get_hierarchical_feed, vault_path, period=period)
    return flask.render_template(
        "observation_deck.html",
        role=flask.g.role,
        actual_role=flask.g.actual_role,
        user=flask.g.user,
        feed=feed,
        current_period=period,
        highlight_week=highlight_week,
    )


@bp.route("/captains-log")
def captains_log() -> str:
    vault_path = flask.current_app.config["VAULT_PATH"]
    limit = 10
    log = cached(f"log:{limit}", content.get_captains_log, vault_path, limit=limit)
    return flask.render_template(
        "captains_log.html",
        role=flask.g.role,
        actual_role=flask.g.actual_role,
        user=flask.g.user,
        log=log,
    )


@bp.route("/course")
def course() -> str:
    vault_path = flask.current_app.config["VAULT_PATH"]
    plan = cached("current_plan", content.get_current_plan, vault_path)
    return flask.render_template(
        "course.html",
        role=flask.g.role,
        actual_role=flask.g.actual_role,
        user=flask.g.user,
        plan=plan,
    )


@bp.route("/api/feed")
def api_feed() -> str:
    vault_path = flask.current_app.config["VAULT_PATH"]
    offset = flask.request.args.get("offset", 0, type=int)
    limit = min(flask.request.args.get("limit", 4, type=int), 20)
    period = flask.request.args.get("period", "week")
    feed = cached(
        f"feed:{period}:{offset}:{limit}",
        content.get_hierarchical_feed,
        vault_path,
        period=period,
        offset=offset,
        limit=limit,
    )
    return flask.render_template("_feed_fragment.html", feed=feed, is_fragment=True)


@bp.route("/api/timeline")
def api_timeline() -> str:
    vault_path = flask.current_app.config["VAULT_PATH"]
    offset = flask.request.args.get("offset", 0, type=int)
    limit = min(flask.request.args.get("limit", 10, type=int), 50)
    timeline = cached(
        f"timeline:{offset}:{limit}",
        content.get_timeline,
        vault_path,
        limit=limit,
        offset=offset,
    )
    return flask.render_template("_timeline_fragment.html", timeline=timeline, is_fragment=True)


@bp.route("/api/version")
def api_version() -> flask.Response:
    cache = flask.current_app.extensions.get("content_cache")
    generation = cache.generation if cache else 0
    return flask.jsonify({"generation": generation})


@bp.route("/api/captains-log")
def api_captains_log() -> str:
    vault_path = flask.current_app.config["VAULT_PATH"]
    offset = flask.request.args.get("offset", 0, type=int)
    limit = min(flask.request.args.get("limit", 10, type=int), 20)
    log = cached(
        f"log:{offset}:{limit}",
        content.get_captains_log,
        vault_path,
        limit=limit,
        offset=offset,
    )
    return flask.render_template("_log_fragment.html", log=log, is_fragment=True)
