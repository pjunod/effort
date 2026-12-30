"""Asks: decisions, approvals, actions and facts a session needs from the user. Design: docs/ASKS_AND_GROUPS.md.

An ask is one validated question with its own record (`A-…`). Validation is strict on purpose: an ask the user
cannot answer at a glance (several questions, a statement with a question mark, choices that do not say what
happens next) is refused with every problem listed, so the asking session fixes it before it reaches the user.
"""
import datetime as dt
import json
import re
import uuid

import records
from records import RecordError

KINDS = ['decision', 'approval', 'action', 'info']
STATUSES = ['open', 'answered', 'defaulted', 'withdrawn', 'superseded']
PENDING = ('open', 'defaulted')  # Both accept an answer; only a blocking open ask needs attention.
ACTION_ANSWERS = [
    {'id': 'done', 'label': 'Done', 'consequence': 'The asking session continues from the finished action.'},
    {'id': 'wont', 'label': "Won't do", 'consequence': 'The asking session plans around it without the action.'},
    {'id': 'agent', 'label': 'You do it', 'consequence': 'The asking session does the action itself.'},
]
QUESTION_LIMIT = 300
CONTEXT_LIMIT = 1200
BLOCKING_WORD_LIMIT = 150  # Everything the user must read to answer a blocking ask.
ONLY_YOU = {  # Why a blocking ask needs the user; anything else the agent decides and records.
    'irreversible': "destroys data or can't practically be undone",
    'outside': 'spends new money, or affects people or public things outside your systems, without prior authorization',
    'scope': 'changes agreed scope or visible product behavior that your instructions do not settle',
    'user-only': 'needs a fact, credential or physical action only you have',
}
LABEL_LIMIT = 80
CONSEQUENCE_LIMIT = 400
ANSWER_LIMIT = 4000
REFERENCE_LIMIT = 10
LEGACY_GRACE = dt.timedelta(days=7)
SYSTEM = {'provider': 'registry', 'key': None, 'label': 'ask lifecycle'}
LEGACY_PATH = 'Continue independent work and defer the part that needs the missing information.'
OPTION_IDS = 'abcd'
STARTERS = {
    'which', 'what', 'whats', "what's", 'when', 'where', 'who', 'whom', 'whose', 'why', 'how',
    'should', 'shall', 'can', 'could', 'may', 'might', 'must', 'will', 'would', 'do', 'does', 'did',
    'is', 'are', 'was', 'were', 'am', 'have', 'has', 'had', 'isnt', "isn't", 'arent', "aren't",
    'doesnt', "doesn't", 'dont', "don't", 'wont', "won't", 'shouldnt', "shouldn't", 'cant', "can't",
    'approve', 'ok', 'okay', 'proceed', 'go', 'any', 'anything', 'prefer', 'want', 'need',
}
QUESTION_WORDS = (r'(?:what|which|when|where|who|whom|whose|why|how|should|shall|can|could|would|will|do|does|did|'
                  r'is|are|was|were|may|might|must|have|has)')
# A second question: "…, and when should I…", "…, should I also…", "… and what is…".
CHAINED = re.compile(r'(?:\b(?:and|also|plus)\s*,?\s+' + QUESTION_WORDS + r'\s+(?:i|we|you)\b)'
                     r'|(?:[,;]\s*(?:and\s+|but\s+)?' + QUESTION_WORDS + r'\s+(?:i|we|you|it|they|this|that|there|the)\b)'
                     r'|(?:\band\s+(?:what|which|when|where|who|why|how)\b)', re.IGNORECASE)
# A statement tacked on after a colon or dash: "OK to merge — I already ran the tests?".
TRAILING_STATEMENT = re.compile(r'(?:[:—–]|\s-\s)\s*(?:i|we|it|this|that|they|there|my|our)\b', re.IGNORECASE)
SUBJECT_START = {'i', 'we', 'it', 'this', 'that', 'these', 'those', 'they', 'there', 'he', 'she', 'my', 'our', 'the'}
ABBREVIATIONS = re.compile(r'\b(?:e\.g|i\.e|etc|vs|approx|incl|no|dr|mr|mrs|ms|st|jr|sr|inc|ltd|co|fig|cf|v)\.', re.IGNORECASE)
URL = re.compile(r'\b[a-z][a-z0-9+.-]*://\S+', re.IGNORECASE)
ACTS = (r'(?:merges?|decides?|approves?|chooses?|confirms?|reviews?|signs?|runs?|answers?|picks?|wants?|prefers?|'
        r'deploys?|redeploys?|opens?|retries|tests?|checks?|must|needs?|should|will|can|has\s+to)')
