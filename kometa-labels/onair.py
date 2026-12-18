"""Calendar channels (Holiday, Kids Holiday) play fixed "On Air" playlists.

Why: Tunarr plans a channel about three days ahead (its guide length, 48 h,
plus the day it adds at a time) and the TV apps cache that guide on their own
schedule. Rebuilding a channel when a holiday changes replans days the TV has
already cached, so its guide goes wrong. Instead each calendar channel plays
the same playlists all year ("Kids Holiday On Air 1", "... On Air 2", one per
slot: Movies 80, Episodes 20), so its Tunarr schedule never changes. Only the
playlists' contents do.

Tunarr adds a day at a time to the end of what it has planned, from the
playlists' contents at that moment (tested 2026-12-18), and never touches
what's already planned. So the app keeps the On Air playlists filled with the
holiday of the next day Tunarr will add: the date where its plan ends now.
The day before a holiday change reaches that point (about three days early),
the playlists switch; the change airs on its date, and every guide already
cached stays right.

A channel can play this way only when every calendar row has the same layout
(same number of sources, weights and orders). Otherwise it's rebuilt on the
day, as before.
"""
import datetime

ON_AIR = " On Air "


def shape(ch):
    """[(weight, order)] per slot when every calendar row is laid out alike,
    else None."""
    rows = ch.get("calendar") or []
    if not rows:
        return None
    shapes = {tuple((s.get("weight"), s.get("order")) for s in r["sources"]) for r in rows}
    if len(shapes) != 1:
        return None
    one = next(iter(shapes))
    return list(one) or None


def title(ch, i, prefix=""):
    return f"{prefix}{ch['name']}{ON_AIR}{i + 1}"


def sources(ch, prefix=""):
    """The channel's sources when it plays On Air: one playlist per slot."""
    out = []
    for i, (weight, order) in enumerate(shape(ch)):
        src = {"type": "playlist", "playlist": title(ch, i, prefix), "weight": weight, "on_air": True}
        if order:
            src["order"] = order
        out.append(src)
    return out


def rows_for(ch, day):
    """The calendar rows a day plays. Between holidays the channel is hidden,
    so its playlists carry the next holiday: the days Tunarr adds while it's
    hidden are then already right when it comes back on."""
    import channels
    rows = channels.active_rows(ch, day)
    if rows:
        return rows
    row, _start = channels.next_row(ch, day)
    return [row] if row else []


def contents(ch, day, items_of):
    """{slot index: items} for the On Air playlists on `day`. items_of(src)
    gives a source's Plex items. A slot whose sources are all empty plays the
    others' items, so no slot is ever empty (Tunarr leaves an empty one out,
    which would change the schedule). {} when the whole day is empty."""
    n = len(shape(ch))
    slots = [[] for _ in range(n)]
    for r in rows_for(ch, day):
        for i, src in enumerate(r["sources"][:n]):
            slots[i] += items_of(src)
    slots = [_dedupe(s) for s in slots]
    every = _dedupe([x for s in slots for x in s])
    if not every:
        return {}
    return {i: (s or every) for i, s in enumerate(slots)}


def _dedupe(items):
    seen, out = set(), []
    for x in items:
        key = getattr(x, "ratingKey", x)
        if key not in seen:
            seen.add(key)
            out.append(x)
    return out


def plan_end(live):
    """When a Tunarr channel's plan ends (the next day it adds starts), as a
    local datetime; None without one."""
    if not live or not live.get("startTime") or not live.get("duration"):
        return None
    return datetime.datetime.fromtimestamp((live["startTime"] + live["duration"]) / 1000)


def start_minutes(live):
    """Time of day (minutes) the channel's plan started: Tunarr adds each day
    at about this time."""
    if not live or not live.get("startTime"):
        return None
    t = datetime.datetime.fromtimestamp(live["startTime"] / 1000)
    return t.hour * 60 + t.minute


def misaligned(live, at, slack=45):
    """True when the channel adds its days far from `at` (minutes after
    midnight), so a holiday change would air hours off its date."""
    m = start_minutes(live)
    if m is None:
        return False
    d = abs(m - at) % 1440
    return min(d, 1440 - d) > slack
