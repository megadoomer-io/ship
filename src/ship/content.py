import contextlib
import datetime
import json
import logging
import pathlib
import re
import typing

import yaml

from ship import markdown

logger = logging.getLogger(__name__)

_H1_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_WEEK_RE = re.compile(r"(\d{4})-W(\d{2})")


class TimelineItem(typing.TypedDict):
    date: datetime.date
    content_type: str
    title: str
    rendered_html: str
    metadata: dict[str, object]


class DailyGroup(typing.TypedDict):
    date: datetime.date
    date_label: str
    entries: list[str]


class WeekGroup(typing.TypedDict):
    week: str
    period_start: datetime.date
    period_end: datetime.date
    summary_label: str
    metrics: dict[str, object]
    weekly_summary_html: str | None
    daily_groups: list[DailyGroup]


def parse_frontmatter(text: str) -> tuple[dict[str, object], str]:
    stripped = text.lstrip()
    if not stripped.startswith("---"):
        return {}, text

    end = stripped.find("\n---", 3)
    if end == -1:
        return {}, text

    yaml_block = stripped[3:end].strip()
    body = stripped[end + 4 :].lstrip("\n")

    try:
        parsed = yaml.safe_load(yaml_block)
    except yaml.YAMLError:
        logger.warning("Malformed YAML frontmatter, skipping")
        return {}, text

    if not isinstance(parsed, dict):
        return {}, text

    return parsed, body


def _extract_title(body: str) -> str:
    match = _H1_RE.search(body)
    if match:
        return match.group(1).strip()
    return "Untitled"


def _parse_date_field(value: object) -> datetime.date | None:
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _week_from_date(d: datetime.date) -> str:
    iso = d.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _week_date_range(year: int, week: int) -> tuple[datetime.date, datetime.date]:
    start = datetime.date.fromisocalendar(year, week, 1)
    end = datetime.date.fromisocalendar(year, week, 7)
    return start, end


_ACTIVE_WORK_LINK_RE = re.compile(r"^- (?:[^\[\n]*)\[\[(agents/active-work/[^\]|#]+)\]\]\s*$", re.MULTILINE)


def _inline_active_work_docs(vault: pathlib.Path, text: str) -> str:
    """Replace INDEX pointer lines with the linked active-work doc's body, one level deep.

    Only `agents/active-work/` links on their own bullet line are followed; handoff docs
    (`agents/plans/...`) and links inside linked docs stay as plain links.
    """
    root = (vault / "agents" / "active-work").resolve()

    def _replace(m: re.Match[str]) -> str:
        path = (vault / f"{m.group(1)}.md").resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return m.group(0)
        _, body = parse_frontmatter(path.read_text())
        body = re.sub(r"^# .*\n", "", body, count=1)
        # Nest under the doc's own h3 title: h2 -> h4, capped so h4+ stays valid.
        body = re.sub(r"^(#{2,4}) ", r"##\1 ", body, flags=re.MULTILINE)
        title = m.group(1).removeprefix("agents/active-work/")
        return f"### {title}\n\n{body.strip()}\n"

    return _ACTIVE_WORK_LINK_RE.sub(_replace, text)


def get_active_work(vault_path: str) -> str:
    vault = pathlib.Path(vault_path)
    index = vault / "agents" / "active-work" / "INDEX.md"
    if index.exists():
        return markdown.render(_inline_active_work_docs(vault, index.read_text()))
    return "<p>No active work index found.</p>"


SNAPSHOT_STALE_AFTER = datetime.timedelta(hours=2)
"""The snapshot cron is hourly, so two hours means at least one run was missed."""

_SNAPSHOT_PATH = ("agents", "active-work", "snapshot.json")
_NOT_UP_NEXT = "not up next"


class SnapshotItem(typing.TypedDict):
    id: str
    title: str
    url: str | None
    type: str
    status: str
    details: list[str]


class SnapshotGroup(typing.TypedDict):
    label: str
    items: list[SnapshotItem]


class ActiveWorkSnapshot(typing.TypedDict):
    generated_at: datetime.datetime
    week: str
    groups: list[SnapshotGroup]
    closed: list[SnapshotItem]


class SnapshotError(ValueError):
    """snapshot.json exists but isn't a snapshot Ship can render."""


def _safe_url(value: object) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