# The user written in the third person: "the user decides…", "owner merges…" (not "the user profile page").
THIRD_PERSON = re.compile(r'\b(?:the\s+)?(?:user|owner)\s+' + ACTS + r'\b', re.IGNORECASE)
WAITS_ON_USER = re.compile(r'\b(?:the\s+)?(?:user|owner)\s+' + ACTS + r'\b|\b(?:ask|asks|waiting\s+on|wait\s+for)\s+'
                           r'(?:the\s+)?(?:user|owner)\b', re.IGNORECASE)


class AskError(RecordError):
    pass


def new_id():
    return 'A-' + uuid.uuid4().hex[:8].upper()


def names_pattern(names):
    """The user's names as proper nouns: case-sensitive, so a name like Will or May does not match "will"/"may"."""
    names = [n.strip() for n in names or [] if isinstance(n, str) and n.strip()]
    return re.compile(r'\b(?:' + '|'.join(re.escape(n) for n in names) + r')(?:\'s)?\b') if names else None


def mentions_user(text, names, waiting=False):
    """The user in the third person: by a configured name, or as an acting "user"/"owner" ("the user decides…",
    "owner merges…"; with waiting=True also "ask the user"). A name as the first word is a vocative, which is fine."""
    pattern = names_pattern(names)
    words = text.split(maxsplit=1)
    rest = words[1] if len(words) > 1 and not waiting else text
    return bool((WAITS_ON_USER if waiting else THIRD_PERSON).search(text) or (pattern and pattern.search(rest)))


def question_problems(question, kind, names):
    problems = []
    if not isinstance(question, str) or not question.strip():
        return ['question is required']
    q = ' '.join(question.split())
    if '\n' in question.strip():
        problems.append('question must be one line; put background in context')
    if len(q) > QUESTION_LIMIT:
        problems.append(f'question is {len(q)} characters; keep it to {QUESTION_LIMIT} and move background to context')
    if not q.endswith('?'):
        problems.append('question must end with "?" (a statement is not an ask)')
    body = URL.sub('URL', q[:-1] if q.endswith('?') else q)  # A "?" inside a link is not a second question.
    if '?' in body:
        problems.append('question contains more than one "?"; ask one thing per ask (create one ask each)')
    body = ABBREVIATIONS.sub('', body)
    if re.search(r'[.!;]\s+\S', body):
        problems.append('question must be a single sentence; put statements and background in context')
    if CHAINED.search(body):
        problems.append('question asks two things; split it into separate asks')
    if TRAILING_STATEMENT.search(body):
        problems.append('question has a statement after a colon or dash; put that in context')
    if mentions_user(q, names):
        problems.append('address the user directly ("you"), not by name or as "the user"/"the owner"')
    first_word = (q.split() or [''])[0]
    first = re.sub(r'[^a-z\']', '', first_word.lower())
    if kind in ['decision', 'info'] and first not in STARTERS:
        problems.append(f'a {kind} question must start with a question word or auxiliary '
                        f'(which, what, should, can, do, is, will, ok, …), not "{first_word}"')
    if kind in ['approval', 'action'] and first not in STARTERS and first in SUBJECT_START:
        problems.append(f'an {kind} must be a question or a direct request ("Merge PR #12?", "Ok to deploy?"), '
                        f'not a statement starting "{first_word}"')
    return problems


