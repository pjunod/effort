"""Portfolio facts and CSV built from recorded effort transitions."""
import csv
import datetime as dt
import io
from collections import defaultdict

import classification
import progress
import records


DAY = dt.timedelta(days=1)
REOPEN_WINDOW = 30 * DAY


def default_period(now):
    stop = now.astimezone(progress.EASTERN).date().replace(day=1)
    month = stop.year * 12 + stop.month - 4
    return dt.date(month // 12, month % 12 + 1, 1), stop - DAY


def dates(now, first, last):
    default_first, default_last = default_period(now)
    try:
        first = dt.date.fromisoformat(first) if first else default_first
        last = dt.date.fromisoformat(last) if last else default_last
        if first > last or (last - first).days > 3660:
            raise ValueError
        stop = last + DAY
    except (ValueError, OverflowError):
        raise ValueError('Provide a date range of up to ten years using YYYY-MM-DD') from None
    return (dt.datetime.combine(first, dt.time.min, progress.EASTERN),
            dt.datetime.combine(stop, dt.time.min, progress.EASTERN))


def snapshot(db, now, *, first=None, last=None, project=None, subsystem=None, work_type=None):
    start, stop = dates(now, first, last)
    labels = classification.catalog()
    if project and project != classification.UNCLASSIFIED and project not in labels['projects']:
        raise ValueError('Unknown project filter')
    if work_type and work_type != classification.UNCLASSIFIED and work_type not in labels['work_types']:
        raise ValueError('Unknown work type filter')
    if subsystem and subsystem != classification.UNCLASSIFIED and not any(
            subsystem in entry['subsystems'] for key, entry in labels['projects'].items() if not project or project == key):
        raise ValueError('Unknown subsystem filter')

    meta = classification.listing(db)
    timelines = defaultdict(list)
    for effort_id, kind, stamp, _ in progress.lifecycle(db):
        at = progress.instant(stamp)
        if at <= now:
            timelines[effort_id].append((kind, at))

    rows = []
    for effort_id, doc in records.effort_docs(db).items():
        tags = meta.get(effort_id) or classification.blank(effort_id)
        if not classification.matches(tags, project, subsystem, work_type):
            continue
        timeline = timelines[effort_id]
        finishes = [at for kind, at in timeline if kind == 'finish']
        first_finish = finishes[0] if finishes else None
        reopened = [at for kind, at in timeline if kind == 'reopen' and first_finish is not None and at >= first_finish]
        reopening = reopened[0] if reopened else None
        created = next((at for kind, at in timeline if kind == 'create'), None)
        imported = any(line.startswith('Inventory goal identity:') for line in doc.get('decisions', []))
        is_open = not doc.get('archived') and doc['status'] in ('active', 'handoff')
        in_period = first_finish is not None and start <= first_finish < stop
        d0 = (now - created).total_seconds() / 86400 if created and not imported else None
        duration = ((first_finish - created).total_seconds() / 86400
                    if not imported and created and first_finish and first_finish >= created else None)
        rows.append({
            'id': effort_id, 'title': doc['title'], 'status': doc['status'], 'archived': bool(doc.get('archived')),
            'is_open': is_open, 'project': tags['project'], 'subsystem': tags['subsystem'],
            'work_type': tags['work_type'], 'classified': classification.complete(tags),
            'in_period': in_period, 'first_completion': first_finish.isoformat() if first_finish else None,
            'month': first_finish.astimezone(progress.EASTERN).strftime('%Y-%m') if in_period else None,
            'elapsed_days': duration, 'open_age_days': d0 if is_open else None,
            'reopen_eligible': bool(in_period and first_finish + REOPEN_WINDOW <= now),
            'reopened_within_30': bool(reopening is not None and reopening <= first_finish + REOPEN_WINDOW),
            'first_reopen': reopening.isoformat() if reopening else None,
            'repeat_completions': sum(start <= at < stop for at in finishes[1:]),
        })
    return {'from': start.date().isoformat(), 'through': (stop.date() - DAY).isoformat(),
            'as_of': now.isoformat(), 'timezone': progress.EASTERN.key, 'rows': rows}


CSV_FIELDS = ('id', 'title', 'project', 'subsystem', 'work_type', 'status', 'archived',
              'first_completion', 'elapsed_days', 'open_age_days', 'reopen_eligible',
              'reopened_within_30', 'first_reopen', 'repeat_completions')


def csv_text(rows):
    out = io.StringIO(newline='')
    writer = csv.DictWriter(out, fieldnames=CSV_FIELDS, extrasaction='ignore')
    writer.writeheader()
    # Spreadsheet apps can execute a formula placed in a CSV cell, including a quoted cell.
    for row in rows:
        title = row['title']
        safe = "'" + title if title.lstrip().startswith(('=', '+', '-', '@')) or title.startswith(('\t', '\r', '\n')) else title
        writer.writerow({**row, 'title': safe})
    return out.getvalue()
