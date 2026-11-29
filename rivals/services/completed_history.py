"""Select complete player-fixture observations at the time their data was available."""

from datetime import datetime, timedelta

from .historical_forecast_features import usable_history

INPUT_REVISION = "completed-fixtures-v1"


def finished_by_id(fixtures):
    return {
        int(f["id"]): bool(f.get("finished"))
        for f in fixtures
        if f.get("id") is not None
    }


def completed_rows(rows, finished, at, *, archive=False, verified=None, legacy=False):
    completed = {}
    for row in usable_history(rows):
        try:
            fid = int(row["fixture"])
            kickoff = datetime.fromisoformat(row["kickoff_time"])
            if kickoff.utcoffset() is None:
                continue
        except (ValueError, TypeError, KeyError):
            continue
        if kickoff >= at or (verified is not None and fid not in verified):
            continue
        if fid in finished:
            if not finished[fid]:
                continue
        elif not archive:
            continue
        # Reconstructed schedules omit past fixtures. Legacy snapshots didn't
        # record finish flags at retrieval, so reject rows collected during play.
        if (fid not in finished or legacy) and kickoff + timedelta(hours=3) >= at:
            continue
        completed[fid] = (kickoff, row)
    return [row for _, row in sorted(completed.values(), key=lambda pair: pair[0])]