def text_field(value, name, limit, problems, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        problems.append(f'{name} must be non-empty text')
        return None
    value = value.strip()
    if len(value) > limit:
        problems.append(f'{name} is {len(value)} characters; the limit is {limit}')
    return value


def option_ref(options, value):
    """An option by ID or exact label (case-insensitive)."""
    if not isinstance(value, str):
        return None
    for option in options:
        if value.strip().lower() in (option['id'], option['label'].lower()):
            return option
    return None


def reading_words(question, context, options, recommendation, done_when):
    """Words the user reads to answer: everything the inbox shows except the standard action choices."""
    parts = [question, context, done_when]
    for option in options:
        parts += [option['label'], option['consequence']]
    if recommendation:
        parts += [recommendation.get('path'), recommendation['why']]
    return sum(len(part.split()) for part in parts if isinstance(part, str))


def validate(data, names=()):
    """Normalise a create request. Raises AskError listing every problem."""
    if not isinstance(data, dict):
        raise AskError('ask input must be a JSON object')
    allowed = {'kind', 'question', 'context', 'options', 'recommendation', 'blocking', 'default', 'done_when',
               'references', 'supersedes', 'decided', 'expires_at', 'only_you'}
    problems = []
    extra = sorted(set(data) - allowed)
    if extra:
        problems.append('ask does not accept: ' + ', '.join(extra))
    kind = data.get('kind')
    if kind not in KINDS:
        problems.append('kind must be one of: ' + ', '.join(KINDS))
    problems += question_problems(data.get('question'), kind, names)
    context = text_field(data.get('context'), 'context', CONTEXT_LIMIT, problems, required=False)
    if not isinstance(data.get('blocking'), bool):
        problems.append('blocking must be true or false (does your work stop until this is answered?)')
    options = []
    raw = data.get('options')
    if kind in ['decision', 'approval']:
        if not isinstance(raw, list) or not 2 <= len(raw) <= 4:
            problems.append(f'a {kind} needs 2–4 options, each with a label and a consequence')
            raw = raw if isinstance(raw, list) else []
        for index, item in enumerate(raw[:4]):
            if not isinstance(item, dict) or set(item) - {'label', 'consequence'}:
                problems.append(f'option {index + 1} must be an object with only label and consequence')
                continue
            label = text_field(item.get('label'), f'option {index + 1} label', LABEL_LIMIT, problems)
            if label and '?' in label:
                problems.append(f'option {index + 1} label is a question; options are answers')
            consequence = text_field(item.get('consequence'), f'option {index + 1} consequence (what you will do if it is chosen)',
                                     CONSEQUENCE_LIMIT, problems)
            if consequence and len(consequence) < 10:
                problems.append(f'option {index + 1} consequence is too short to say what happens next')
            if label and consequence:
                options.append({'id': OPTION_IDS[index], 'label': label, 'consequence': consequence})
        labels = [o['label'].lower() for o in options]
        if len(set(labels)) != len(labels):
            problems.append('option labels must be distinct')
        if len({o['consequence'].lower() for o in options}) != len(options):
            problems.append('options with the same consequence are not a real choice')
    elif raw not in (None, []):
        problems.append(f'a {kind} ask takes no options' + (' (its answers are done / wont / agent)' if kind == 'action' else ' (it is answered in free text)'))
    if kind == 'action':
        options = [dict(o) for o in ACTION_ANSWERS]
    done_when = None
    if kind == 'action':
        done_when = text_field(data.get('done_when'), 'done_when (what counts as done)', QUESTION_LIMIT, problems)
    elif data.get('done_when') is not None:
        problems.append('done_when is only for action asks')
    recommendation = None
    rec = data.get('recommendation')
    field = 'path' if kind == 'info' else 'option'
    if not isinstance(rec, dict) or set(rec) != {field, 'why'}:
        problems.append(f'recommendation must provide {field} and why')
    else:
        why = text_field(rec['why'], 'recommendation.why', CONSEQUENCE_LIMIT, problems)
        if kind == 'info':
            path = text_field(rec['path'], 'recommendation.path (what to do without the information)',
                              CONSEQUENCE_LIMIT, problems)
            if path and why:
                recommendation = {'path': path, 'why': why}
        else:
            choice = option_ref(options, rec['option'])
            if not choice:
                problems.append('recommendation.option must name one of the options')
            elif kind == 'action' and choice['id'] == 'done':
                problems.append('recommendation for an action must be wont or agent; only the user can report done')
            elif why:
                recommendation = {'option': choice['id'], 'why': why}
    expires = data.get('expires_at')
    default = data.get('default')
    if default is not None:
        if kind == 'info' or not isinstance(default, dict) or set(default) != {'option', 'after'}:
            problems.append('default must be {"option": …, "after": <ISO time>} for a choice-based ask')
        else:
            chosen = option_ref(options, default['option'])
            if not chosen:
                problems.append('default.option must name one of the options')
            elif not recommendation or chosen['id'] != recommendation['option']:
                problems.append('default.option must match recommendation.option')
            if expires is None:
                expires = default['after']
            elif timestamp(expires) != timestamp(default['after']):
                problems.append('default.after must match expires_at')
    at = timestamp(expires)
    if at is None or at <= utc_now():
        problems.append('expires_at must be a future ISO timestamp with a time zone, e.g. 2026-12-02T18:00:00-05:00')
    expires_at = at.isoformat() if at else None
    default = {'after': expires_at, 'option': recommendation['option']} if (
        recommendation and 'option' in recommendation and expires_at) else None
    decided = None
    if data.get('decided') is not None:
        item = data['decided']
        if kind == 'info' or not isinstance(item, dict) or set(item) - {'option', 'why'}:
            problems.append('decided must be {"option": …, "why": …} and is not available for info asks')
        else:
            chosen = option_ref(options, item.get('option'))
            why = text_field(item.get('why'), 'decided.why', CONSEQUENCE_LIMIT, problems)
            if not chosen:
                problems.append('decided.option must name one of the options')
            elif kind == 'action' and chosen['id'] == 'done':
                problems.append('only the user can report done')
            elif why:
                decided = {'option': chosen['id'], 'why': why}
    only_you = data.get('only_you')
    if only_you is not None and (not isinstance(only_you, str) or only_you not in ONLY_YOU):
        problems.append('only_you must be one of: ' + ', '.join(ONLY_YOU))
    if data.get('blocking') is True and data.get('decided') is None:
        if only_you is None:
            problems.append('a blocking ask must set only_you to the reason only the user can answer: '
                            + '; '.join(f'{key} ({why})' for key, why in ONLY_YOU.items())
                            + '. If none applies, decide it yourself and record it with "decided"')
        words = reading_words(data.get('question'), context, [] if kind == 'action' else options, recommendation, done_when)
        if words > BLOCKING_WORD_LIMIT:
            problems.append(f'a blocking ask is {words} words; the limit is {BLOCKING_WORD_LIMIT} across question, context, '
                            'options, recommendation and done_when. Move background to references')
    references = data.get('references', [])
    if not isinstance(references, list) or len(references) > REFERENCE_LIMIT or not all(
            isinstance(r, str) and r.strip() and len(r) <= 500 for r in references):
        problems.append(f'references must be a list of up to {REFERENCE_LIMIT} short strings (URLs, paths, IDs)')
        references = []
    supersedes = data.get('supersedes')
    if supersedes is not None and (not isinstance(supersedes, str) or not re.fullmatch(r'A-[0-9A-F]{8}', supersedes)):
        problems.append('supersedes must be an ask ID (A-…)')
    if problems:
        raise AskError('The ask was not recorded:\n- ' + '\n- '.join(problems))
    return {'kind': kind, 'question': ' '.join(data['question'].split()), 'context': context, 'options': options,
            'recommendation': recommendation, 'blocking': data['blocking'], 'default': default, 'expires_at': expires_at,
            'done_when': done_when, 'references': [r.strip() for r in references], 'supersedes': supersedes,
            'decided': decided, 'only_you': only_you}


def normalised(question):
    return re.sub(r'[^a-z0-9]+', ' ', question.lower()).strip()


def create(ask_id, effort_doc, actor, fields, existing):
    """New ask document. `existing`: the effort's current asks (for duplicate and supersede checks)."""
    if effort_doc.get('archived'):
        raise AskError('Effort is archived; restore it first')
    if effort_doc['status'] == 'complete':
        raise AskError('Effort is complete; reopen it before asking about it')
    same = [a for a in existing if a['status'] in PENDING and normalised(a['question']) == normalised(fields['question'])]
    if same and fields['supersedes'] not in [a['id'] for a in same]:
        raise AskError(f'{same[0]["id"]} already asks this; update it by creating a replacement with "supersedes"')
    replaced = None
    if fields['supersedes']:
        replaced = next((a for a in existing if a['id'] == fields['supersedes']), None)
        if replaced is None:
            raise AskError(f'{fields["supersedes"]} is not an ask on {effort_doc["id"]}')
        if replaced['status'] not in PENDING:
            raise AskError(f'{replaced["id"]} is {replaced["status"]}; only an open or defaulted ask can be superseded')
    stamp = actor_stamp()
    decided = fields.pop('decided')
    doc = {'id': ask_id, 'effort': effort_doc['id'], **fields,
           'asked_by': {'provider': actor['provider'], 'session': actor['key'], 'label': actor['label']},
           'asked_at': stamp, 'status': 'open', 'answer': None, 'decided': None, 'acknowledged': None,
           'withdrawn': None, 'superseded_by': None}
    if decided:
        doc['status'] = 'defaulted'
        doc['decided'] = {**decided, 'at': stamp, 'by': doc['asked_by']}
    others = []
    if replaced:
        replaced['status'] = 'superseded'
        replaced['superseded_by'] = ask_id
        others.append(('asks', replaced, 'superseded'))
    return doc, others


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def actor_stamp():
    return utc_now().isoformat(timespec='seconds')


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result.astimezone(dt.timezone.utc) if result.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def answer(doc, data, who):
    if not isinstance(data, dict) or set(data) - {'option', 'text'}:
        raise AskError('answer takes {"option": …, "text": …}')
    if doc['status'] not in PENDING:
        raise AskError(f'{doc["id"]} is {doc["status"]}; only open or defaulted asks can be answered')
    if past_deadline(doc):
        raise AskError('Stale ask revision: the deadline passed. Reload to see the selected recommendation.')
    text = data.get('text')
    if text is not None:
        if not isinstance(text, str):
            raise AskError('text must be a string')
        text = text.strip() or None
        if text and len(text) > ANSWER_LIMIT:
            raise AskError(f'answer text is limited to {ANSWER_LIMIT} characters')
    option = None
    if doc['kind'] == 'info':
        if data.get('option') is not None:
            raise AskError('an info ask is answered with text only')
        if not text:
            raise AskError('an info ask needs an answer text')
    else:
        option = option_ref(doc['options'], data.get('option'))
        if option is None:
            raise AskError('choose one of: ' + ', '.join(f'{o["id"]} ({o["label"]})' for o in doc['options']))
    decided = doc.get('decided')
    doc['answer'] = {'option': option['id'] if option else None, 'text': text, 'by': who, 'at': actor_stamp(),
                     'overrides': bool(decided and (option is None or option['id'] != decided.get('option')))}
    doc['status'] = 'answered'
    return doc


def proceed(doc, data, actor):
    """Record a choice already made without an answer as a notice."""
    if not isinstance(data, dict) or set(data) - {'option', 'why'}:
        raise AskError('proceed takes {"option": …, "why": …}')
    if doc['status'] != 'open':
        raise AskError(f'{doc["id"]} is {doc["status"]}; only an open ask can be decided without an answer')
    if past_deadline(doc):
        raise AskError('Stale ask revision: the deadline passed. Reload to see the selected recommendation.')
    if doc['kind'] == 'info':
        raise AskError('an info ask follows its recommendation at expiry; withdraw it if it no longer applies')
    option = option_ref(doc['options'], data.get('option'))
    if option is None:
        raise AskError('option must be one of: ' + ', '.join(o['id'] for o in doc['options']))
    if doc['kind'] == 'action' and option['id'] == 'done':
        raise AskError('Only the user can report an action done.')
    why = data.get('why')
    if not isinstance(why, str) or not why.strip():
        raise AskError('why is required: the user reviews this decision later')
    doc['decided'] = {'option': option['id'], 'why': why.strip()[:CONSEQUENCE_LIMIT], 'at': actor_stamp(),
                      'by': {'provider': actor['provider'], 'session': actor['key'], 'label': actor['label']}}
    doc['status'] = 'defaulted'
    return doc


def withdraw(doc, data, actor):
    if not isinstance(data, dict) or set(data) - {'reason'} or not isinstance(data.get('reason'), str) or not data['reason'].strip():
        raise AskError('withdraw takes {"reason": …}')
    if doc['status'] not in PENDING:
        raise AskError(f'{doc["id"]} is {doc["status"]}; only open or defaulted asks can be withdrawn')
    doc['withdrawn'] = {'reason': data['reason'].strip()[:CONSEQUENCE_LIMIT], 'at': actor_stamp(),
                        'by': {'provider': actor['provider'], 'session': actor['key'], 'label': actor['label']}}
    doc['status'] = 'withdrawn'
    return doc


def acknowledge(doc, actor):
    if doc['status'] != 'answered':
        raise AskError(f'{doc["id"]} is {doc["status"]}; only an answered ask is acknowledged')
    if doc.get('acknowledged'):
        raise AskError(f'{doc["id"]} was already acknowledged')
    doc['acknowledged'] = {'at': actor_stamp(), 'provider': actor['provider'], 'session': actor['key'], 'label': actor['label']}
    return doc


# Views ---------------------------------------------------------------------------------------------------

def answer_text(doc):
    a = doc.get('answer') or {}
    text = ', '.join(x for x in [option_label(doc, a['option']) if a.get('option') else None, a.get('text')] if x)
    return text + (' (overrides the decision taken without an answer)' if a.get('overrides') else '')


def option_label(doc, option_id):
    option = next((o for o in doc['options'] if o['id'] == option_id), None)
    return f'{option_id} ({option["label"]})' if option else str(option_id)


def needs_user(doc):
    return doc['status'] == 'open' and bool(doc.get('blocking'))


def blocking_count(number):
    return f'{number} blocking ask{"s" if number != 1 else ""}'


def visible_notice(doc):
    return not needs_user(doc) and (doc['status'] in PENDING or unpicked(doc))


def unpicked(doc):
    return doc['status'] == 'answered' and not (doc.get('acknowledged') or doc.get('closed_with_effort'))


def past_deadline(doc, at=None):
    expires = timestamp(doc.get('expires_at'))
    return doc['status'] == 'open' and expires is not None and (at or utc_now()) >= expires


def recommendation_text(doc, value):
    return value.get('path') or option_label(doc, value.get('option'))


def close_with_effort(db, effort_id, stamp):
    for doc in records.listing(db, 'asks', effort=effort_id):
        _close(db, doc, stamp)


def _close(db, doc, stamp):
    if doc['status'] in PENDING:
        withdraw(doc, {'reason': 'The owning effort was completed.'}, SYSTEM)
    elif not unpicked(doc):
        return False
    doc['closed_with_effort'] = stamp
    records.write(db, 'asks', doc, 'effort-completed', SYSTEM, stamp)
    return True


def _candidates(db, now):
    if not records.has(db, 'asks'):
        return
    rows = db.execute("""
        SELECT a.document, json_extract(e.document, '$.status'), json_type(e.document, '$.archived')
        FROM asks a JOIN efforts e ON e.id=a.effort
        WHERE a.status IN ('open','defaulted') OR
              (a.status='answered' AND json_extract(a.document,'$.acknowledged') IS NULL
               AND json_extract(a.document,'$.closed_with_effort') IS NULL)
    """)
    for body, status, archived in rows:
        doc = json.loads(body)
        if status == 'complete':
            yield doc, 'close'
        elif archived in (None, 'null', 'false') and doc['status'] == 'open':
            if not timestamp(doc.get('expires_at')):
                yield doc, 'legacy'
            elif past_deadline(doc, now):
                yield doc, 'expire'


def _upgrade_legacy(doc, now):
    original = doc.get('default') or {}
    rec = doc.get('recommendation')
    choice = option_ref(doc.get('options', []), original.get('option'))
    if choice and (doc['kind'] != 'action' or choice['id'] != 'done') and (not rec or rec.get('option') != choice['id']):
        rec = {'option': choice['id'], 'why': 'This was the fallback recorded with the original deadline.'}
    if doc['kind'] == 'info':
        rec = {'path': LEGACY_PATH, 'why': 'The original ask had no fallback.'}
    elif doc['kind'] == 'action' and (not rec or rec.get('option') == 'done'):
        rec = {'option': 'agent', 'why': 'The asking session can follow up without assuming the action is done.'}
    if not rec or not (rec.get('path') or option_ref(doc.get('options', []), rec.get('option'))):
        rec = {'path': LEGACY_PATH, 'why': 'The original ask had no valid fallback.'}
    expires = timestamp(original.get('after'))
    if expires is None:
        expires = now + LEGACY_GRACE
    doc.update(recommendation=rec, expires_at=expires.isoformat())
    doc['default'] = {'after': doc['expires_at'], 'option': rec['option']} if rec and 'option' in rec else None


def advance(db, now=None):
    """Apply due transitions. Recheck under the same lock as answers and other writes."""
    now = now or utc_now()
    peek = _candidates(db, now)
    try:
        if next(peek, None) is None:
            return 0
    finally:
        peek.close()
    stamp = now.isoformat()
    db.execute('BEGIN IMMEDIATE')
    try:
        changed = 0
        for doc, mode in list(_candidates(db, now)):
            if mode == 'close':
                changed += _close(db, doc, stamp)
                continue
            if mode == 'legacy':
                _upgrade_legacy(doc, now)
            kind = 'expiry-initialized'
            if past_deadline(doc, now):
                plan = doc['recommendation']
                doc['status'] = 'defaulted'
                doc['decided'] = {**plan, 'at': stamp, 'by': SYSTEM, 'source': 'expiry'}
                kind = 'expired'
            records.write(db, 'asks', doc, kind, SYSTEM, stamp)
            changed += 1
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return changed


def inbox_order(rows):
    """Blocking open asks first, then other open asks, then decisions to review; oldest first within each."""
    rank = {('open', True): 0, ('open', False): 1, ('defaulted', True): 2, ('defaulted', False): 2}
    return sorted(rows, key=lambda a: (rank.get((a['status'], a['blocking']), 3), a['asked_at']))


def describe(doc, efforts=None, full=True):
    effort = (efforts or {}).get(doc['effort'])
    flags = [doc['kind'], doc['status']] + (['blocking'] if doc['blocking'] and doc['status'] == 'open' else [])
    out = [f'{doc["id"]} [{"; ".join(flags)}] {doc["effort"]}' + (f' — {effort["title"]}' if effort else ''),
           '  ' + doc['question']]
    if not full:
        return '\n'.join(out)
    if doc.get('only_you'):
        out.append('  Why you: ' + ONLY_YOU.get(doc['only_you'], doc['only_you']))
    if doc.get('context'):
        out.append('  Context: ' + doc['context'])
    if doc['kind'] == 'action' and doc.get('done_when'):
        out.append('  Done when: ' + doc['done_when'])
    if doc['kind'] in ['decision', 'approval']:
        rec = (doc.get('recommendation') or {}).get('option')
        for option in doc['options']:
            out.append(f'  {option["id"]}) {option["label"]}{" (recommended)" if option["id"] == rec else ""}: {option["consequence"]}')
        if doc.get('recommendation'):
            out.append('  Why recommended: ' + doc['recommendation']['why'])
    if doc.get('recommendation'):
        out.append('  Recommended path: ' + recommendation_text(doc, doc['recommendation']))
    if doc.get('expires_at') and doc['status'] == 'open':
        out.append(f'  Recommendation takes effect at {doc["expires_at"]}')
    if doc.get('decided'):
        picked = doc['decided']
        label = 'Selected at expiry' if picked.get('source') == 'expiry' else 'Decided without an answer'
        out.append(f'  {label}: {recommendation_text(doc, picked)} — {picked["why"]}')
    if doc.get('answer'):
        out.append('  Answer: ' + answer_text(doc))
    if doc.get('references'):
        out.append('  References: ' + ', '.join(doc['references']))
    return '\n'.join(out)


def resume_section(effort_asks):
    """Resume's Asks section and its ATTENTION lines."""
    rows = [a for a in effort_asks if needs_user(a) or visible_notice(a)]
    if not rows:
        return {'items': [], 'warnings': []}, ''
    warnings = []
    for a in rows:
        if unpicked(a):
            warnings.append(f'{a["id"]} was answered: {answer_text(a)}'
                            f'. Act on it, then `effort ask ack {a["id"]} --expect-revision {a["revision"]} …`.')
    lines = ['', '']
    for title, matches in [('Blocking asks', needs_user), ('Notices', visible_notice)]:
        items = [describe(a) for a in rows if matches(a)]
        if items:
            lines += [title + ':', *items]
    lines += ['ATTENTION: ' + w for w in warnings]
    return {'items': rows, 'warnings': warnings}, '\n'.join(lines)


def next_warning(next_text, effort_asks, names):
    """A next action that waits on the user, with nothing recorded as an ask."""
    if not isinstance(next_text, str) or not mentions_user(next_text, names, waiting=True):
        return None
    if any(needs_user(a) for a in effort_asks):
        return None
    return ('The next action waits on the user but the effort has no blocking ask. Record it with `effort ask create` '
            '(one question, with options) so it reaches the asks inbox.')


def message_body(doc):
    return (f'Answer to {doc["id"]} ({doc["effort"]}): {doc["question"]}\n{answer_text(doc)}\n'
            f'Act on it, then run `effort ask ack {doc["id"]} --expect-revision {doc["revision"]}` with your usual flags.')
