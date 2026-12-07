"""Read-only comparison of a Kleinanzeigen Markdown takeout with the live archive."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

MONTHS = {m: i for i, m in enumerate(
    'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split(), 1)}
HEADER = '| Message Received Date | Message Text |'
SEPARATOR = re.compile(r'^\|\s*:?-+:?\s*\|\s*:?-+:?\s*\|$')
ROW = re.compile(r'^\|\s*([^|]+?)\s*\|(.*)\|\s*$')
STAMP = re.compile(r'(\d{2}) ([A-Za-z]{3}) (\d{2}) (\d{2}):(\d{2}) UTC')


class FormatError(ValueError):
    pass


def parse_date(value):
    match = STAMP.fullmatch(value.strip())
    if not match:
        raise FormatError('Invalid takeout timestamp')
    day, month, year, hour, minute = match.groups()
    try:
        return datetime(2000 + int(year), MONTHS[month], int(day),
                        int(hour), int(minute), tzinfo=timezone.utc)
    except (KeyError, ValueError):
        raise FormatError('Invalid takeout timestamp') from None


def normalize(value):
    # Do not case-fold message content or remove punctuation.
    return ' '.join(unicodedata.normalize('NFC', value).split())


def text_key(value, takeout=False):
    if takeout:
        value = re.sub(r'<br\s*/?>', '\n', value, flags=re.I)
        value = value.replace(r'\|', '|')
    return normalize(value)


@dataclass
class Entry:
    timestamp: datetime
    text: str

    def key(self):
        content = text_key(self.text, takeout=True)
        return (self.timestamp, content) if content else None


@dataclass
class Conversation:
    title: str
    created: datetime
    role: str
    entries: list = field(default_factory=list)


def parse_takeout(path):
    """Fail rather than silently drop unfamiliar rows; preserve duplicates and blanks."""
    blocks = []
    current = None
    header_seen = False
    for line_no, line in enumerate(Path(path).read_text(encoding='utf-8-sig').splitlines(), 1):
        if line.startswith('## Conversation Title: '):
            if current is not None:
                blocks.append(current)
            current = {'title': line.split(': ', 1)[1], 'entries': []}
            header_seen = False
        elif not line.strip() or line.strip() == '---':
            continue
        elif current is None:
            raise FormatError(f'Unexpected content at line {line_no}')
        elif line.startswith('Conversation Creation Date: '):
            current['created'] = parse_date(line.split(': ', 1)[1])
        elif line.startswith('- **Your Role in Conversation**: '):
            current['role'] = line.split(': ', 1)[1].strip().upper()
        elif line.startswith(('- **Your Name**: ', '- **Your Email**: ')) or line == '### Messages':
            continue
        elif line.strip() == HEADER:
            header_seen = True
        elif header_seen and SEPARATOR.fullmatch(line.strip()):
            continue
        elif header_seen and (match := ROW.fullmatch(line)):
            current['entries'].append(Entry(parse_date(match[1]), match[2].strip()))
        else:
            raise FormatError(f'Unexpected content at line {line_no}')
    if current is not None:
        blocks.append(current)
    if not blocks:
        raise FormatError('No conversations found')
    for block in blocks:
        if not {'created','role'} <= block.keys() or block['role'] not in ('BUYER','SELLER'):
            raise FormatError('Missing or unsupported conversation metadata')
    return [Conversation(**block) for block in blocks]


@dataclass
class LiveChat:
    labels: set = field(default_factory=set)
    entries: dict = field(default_factory=lambda: defaultdict(list))


def load_live(db):
    chats = defaultdict(LiveChat)
    invalid = 0
    for cid, mid, meta, payload in db.execute('SELECT chat,id,meta,payload FROM messages'):
        c, m = json.loads(meta), json.loads(payload)
        chat = chats[cid]
        title, role = c.get('ad_title'), c.get('role')
        if isinstance(title, str) and isinstance(role, str):
            chat.labels.add((normalize(title), role.upper()))
        try:
            timestamp = datetime.fromisoformat(m['date'].replace('Z', '+00:00'))
            if timestamp.tzinfo is None:
                raise ValueError()
            timestamp = timestamp.astimezone(timezone.utc).replace(second=0, microsecond=0)
            content = text_key(m['text'])
        except (KeyError, ValueError, TypeError, AttributeError):
            invalid += 1
            continue
        if content:
            chat.entries[(timestamp, content)].append((mid, m.get('direction')))
    return chats, invalid


def chat_candidates(conversations, chats):
    """Gather exact title/role and text/time evidence and reciprocal match counts."""
    candidates = []
    reverse = Counter()
    for c in conversations:
        keys = {e.key() for e in c.entries} - {None}
        label = (normalize(c.title), c.role)
        hits = [cid for cid, chat in chats.items()
                if label in chat.labels and keys.intersection(chat.entries)]
        candidates.append(hits)
        reverse.update(hits)
    return candidates, reverse


def compare(conversations, chats, invalid=0):
    """Only accept unique reciprocal chat matches with exact content/time evidence."""
    candidates, reverse = chat_candidates(conversations, chats)
    stats = Counter({k: 0 for k in (
        'fully_matched_chats', 'partially_matched_chats', 'unmatched_chats',
        'ambiguous_chats', 'matched_messages', 'not_matched_messages',
        'ambiguous_messages', 'empty_messages', 'direction_received',
        'direction_sent', 'direction_unknown')})
    stats.update(takeout_chats=len(conversations),
                 takeout_messages=sum(len(c.entries) for c in conversations),
                 live_chats=len(chats), invalid_live_messages=invalid)
    for c, hits in zip(conversations, candidates):
        keys = Counter(e.key() for e in c.entries)
        stats['empty_messages'] += keys.pop(None, 0)
        if len(hits) != 1 or reverse[hits[0]] != 1:
            if hits:
                stats['ambiguous_chats'] += 1
                stats['ambiguous_messages'] += sum(keys.values())
            else:
                stats['unmatched_chats'] += 1
                stats['not_matched_messages'] += sum(keys.values())
            continue
        matched = 0
        chat = chats[hits[0]]
        for key, n in keys.items():
            live = chat.entries.get(key, [])
            if len(live) == n == 1:
                matched += 1
                direction = live[0][1]
                stats['direction_' + (direction if direction in ('sent','received') else 'unknown')] += 1
            elif live:
                stats['ambiguous_messages'] += n
            else:
                stats['not_matched_messages'] += n
        stats['matched_messages'] += matched
        stats['fully_matched_chats' if matched == len(c.entries) else 'partially_matched_chats'] += 1
    return dict(stats)


def history_plan(conversations, chats):
    """Conservative read-only staging plan. Unknown direction is never inferred."""
    candidates, reverse = chat_candidates(conversations, chats)
    stats = Counter({k: 0 for k in (
        'dsgvo_exact_existing', 'dsgvo_candidate_linked_chat',
        'dsgvo_possible_overlap_same_minute', 'dsgvo_repeated_key',
        'dsgvo_unlinked_chat_rows', 'dsgvo_ambiguous_chat_rows',
        'dsgvo_empty_rows', 'dsgvo_unlinked_chats', 'dsgvo_ambiguous_chats')})
    for c, hits in zip(conversations, candidates):
        linked = len(hits) == 1 and reverse[hits[0]] == 1
        if not linked:
            stats['dsgvo_ambiguous_chats' if hits else 'dsgvo_unlinked_chats'] += 1
        entries = chats[hits[0]].entries if linked else {}
        minutes = {key[0] for key in entries}
        keys = Counter(e.key() for e in c.entries)
        for key, count in keys.items():
            if key is None:
                bucket = 'dsgvo_empty_rows'
            elif not linked:
                bucket = 'dsgvo_ambiguous_chat_rows' if hits else 'dsgvo_unlinked_chat_rows'
            elif count != 1 or len(entries.get(key, [])) > 1:
                bucket = 'dsgvo_repeated_key'
            elif key in entries:
                bucket = 'dsgvo_exact_existing'
            elif key[0] in minutes:
                bucket = 'dsgvo_possible_overlap_same_minute'
            else:
                bucket = 'dsgvo_candidate_linked_chat'
            stats[bucket] += count
    return dict(stats)


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', nargs='?', default='/data/takeout.md')
    parser.add_argument('--dry-run', action='store_true', help='Read-only comparison (default and only mode)')
    parser.add_argument('--db', default='/data/archive.sqlite3', help='Existing archive database')
    args = parser.parse_args(argv)
    try:
        conversations = parse_takeout(args.file)
        # Open the existing DB without creating or migrating it. One SELECT uses
        # a consistent SQLite snapshot even while the background backup runs.
        with sqlite3.connect(Path(args.db).resolve().as_uri() + '?mode=ro', uri=True, timeout=15) as db:
            db.execute('PRAGMA query_only=ON')
            chats, invalid = load_live(db)
            result = compare(conversations, chats, invalid)
    except FormatError as error:
        parser.exit(1, f'Takeout format error: {error}\n')
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, KeyError) as error:
        parser.exit(1, f'Comparison failed ({type(error).__name__}); check file and database paths.\n')
    print('DSGVO comparison (dry-run; no writes)')
    print(json.dumps(result, indent=2))
    return 0
