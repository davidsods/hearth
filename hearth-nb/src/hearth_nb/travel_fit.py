"""Compare two supplied calendar events without looking up locations or traffic."""

from datetime import UTC, datetime, timedelta

from hearth_nb.calendar_read import CalendarEvent


def travel_fit(
    first: CalendarEvent,
    second: CalendarEvent,
    *,
    travel_minutes: int | None,
    buffer_minutes: int | None,
    remote_destination: bool = False,
) -> str:
    """Remote means the user can join in place. Preserve any setup buffer."""
    if any(event.declined or not event.busy for event in (first, second)):
        return "Choose two busy appointments you haven't declined."
    if first.all_day or second.all_day:
        return "What are the exact times of both appointments?"
    for event in (first, second):
        for instant in (event.start_local, event.end_local):
            if instant.utcoffset() is None or instant.astimezone(UTC).astimezone(instant.tzinfo) != instant:
                return "What time zone and UTC offset apply to each appointment?"
        if event.start_local.astimezone(UTC) >= event.end_local.astimezone(UTC):
            return "Please check the appointment start and end times."
    if remote_destination:
        if travel_minutes not in (None, 0):
            return "Can you join remotely in place, or do you need to travel?"
        travel_minutes = 0
    if travel_minutes is None:
        return "How many minutes do you expect the trip to take?"
    if buffer_minutes is None:
        return "How many extra minutes should I allow?"
    if any(type(value) is not int or value < 0 for value in (travel_minutes, buffer_minutes)):
        return "Please supply nonnegative whole minutes for travel and buffer."

    return travel_margin(first.end_local, second.start_local, travel_minutes, buffer_minutes,
                         remote_destination=remote_destination)


def travel_margin(finish: datetime, start: datetime, travel_minutes: int, buffer_minutes: int,
                  *, remote_destination: bool = False) -> str:
    """Compute from validated instants without inventing event durations."""
    end = finish.astimezone(UTC)
    try:
        deadline = start.astimezone(UTC) - timedelta(minutes=travel_minutes + buffer_minutes)
        local = deadline.astimezone(finish.tzinfo)
    except OverflowError:
        return "Please check the supplied durations."
    difference = deadline - end
    if difference:
        duration = abs(difference)
        minutes, seconds = divmod(duration.days * 86400 + duration.seconds, 60)
        amount = f"{minutes} min"
        if seconds or duration.microseconds:
            fraction = f".{duration.microseconds:06d}".rstrip("0").rstrip(".")
            amount += f" {seconds}{fraction} sec"
        result = amount + (" short." if difference < timedelta() else " spare.")
    else:
        result = "Exact fit."
    action = "Start setup by" if remote_destination else "Leave by"
    time_format = "%Y-%m-%d %H:%M:%S" if local.second else "%Y-%m-%d %H:%M"
    if local.microsecond:
        time_format = "%Y-%m-%d %H:%M:%S.%f"
    estimate = "Remote, joining in place" if remote_destination else f"Your estimate of {travel_minutes} min travel"
    return (f"{action} {local.strftime(time_format)} {local:%Z} ({local:%z}). {result} "
            f"{estimate} plus {buffer_minutes} min buffer. No live traffic used.")
