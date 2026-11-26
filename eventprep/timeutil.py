"""All times are stored in UTC and converted only for display and for working-hours checks.
zoneinfo handles daylight saving, so '9am in London' is right in March and in November."""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts).astimezone(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="minutes")


def local(dt: datetime, tz: str) -> datetime:
    return dt.astimezone(ZoneInfo(tz))


def at(day: date, hour: int, minute: int, tz: str) -> datetime:
    """A wall-clock time on a day in a time zone, as an aware datetime (UTC)."""
    return datetime.combine(day, time(hour, minute), tzinfo=ZoneInfo(tz)).astimezone(UTC)


def fmt(dt: datetime, tz: str, with_day=True) -> str:
    d = local(dt, tz)
    t = d.strftime("%-I:%M %p").replace(":00 ", " ")
    return f"{d.strftime('%a %b %-d')}, {t}" if with_day else t


def tz_abbr(dt: datetime, tz: str) -> str:
    return local(dt, tz).tzname()


def overlaps(a_start, a_end, b_start, b_end) -> bool:
    return a_start < b_end and b_start < a_end


def ceil_to(dt: datetime, minutes: int) -> datetime:
    dt = dt.replace(second=0, microsecond=0)
    extra = (-dt.minute) % minutes
    return dt + timedelta(minutes=extra)


def business_days_back(day: date, n: int) -> date:
    d = day
    while n > 0:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d