def _snapshot_item(raw: dict[str, typing.Any]) -> SnapshotItem:
    raw_fields = raw.get("fields")
    fields: dict[str, typing.Any] = raw_fields if isinstance(raw_fields, dict) else {}
    status = str(fields.get("Status") or "Todo")
    if raw.get("state_reason") == "NOT_PLANNED":
        status = "Dropped"
    details = [
        f"due {fields['Due']}" if fields.get("Due") else "",
        f"week {fields['Week']}" if fields.get("Week") else "",
        str(fields.get("Commitment") or ""),
        f"lane {fields['Lane']}" if fields.get("Lane") else "",
        f"snoozed to {fields['Snooze']}" if fields.get("Snooze") else "",
        str(fields.get("JIRA") or ""),
        f"next: {fields['Next']}" if fields.get("Next") else "",
        f"reason: {fields['Reason']}" if fields.get("Reason") else "",
        f"session {fields['Session']}" if fields.get("Session") else "",
    ]
    return SnapshotItem(
        id=str(raw.get("id") or ""),
        title=str(raw.get("title") or "(untitled)"),
        url=_safe_url(raw.get("url")),
        type=str(raw.get("type") or ""),
        status=status,
        details=[d for d in details if d],
    )


def _parse_snapshot(doc: object) -> ActiveWorkSnapshot:
    if not isinstance(doc, dict):
        raise SnapshotError("not a JSON object")
    try:
        generated_at = datetime.datetime.fromisoformat(str(doc["generated_at"]))
    except (KeyError, ValueError) as e:
        raise SnapshotError(f"bad generated_at: {e}") from None
    if generated_at.tzinfo is None:
        raise SnapshotError("generated_at has no UTC offset")
    raw_tiers = doc.get("tiers")
    tiers = [str(t) for t in raw_tiers] if isinstance(raw_tiers, list) else []
    raw_items = doc.get("items")
    if not isinstance(raw_items, list):
        raise SnapshotError("items is not a list")

    by_tier: dict[int | None, list[SnapshotItem]] = {}
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        tier = raw.get("tier")
        key = tier if isinstance(tier, int) and not isinstance(tier, bool) and tier >= 0 else None
        by_tier.setdefault(key, []).append(_snapshot_item(raw))

    # Items arrive ranked by `wt`; keep that order inside each tier.
    groups = [
        SnapshotGroup(label=tiers[t] if t < len(tiers) else f"tier {t}", items=by_tier[t])
        for t in sorted(k for k in by_tier if k is not None)
    ]
    if None in by_tier:
        groups.append(SnapshotGroup(label=_NOT_UP_NEXT, items=by_tier[None]))

    raw_closed = doc.get("closed")
    closed_raw: list[object] = raw_closed if isinstance(raw_closed, list) else []
    closed = [_snapshot_item(r) for r in reversed(closed_raw) if isinstance(r, dict)]
    return ActiveWorkSnapshot(generated_at=generated_at, week=str(doc.get("week") or ""), groups=groups, closed=closed)


def get_active_work_snapshot(vault_path: str) -> ActiveWorkSnapshot | None:
    """The `wt snapshot` file, grouped by its precomputed tiers; None when there is no snapshot.

    Raises:
        SnapshotError: the file exists but can't be read as a snapshot.
    """
    path = pathlib.Path(vault_path).joinpath(*_SNAPSHOT_PATH)
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:  # ValueError covers bad JSON and non-UTF-8 bytes
        raise SnapshotError(f"unreadable: {e}") from None
    return _parse_snapshot(doc)


def snapshot_age_label(age: datetime.timedelta) -> str:
    minutes = max(0, int(age.total_seconds() // 60))
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} h ago"
    return f"{hours // 24} days ago"


def get_daily_entries(vault_path: str) -> list[str]:
    today = datetime.date.today().isoformat()
    entries_dir = pathlib.Path(vault_path) / "journal" / "entries"
    if not entries_dir.exists():
        return []

    today_dirs = list(entries_dir.rglob(today))
    entries: list[str] = []
    for d in today_dirs:
        if d.is_dir():
            for f in sorted(d.glob("*.md")):
                entries.append(markdown.render(f.read_text()))
    return entries


def _get_weekly_items(vault_path: str, limit: int = 4, offset: int = 0) -> list[TimelineItem]:
    summaries_dir = pathlib.Path(vault_path) / "journal" / "summaries" / "weekly"
    if not summaries_dir.exists():
        return []

    fetch_limit = limit + offset
    items: list[TimelineItem] = []
    for f in sorted(summaries_dir.rglob("*.md"), reverse=True):
        if len(items) >= fetch_limit:
            break
        try:
            text = f.read_text()
        except OSError:
            logger.warning("Could not read %s", f)
            continue

        meta, body = parse_frontmatter(text)
        title = _extract_title(body)

        item_date: datetime.date | None = None
        period_start = meta.get("period_start")
        if period_start is not None:
            item_date = _parse_date_field(period_start)

        if item_date is None:
            week_str = meta.get("week", "")
            year_val = meta.get("year")
            if isinstance(week_str, str) and week_str.startswith("W") and isinstance(year_val, int):
                with contextlib.suppress(ValueError):
                    item_date = datetime.date.fromisocalendar(year_val, int(week_str[1:]), 1)

        if item_date is None:
            stem = f.stem
            match = _WEEK_RE.match(stem)
            if match:
                with contextlib.suppress(ValueError):
                    item_date = datetime.date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)

        if item_date is None:
            item_date = datetime.date.today()

        items.append(
            TimelineItem(
                date=item_date,
                content_type="weekly",
                title=title,
                rendered_html=markdown.render(body),
                metadata=meta,
            )
        )

    return items[offset:]


def get_retro_summaries(vault_path: str, limit: int = 4, offset: int = 0) -> list[TimelineItem]:
    retro_dir = pathlib.Path(vault_path) / "journal" / "summaries" / "retro"
    if not retro_dir.exists():
        return []

    fetch_limit = limit + offset
    items: list[TimelineItem] = []
    for f in sorted(retro_dir.rglob("*.md"), reverse=True):
        if len(items) >= fetch_limit:
            break
        try:
            text = f.read_text()
        except OSError:
            logger.warning("Could not read %s", f)
            continue

        meta, body = parse_frontmatter(text)
        title = _extract_title(body)

        item_date: datetime.date | None = None
        period_start = meta.get("period_start")
        if period_start is not None:
            item_date = _parse_date_field(period_start)

        if item_date is None:
            stem = f.stem
            match = _WEEK_RE.match(stem)
            if match:
                with contextlib.suppress(ValueError):
                    item_date = datetime.date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)

        if item_date is None:
            item_date = datetime.date.today()

        # Derive the week-stamp anchor for weekly retros (YYYY-Www.md). This is
        # the target for plan->retro links and the existing obs-deck link, which
        # was dormant because retros don't carry a `period` field in frontmatter.
        if "period" not in meta:
            stem_match = _WEEK_RE.match(f.stem)
            if stem_match:
                meta["period"] = f"{stem_match.group(1)}-W{stem_match.group(2)}"

        items.append(
            TimelineItem(
                date=item_date,
                content_type="retro",
                title=title,
                rendered_html=markdown.render(body),
                metadata=meta,
            )
        )

    return items[offset:]


_PLAN_WEEK_RE = re.compile(r"(\d{4})-W(\d{2})")


def get_weekly_plans(vault_path: str, limit: int = 10, offset: int = 0) -> list[TimelineItem]:
    plans_dir = pathlib.Path(vault_path) / "agents" / "plans" / "weekly"
    if not plans_dir.exists():
        return []

    fetch_limit = limit + offset
    items: list[TimelineItem] = []
    for f in sorted(plans_dir.rglob("*.md"), reverse=True):
        if len(items) >= fetch_limit:
            break
        try:
            text = f.read_text()
        except OSError:
            logger.warning("Could not read %s", f)
            continue

        meta, body = parse_frontmatter(text)
        title = _extract_title(body)

        item_date: datetime.date | None = None
        week_field = meta.get("week")
        if isinstance(week_field, str):
            match = _PLAN_WEEK_RE.match(week_field)
            if match:
                with contextlib.suppress(ValueError):
                    item_date = datetime.date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)

        if item_date is None:
            match = _PLAN_WEEK_RE.search(f.stem)
            if match:
                with contextlib.suppress(ValueError):
                    item_date = datetime.date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)

        if item_date is None:
            item_date = datetime.date.today()

        # Stable anchor id for this plan version (YYYY-Www-vN). Retro frontmatter's
        # `related_plan` points at this; the filename stem already matches when
        # week/version aren't both present in frontmatter.
        if "plan_id" not in meta:
            week_val = meta.get("week")
            version_val = meta.get("version")
            if isinstance(week_val, str) and version_val is not None:
                meta["plan_id"] = f"{week_val}-v{version_val}"
            else:
                meta["plan_id"] = f.stem

        items.append(
            TimelineItem(
                date=item_date,
                content_type="plan",
                title=title,
                rendered_html=markdown.render(body),
                metadata=meta,
            )
        )

    return items[offset:]


def get_current_plan(vault_path: str) -> TimelineItem | None:
    """The single most recent plan -- the current heading.

    Most recent week, current (non-superseded) version. This is what the Course
    view shows; everything older lives in the Captain's Log.
    """
    plans = get_weekly_plans(vault_path, limit=1000)
    for plan in plans:
        if not plan["metadata"].get("superseded_by"):
            return plan
    return plans[0] if plans else None


def get_captains_log(vault_path: str, limit: int = 10, offset: int = 0) -> list[TimelineItem]:
    """Past plans and all retros, interleaved most-recent-first.

    Past plans = every plan except the current one (so superseded versions and
    prior weeks). Within a single week the retro sorts above its plan, since the
    retro is the later event (the reflection on a completed week).
    """
    current = get_current_plan(vault_path)
    current_id = current["metadata"].get("plan_id") if current else None

    past_plans = [
        plan for plan in get_weekly_plans(vault_path, limit=1000) if plan["metadata"].get("plan_id") != current_id
    ]
    retros = get_retro_summaries(vault_path, limit=1000)

    items = past_plans + retros
    items.sort(
        key=lambda item: (item["date"], 1 if item["content_type"] == "retro" else 0),
        reverse=True,
    )
    return items[offset : offset + limit]


def get_timeline(vault_path: str, limit: int = 20, offset: int = 0) -> list[TimelineItem]:
    fetch_limit = limit + offset
    items: list[TimelineItem] = []
    items.extend(_get_weekly_items(vault_path, limit=fetch_limit))
    items.sort(key=lambda item: item["date"], reverse=True)
    return items[offset : offset + limit]


def _collect_daily_entries_for_date(entries_dir: pathlib.Path, target_date: str) -> list[str]:
    entries: list[str] = []
    for d in entries_dir.rglob(target_date):
        if d.is_dir():
            for f in sorted(d.glob("*.md")):
                try:
                    entries.append(markdown.render(f.read_text()))
                except OSError:
                    logger.warning("Could not read %s", f)
    return entries


def get_hierarchical_feed(
    vault_path: str,
    period: str = "week",
    offset: int = 0,
    limit: int | None = None,
) -> list[WeekGroup]:
    vault = pathlib.Path(vault_path)
    entries_dir = vault / "journal" / "entries"
    summaries_dir = vault / "journal" / "summaries" / "weekly"

    weeks_to_show = {"week": 4, "month": 12, "all": 52}.get(period, 4)
    if limit is not None:
        weeks_to_show = max(weeks_to_show, offset + limit)

    today = datetime.date.today()

    week_groups: list[WeekGroup] = []

    for week_offset in range(weeks_to_show):
        target = today - datetime.timedelta(weeks=week_offset)
        iso = target.isocalendar()
        week_label = f"{iso.year}-W{iso.week:02d}"

        with contextlib.suppress(ValueError):
            period_start, period_end = _week_date_range(iso.year, iso.week)

            summary_html: str | None = None
            metrics: dict[str, object] = {}

            for sf in summaries_dir.rglob("*.md") if summaries_dir.exists() else []:
                match = _WEEK_RE.match(sf.stem)
                if match and int(match.group(1)) == iso.year and int(match.group(2)) == iso.week:
                    try:
                        meta, body = parse_frontmatter(sf.read_text())
                        summary_html = markdown.render(body)
                        raw_metrics = meta.get("metrics")
                        if isinstance(raw_metrics, dict):
                            metrics = raw_metrics
                    except OSError:
                        logger.warning("Could not read %s", sf)
                    break

            daily_groups: list[DailyGroup] = []
            if entries_dir.exists():
                for day_offset in range(7):
                    day = period_start + datetime.timedelta(days=6 - day_offset)
                    day_entries = _collect_daily_entries_for_date(entries_dir, day.isoformat())
                    if day_entries:
                        daily_groups.append(
                            DailyGroup(
                                date=day,
                                date_label=day.strftime("%A, %b %d"),
                                entries=day_entries,
                            )
                        )

            if not summary_html and not daily_groups:
                continue

            metrics_parts: list[str] = []
            commits = metrics.get("commits")
            prs = metrics.get("prs_authored")
            if isinstance(commits, int):
                metrics_parts.append(f"{commits} commits")
            if isinstance(prs, int):
                metrics_parts.append(f"{prs} PRs")
            metrics_suffix = f" -- {', '.join(metrics_parts)}" if metrics_parts else ""
            date_range = f"{period_start.strftime('%b %d')}-{period_end.strftime('%b %d')}"
            summary_label = f"W{iso.week:02d} ({date_range}){metrics_suffix}"

            week_groups.append(
                WeekGroup(
                    week=week_label,
                    period_start=period_start,
                    period_end=period_end,
                    summary_label=summary_label,
                    metrics=metrics,
                    weekly_summary_html=summary_html,
                    daily_groups=daily_groups,
                )
            )

    if limit is not None:
        return week_groups[offset : offset + limit]
    return week_groups
