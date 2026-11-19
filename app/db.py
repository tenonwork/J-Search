import sqlite3
import json
import secrets
from datetime import datetime, timezone
from urllib.parse import urlparse, urlunparse

from .normalization import normalize_job
from .paths import DB_PATH

DEFAULT_KEYWORDS = {
    "focus": ["react", "typescript", "python", "postgres", "supabase"],
    "exclude": ["senior", "lead", "manager", "architect"],
}

KEYWORD_SCOPES = ('global', 'local')
KEYWORD_TYPES = ('focus', 'exclude', 'score')
KEYWORD_MATCH_SCOPES = ('text', 'title')
DEFAULT_KEYWORD_MATCH_SCOPE = 'text'
# One-time migration for the hide keywords that were matching body prose.
# These ten terms are title-level role signals; every other row keeps "text".
KEYWORD_MATCH_SCOPE_TITLE_TERMS = (
    'senior',
    'director',
    'staff',
    'head of',
    'vp of',
    'recruiter',
    'inbound',
    'customer support',
    'machine learning engineer',
    'security engineer',
)
KEYWORD_MATCH_SCOPE_MIGRATION_SETTING = 'keyword_match_scope_migration'
# Follow-up migration: seed title-level role signals that never existed in the
# keyword table. These are visibility-only rows (empty weight group), so they
# hide matching titles without changing any job's score.
KEYWORD_TITLE_EXCLUDE_TERMS = (
    'tech lead',
    'support specialist',
    'engineering lead',
)
KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING = 'keyword_title_exclude_migration'
KEYWORD_WEIGHT_GROUPS = (
    'core_skills',
    'ai_skills',
    'good_matches',
    'pos_skills',
    'dealbreakers',
)
MAX_KEYWORD_LENGTH = 60
MAX_KEYWORDS_PER_SCOPE = 400
KEYWORD_WORKSPACE_VERSION = 2
KEYWORD_WORKSPACE_VERSION_SETTING = 'keyword_workspace_version'

LOCAL_SITES_SETTING = "local_sites"
MAX_LOCAL_SITES = 50

DISCOVERY_QUERIES_SETTING = "discovery_queries"
MAX_DISCOVERY_QUERIES = 50
MAX_DISCOVERY_QUERY_LENGTH = 120

# Seeded once, additively, by seed_discovery_queries(). Existing user queries
# always come first and are never overwritten or removed.
DEFAULT_DISCOVERY_QUERIES = (
    # Core
    "software developer jobs Nairobi",
    "full stack developer jobs Nairobi",
    "react native developer jobs Kenya",
    "mobile app developer jobs Nairobi",
    "typescript developer jobs Nairobi",
    "systems developer jobs Kenya",
    "web developer contract Nairobi",
    "pos systems developer Kenya",
    "ai engineer jobs Nairobi",
    "integration engineer jobs Kenya",
    # Adjacent
    "it support officer jobs Nairobi",
    "ict officer jobs Nairobi",
    "systems administrator jobs Nairobi",
    "technical support engineer jobs Kenya",
    "implementation specialist jobs Nairobi",
    # Wide
    "ict trainer jobs Nairobi",
    "coding instructor jobs Kenya",
    "it instructor tvet jobs Kenya",
    "python trainer Nairobi",
    "part time ict lecturer Nairobi",
)

ACTIVE_PROFILE_SETTING = "active_profile"
LATEST_BATCH_SETTING = "latest_batch"

DEFAULT_LOCAL_SITES = (
    {
        "url": "https://www.co-opbank.co.ke/career_tax/co-op-bank/",
        "label": "Co-operative Bank of Kenya",
        "enabled": True,
    },
)


def get_conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _table_columns(path, table):
    """Existing table columns, or None when the table does not exist."""
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(path)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                return None
            return {
                row[1]
                for row in conn.execute(f'PRAGMA table_info({table})').fetchall()
            }
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return None


def _backup_before_migration(migrations):
    """Copy the live database before additive column changes.

    ``migrations`` is a sequence of ``(existing_columns, new_columns)`` pairs.
    A ``None`` existing set means the table does not exist yet, so there is
    nothing to back up for it. Only called when at least one existing table is
    missing a new column. Uses SQLite's backup API so the copy is consistent.
    """
    missing = any(
        existing is not None and (set(new_columns) - set(existing))
        for existing, new_columns in migrations
    )
    if not missing:
        return None
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')
    backup_path = DB_PATH.with_name(f'{DB_PATH.name}.bak-{stamp}')
    if backup_path.exists():
        backup_path = DB_PATH.with_name(
            f'{DB_PATH.name}.bak-{stamp}-{secrets.token_hex(2)}'
        )
    source = sqlite3.connect(DB_PATH)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    print(f'[DB] Backup before schema migration -> {backup_path}')
    return backup_path


def normalize_keyword_value(value):
    """Normalise one keyword for storage and matching."""
    if not isinstance(value, str):
        return ''
    value = " ".join(value.lower().split()).strip(" ,;:")
    return value[:MAX_KEYWORD_LENGTH]


def normalize_keyword_match_scope(value, default=DEFAULT_KEYWORD_MATCH_SCOPE):
    """Return a valid match scope; unknown and empty values fall back."""
    scope = str(value or '').strip().lower()
    return scope if scope in KEYWORD_MATCH_SCOPES else default


def _default_scoring_lists():
    from .job_dashboard import DEFAULT_SCORING_CONFIG
    return {
        field: [
            normalize_keyword_value(value)
            for value in DEFAULT_SCORING_CONFIG.get(field, [])
            if normalize_keyword_value(value)
        ]
        for field in KEYWORD_WEIGHT_GROUPS
    }


def _weight_by_field(profile):
    from .job_dashboard import DEFAULT_SCORING_CONFIG, WEIGHT_GROUPS
    profile = profile if isinstance(profile, dict) else {}
    result = {}
    for group in WEIGHT_GROUPS:
        field = group.get('list_field')
        if not field:
            continue
        try:
            result[field] = int(
                profile.get(group['key'], DEFAULT_SCORING_CONFIG.get(group['key'], 0))
            )
        except (TypeError, ValueError):
            result[field] = int(DEFAULT_SCORING_CONFIG.get(group['key'], 0))
    return result


def _weights_from_profile(profile):
    from .job_dashboard import DEFAULT_SCORING_CONFIG, WEIGHT_GROUPS
    profile = profile if isinstance(profile, dict) else {}
    weights = {}
    for group in WEIGHT_GROUPS:
        key = group['key']
        try:
            weights[key] = int(
                profile.get(key, DEFAULT_SCORING_CONFIG.get(key, 0))
            )
        except (TypeError, ValueError):
            weights[key] = int(DEFAULT_SCORING_CONFIG.get(key, 0))
    return weights


def _pick_weight_group(value, lists, weights):
    """Pick one weight for a keyword when legacy data has duplicates.

    Keeps the group with the largest absolute weight; ties follow the
    canonical group order so the result is deterministic.
    """
    candidates = [
        field for field in KEYWORD_WEIGHT_GROUPS
        if value in lists.get(field, ())
    ]
    if not candidates:
        return ''
    return max(
        candidates,
        key=lambda field: (
            abs(weights.get(field, 0)),
            -KEYWORD_WEIGHT_GROUPS.index(field),
        ),
    )


def _keyword_columns(c):
    return {row['name'] for row in c.execute('PRAGMA table_info(keywords)').fetchall()}


def _keyword_unique_keys(c):
    keys = []
    for index in c.execute('PRAGMA index_list(keywords)').fetchall():
        if not index['unique']:
            continue
        name = index['name'].replace('"', '""')
        columns = [
            row['name']
            for row in c.execute(f'PRAGMA index_info("{name}")').fetchall()
        ]
        keys.append(columns)
    return keys


def _is_workspace_schema(c):
    columns = _keyword_columns(c)
    if 'scope' not in columns or 'weight_group' not in columns:
        return False
    return ['scope', 'value'] in _keyword_unique_keys(c)


def _create_keywords_table(c):
    c.execute('''CREATE TABLE IF NOT EXISTS keywords(
        id INTEGER PRIMARY KEY,
        scope TEXT NOT NULL DEFAULT 'global',
        value TEXT NOT NULL,
        weight_group TEXT NOT NULL DEFAULT '',
        type TEXT NOT NULL DEFAULT 'focus',
        enabled INTEGER NOT NULL DEFAULT 1,
        match_scope TEXT NOT NULL DEFAULT 'text',
        UNIQUE(scope, value)
    )''')


def _get_setting_raw(c, key, default=None):
    row = c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row['value'])
    except Exception:
        return default


def _set_setting_raw(c, key, value):
    c.execute('''INSERT INTO settings(key, value, updated_at) VALUES(?,?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at''',
        (key, json.dumps(value), _now_iso()))


def _read_legacy_keyword_rows(c):
    columns = _keyword_columns(c)
    if not columns or 'value' not in columns:
        return []
    rows = []
    for row in c.execute('SELECT * FROM keywords').fetchall():
        data = dict(row)
        kw_type = str(data.get('type') or 'focus').strip().lower()
        if kw_type not in ('focus', 'exclude'):
            continue
        value = normalize_keyword_value(data.get('value'))
        if not value:
            continue
        rows.append({
            'type': kw_type,
            'value': value,
            'enabled': bool(data.get('enabled', 1)),
        })
    return rows


def _normalise_list(values, fallback=()):
    if not isinstance(values, (list, tuple)):
        values = fallback
    out = []
    seen = set()
    for value in values:
        value = normalize_keyword_value(value)
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
        if len(out) >= 60:
            break
    return out


def _scoring_lists_from_profile(profile):
    defaults = _default_scoring_lists()
    lists = {}
    for field in KEYWORD_WEIGHT_GROUPS:
        raw = profile.get(field) if isinstance(profile, dict) else None
        lists[field] = _normalise_list(raw, defaults.get(field, []))
    return lists


def _workspace_seed_rows(legacy_rows, scoring_lists, weights_by_field):
    row_map = {}
    for item in legacy_rows:
        value = item['value']
        current = row_map.get(value)
        if current is None:
            row_map[value] = {
                'type': item['type'],
                'enabled': bool(item.get('enabled', True)),
            }
            continue
        if item['type'] == 'exclude':
            current['type'] = 'exclude'
            current['enabled'] = bool(item.get('enabled', True))
        elif current['type'] != 'exclude':
            current['enabled'] = current['enabled'] or bool(item.get('enabled', True))

    list_sets = {
        field: set(_normalise_list(values))
        for field, values in scoring_lists.items()
    }
    for field in KEYWORD_WEIGHT_GROUPS:
        for value in list_sets[field]:
            row_map.setdefault(value, {'type': 'score', 'enabled': True})

    rows = []
    for value in sorted(row_map):
        item = row_map[value]
        rows.append({
            'value': value,
            'weight_group': _pick_weight_group(value, list_sets, weights_by_field),
            'type': item['type'],
            'enabled': bool(item.get('enabled', True)),
        })
    return rows


def _default_legacy_rows():
    rows = []
    for kw_type, values in DEFAULT_KEYWORDS.items():
        for value in values:
            value = normalize_keyword_value(value)
            if value:
                rows.append({
                    'type': kw_type,
                    'value': value,
                    'enabled': True,
                })
    return rows


def _seed_workspace(c):
    profile = _get_setting_raw(c, 'scoring_profile', {})
    profile = profile if isinstance(profile, dict) else {}
    legacy_rows = _read_legacy_keyword_rows(c)
    if not legacy_rows:
        legacy_rows = _default_legacy_rows()
    lists = _scoring_lists_from_profile(profile)
    rows = _workspace_seed_rows(legacy_rows, lists, _weight_by_field(profile))
    c.executemany('''INSERT OR IGNORE INTO keywords(
            scope, value, weight_group, type, enabled)
        VALUES(?,?,?,?,?)''', [
        (scope, row['value'], row['weight_group'], row['type'],
         1 if row['enabled'] else 0)
        for scope in KEYWORD_SCOPES
        for row in rows
    ])
    _set_setting_raw(c, 'scoring_profile', _weights_from_profile(profile))
    return rows


def _ensure_keyword_workspace(c):
    version = _get_setting_raw(c, KEYWORD_WORKSPACE_VERSION_SETTING)
    if _is_workspace_schema(c):
        if version == KEYWORD_WORKSPACE_VERSION:
            return
        count = c.execute('SELECT COUNT(*) AS n FROM keywords').fetchone()['n']
        if count == 0:
            _seed_workspace(c)
        else:
            profile = _get_setting_raw(c, 'scoring_profile', {})
            _set_setting_raw(c, 'scoring_profile', _weights_from_profile(profile))
        _set_setting_raw(c, KEYWORD_WORKSPACE_VERSION_SETTING, KEYWORD_WORKSPACE_VERSION)
        return

    legacy_rows = _read_legacy_keyword_rows(c)
    if not legacy_rows:
        legacy_rows = _default_legacy_rows()
    profile = _get_setting_raw(c, 'scoring_profile', {})
    profile = profile if isinstance(profile, dict) else {}
    lists = _scoring_lists_from_profile(profile)
    rows = _workspace_seed_rows(legacy_rows, lists, _weight_by_field(profile))

    c.execute('ALTER TABLE keywords RENAME TO keywords_legacy')
    _create_keywords_table(c)
    c.executemany('''INSERT OR IGNORE INTO keywords(
            scope, value, weight_group, type, enabled)
        VALUES(?,?,?,?,?)''', [
        (scope, row['value'], row['weight_group'], row['type'],
         1 if row['enabled'] else 0)
        for scope in KEYWORD_SCOPES
        for row in rows
    ])
    c.execute('DROP TABLE keywords_legacy')
    _set_setting_raw(c, 'scoring_profile', _weights_from_profile(profile))
    _set_setting_raw(c, KEYWORD_WORKSPACE_VERSION_SETTING, KEYWORD_WORKSPACE_VERSION)


def _keyword_match_scope_rows(c, target_scope):
    """Rows the one-time scope migration would change, with their old scope."""
    placeholders = ','.join('?' for _ in KEYWORD_MATCH_SCOPE_TITLE_TERMS)
    rows = c.execute(
        f'''SELECT id, scope, value, type, enabled, match_scope
            FROM keywords
            WHERE scope='global' AND type='exclude' AND enabled=1
              AND value IN ({placeholders}) AND match_scope != ?
            ORDER BY value''',
        (*KEYWORD_MATCH_SCOPE_TITLE_TERMS, target_scope),
    ).fetchall()
    return [{
        'id': row['id'],
        'scope': row['scope'],
        'value': row['value'],
        'type': row['type'],
        'enabled': bool(row['enabled']),
        'from': row['match_scope'],
        'to': target_scope,
    } for row in rows]


def _set_keyword_match_scopes(c, rows, target_scope):
    for row in rows:
        c.execute(
            'UPDATE keywords SET match_scope=? WHERE id=?',
            (target_scope, row['id']),
        )


def _apply_keyword_match_scope_migration(c):
    """One-time: title-scope the ten legacy body-matching hide keywords.

    Any existing marker, applied or reverted, stops the automatic run so a
    restart cannot undo a deliberate manual change.
    """
    state = _get_setting_raw(c, KEYWORD_MATCH_SCOPE_MIGRATION_SETTING)
    if state is not None:
        return []
    rows = _keyword_match_scope_rows(c, 'title')
    _set_keyword_match_scopes(c, rows, 'title')
    _set_setting_raw(c, KEYWORD_MATCH_SCOPE_MIGRATION_SETTING, {
        'state': 'applied',
        'rows': rows,
    })
    return rows


def migrate_keyword_match_scopes(revert=False, force=False):
    """Apply (default) or revert the one-time match_scope migration.

    Returns the rows changed. Reverting only touches the ten migrated values,
    so unrelated manual title scopes are left alone.
    """
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        state = _get_setting_raw(c, KEYWORD_MATCH_SCOPE_MIGRATION_SETTING)
        wanted = 'reverted' if revert else 'applied'
        if not force and isinstance(state, dict) \
                and state.get('state') == wanted:
            return []
        rows = _keyword_match_scope_rows(c, 'text' if revert else 'title')
        _set_keyword_match_scopes(c, rows, 'text' if revert else 'title')
        _set_setting_raw(c, KEYWORD_MATCH_SCOPE_MIGRATION_SETTING, {
            'state': 'reverted' if revert else 'applied',
            'rows': rows,
        })
        conn.commit()
        return rows
    finally:
        conn.close()


def _keyword_title_exclude_rows(c):
    """Seeded title-exclude rows in the keyword table, keyed by value."""
    placeholders = ','.join('?' for _ in KEYWORD_TITLE_EXCLUDE_TERMS)
    rows = c.execute(
        f'''SELECT id, scope, value, type, enabled, match_scope, weight_group
            FROM keywords
            WHERE scope='global' AND value IN ({placeholders})
            ORDER BY value''',
        KEYWORD_TITLE_EXCLUDE_TERMS,
    ).fetchall()
    return {row['value']: row for row in rows}


def _write_keyword_title_excludes(c, state):
    """Add or re-enable the seeded rows without touching pre-existing ones.

    Returns ``(changed, owned, skipped)``. ``owned`` is the marker's complete
    row list, so an explicit revert can only disable rows this migration
    created. ``skipped`` records terms that already existed under some other
    type, group or scope state and were deliberately left alone.
    """
    previous = {
        row['id']: dict(row)
        for row in ((state or {}).get('rows') or [])
        if isinstance(row, dict) and row.get('id') is not None
    }
    skipped = list((state or {}).get('skipped') or [])
    changed = []
    owned = dict(previous)
    existing = _keyword_title_exclude_rows(c)
    live_ids = {row['id'] for row in existing.values()}

    for value in KEYWORD_TITLE_EXCLUDE_TERMS:
        row = existing.get(value)
        if row is None:
            c.execute(
                '''INSERT INTO keywords(
                       scope, value, weight_group, type, enabled, match_scope)
                   VALUES('global', ?, '', 'exclude', 1, 'title')''',
                (value,),
            )
            record = {
                'id': c.lastrowid,
                'scope': 'global',
                'value': value,
                'type': 'exclude',
                'enabled': True,
                'match_scope': 'title',
                'action': 'added',
                'from': 'absent',
                'to': 'enabled',
            }
            changed.append(record)
            owned[record['id']] = record
            live_ids.add(record['id'])
            continue

        if row['id'] in previous:
            # Re-apply after an explicit revert: enable our own row again.
            if not row['enabled'] or row['type'] != 'exclude' \
                    or row['match_scope'] != 'title':
                c.execute(
                    '''UPDATE keywords
                       SET enabled=1, type='exclude', match_scope='title'
                       WHERE id=?''',
                    (row['id'],),
                )
                record = {
                    'id': row['id'],
                    'scope': 'global',
                    'value': value,
                    'type': 'exclude',
                    'enabled': True,
                    'match_scope': 'title',
                    'action': 're-enabled',
                    'from': 'disabled',
                    'to': 'enabled',
                }
                changed.append(record)
                owned[row['id']] = record
            continue

        # A row for this term already existed before the migration. Never
        # overwrite it, and never disable it during a revert.
        if value not in skipped:
            skipped.append(value)

    return (
        changed,
        [row for row in owned.values() if row['id'] in live_ids],
        sorted(skipped),
    )


def _apply_keyword_title_exclude_migration(c):
    """One-time: seed the three title-scoped, visibility-only hide rows.

    Any existing marker, applied or reverted, stops the automatic run so a
    restart cannot undo a deliberate manual change.
    """
    state = _get_setting_raw(c, KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING)
    if state is not None:
        return []
    changed, owned, skipped = _write_keyword_title_excludes(c, state)
    _set_setting_raw(c, KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING, {
        'state': 'applied',
        'rows': owned,
        'skipped': skipped,
    })
    return changed


def migrate_keyword_title_excludes(revert=False, force=False):
    """Apply (default) or revert the seeded title-scoped excludes.

    Returns the rows changed. Reverting only disables rows recorded by this
    migration, so a pre-existing keyword and every other row are left alone.
    """
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        state = _get_setting_raw(c, KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING)
        if revert:
            if not force and isinstance(state, dict) \
                    and state.get('state') == 'reverted':
                return []
            changed = []
            for row in (state or {}).get('rows') or []:
                current = c.execute(
                    '''SELECT id, value, enabled, match_scope
                       FROM keywords WHERE id=?''',
                    (row['id'],),
                ).fetchone()
                if not current or not current['enabled']:
                    continue
                c.execute(
                    'UPDATE keywords SET enabled=0 WHERE id=?',
                    (current['id'],),
                )
                changed.append({
                    'id': current['id'],
                    'scope': 'global',
                    'value': current['value'],
                    'type': 'exclude',
                    'enabled': False,
                    'match_scope': current['match_scope'],
                    'action': 'disabled',
                    'from': 'enabled',
                    'to': 'disabled',
                })
            _set_setting_raw(c, KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING, {
                'state': 'reverted',
                'rows': (state or {}).get('rows') or [],
                'skipped': (state or {}).get('skipped') or [],
            })
            conn.commit()
            return changed

        if not force and isinstance(state, dict) \
                and state.get('state') == 'applied':
            return []
        changed, owned, skipped = _write_keyword_title_excludes(c, state)
        _set_setting_raw(c, KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING, {
            'state': 'applied',
            'rows': owned,
            'skipped': skipped,
        })
        conn.commit()
        return changed
    finally:
        conn.close()


def init_db():
    new_job_columns = ('batch_id', 'fetched_under_profile', 'origin')
    new_decision_columns = ('profile_name',)
    new_detail_columns = ('attempts',)
    new_keyword_columns = ('match_scope',)
    existing_job_columns = _table_columns(DB_PATH, 'jobs')
    existing_decision_columns = _table_columns(DB_PATH, 'decisions')
    existing_detail_columns = _table_columns(DB_PATH, 'local_detail_cache')
    existing_keyword_columns = _table_columns(DB_PATH, 'keywords')
    _backup_before_migration((
        (existing_job_columns, new_job_columns),
        (existing_decision_columns, new_decision_columns),
        (existing_detail_columns, new_detail_columns),
        (existing_keyword_columns, new_keyword_columns),
    ))

    conn = get_conn()
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT ''
    )''')
    _create_keywords_table(c)
    _ensure_keyword_workspace(c)
    keyword_columns = {
        row['name'] for row in c.execute('PRAGMA table_info(keywords)').fetchall()
    }
    if 'match_scope' not in keyword_columns:
        c.execute(
            "ALTER TABLE keywords ADD COLUMN match_scope TEXT NOT NULL DEFAULT 'text'"
        )
    scope_rows = _apply_keyword_match_scope_migration(c)
    if scope_rows:
        print(
            '[DB] match_scope text -> title: '
            + ', '.join(
                f"{row['value']} (id {row['id']})" for row in scope_rows
            )
        )
    title_exclude_rows = _apply_keyword_title_exclude_migration(c)
    if title_exclude_rows:
        print(
            '[DB] title-scoped exclude added: '
            + ', '.join(
                f"{row['value']} (id {row['id']})"
                for row in title_exclude_rows
            )
        )
    c.execute('CREATE INDEX IF NOT EXISTS idx_keywords_scope_type ON keywords(scope, type)')
    c.execute('''CREATE TABLE IF NOT EXISTS jobs(
        id INTEGER PRIMARY KEY,
        title TEXT,
        company TEXT,
        location TEXT,
        url TEXT UNIQUE,
        description TEXT,
        source TEXT,
        score INTEGER,
        matches TEXT,
        redflags TEXT,
        fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        batch_id TEXT,
        fetched_under_profile TEXT,
        posted_at TEXT NOT NULL DEFAULT '',
        expires_at TEXT NOT NULL DEFAULT ''
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS decisions(
        job_key TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        company TEXT NOT NULL DEFAULT '',
        location TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '',
        score INTEGER NOT NULL DEFAULT 0,
        profile_name TEXT NOT NULL DEFAULT '',
        applied_at TEXT,
        created_at TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS local_detail_cache(
        url TEXT PRIMARY KEY,
        description TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS batch_stats(
        batch_id TEXT NOT NULL,
        source TEXT NOT NULL,
        fetched INTEGER NOT NULL DEFAULT 0,
        kept INTEGER NOT NULL DEFAULT 0,
        strict INTEGER NOT NULL DEFAULT 0,
        redflag INTEGER NOT NULL DEFAULT 0,
        below10 INTEGER NOT NULL DEFAULT 0,
        dropped_expired INTEGER NOT NULL DEFAULT 0,
        dropped_age INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(batch_id, source)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS hn_snapshots(
        thread_id TEXT PRIMARY KEY,
        title TEXT NOT NULL DEFAULT '',
        thread_url TEXT NOT NULL DEFAULT '',
        fetched_at TEXT NOT NULL DEFAULT '',
        job_count INTEGER NOT NULL DEFAULT 0,
        jobs_json TEXT NOT NULL DEFAULT '[]'
    )''')
    detail_columns = {
        row['name']
        for row in c.execute('PRAGMA table_info(local_detail_cache)').fetchall()
    }
    if 'attempts' not in detail_columns:
        c.execute(
            'ALTER TABLE local_detail_cache '
            'ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0'
        )
        c.execute(
            "UPDATE local_detail_cache SET attempts=1 WHERE status='failed'"
        )
    c.execute('CREATE INDEX IF NOT EXISTS idx_decisions_status ON decisions(status)')
    job_columns = {row['name'] for row in c.execute('PRAGMA table_info(jobs)').fetchall()}
    if 'teaser' not in job_columns:
        c.execute('ALTER TABLE jobs ADD COLUMN teaser INTEGER NOT NULL DEFAULT 0')
    if 'batch_id' not in job_columns:
        c.execute('ALTER TABLE jobs ADD COLUMN batch_id TEXT')
    if 'fetched_under_profile' not in job_columns:
        c.execute('ALTER TABLE jobs ADD COLUMN fetched_under_profile TEXT')
    if 'origin' not in job_columns:
        c.execute('ALTER TABLE jobs ADD COLUMN origin TEXT')
    if 'posted_at' not in job_columns:
        c.execute("ALTER TABLE jobs ADD COLUMN posted_at TEXT NOT NULL DEFAULT ''")
    if 'expires_at' not in job_columns:
        c.execute("ALTER TABLE jobs ADD COLUMN expires_at TEXT NOT NULL DEFAULT ''")
    stats_columns = {
        row['name']
        for row in c.execute('PRAGMA table_info(batch_stats)').fetchall()
    }
    if 'dropped_expired' not in stats_columns:
        c.execute(
            'ALTER TABLE batch_stats '
            'ADD COLUMN dropped_expired INTEGER NOT NULL DEFAULT 0'
        )
    if 'dropped_age' not in stats_columns:
        c.execute(
            'ALTER TABLE batch_stats '
            'ADD COLUMN dropped_age INTEGER NOT NULL DEFAULT 0'
        )
    decision_columns = {row['name'] for row in c.execute('PRAGMA table_info(decisions)').fetchall()}
    if 'profile_name' not in decision_columns:
        c.execute("ALTER TABLE decisions ADD COLUMN profile_name TEXT NOT NULL DEFAULT ''")
    conn.commit()
    conn.close()


def get_keyword_rows(scope=None):
    """All managed keyword rows, optionally limited to one scope."""
    init_db()
    conn = get_conn()
    c = conn.cursor()
    if scope in KEYWORD_SCOPES:
        c.execute('''SELECT scope, value, weight_group, type, enabled, match_scope
            FROM keywords WHERE scope=? ORDER BY value''', (scope,))
    else:
        c.execute('''SELECT scope, value, weight_group, type, enabled, match_scope
            FROM keywords ORDER BY scope, value''')
    rows = c.fetchall()
    conn.close()
    return [{
        'scope': r['scope'],
        'value': r['value'],
        'weight_group': r['weight_group'] or '',
        'type': r['type'] if r['type'] in KEYWORD_TYPES else 'focus',
        'enabled': bool(r['enabled']),
        'match_scope': normalize_keyword_match_scope(r['match_scope']),
    } for r in rows]


def get_keywords(scope='global'):
    scope = scope if scope in KEYWORD_SCOPES else 'global'
    result = {'focus': [], 'exclude': []}
    for row in get_keyword_rows(scope):
        if row['type'] in result:
            result[row['type']].append({
                'value': row['value'],
                'enabled': row['enabled'],
                'weight_group': row['weight_group'],
                'match_scope': row['match_scope'],
            })
    return result


def get_scoring_lists(scope='global'):
    """Enabled keywords grouped by the weight they feed."""
    scope = scope if scope in KEYWORD_SCOPES else 'global'
    lists = {field: [] for field in KEYWORD_WEIGHT_GROUPS}
    for row in get_keyword_rows(scope):
        if row['enabled'] and row['weight_group'] in lists:
            lists[row['weight_group']].append(row['value'])
    return lists


def get_workspace():
    return {
        'weights': get_scoring_profile() or {},
        'scopes': {scope: get_keyword_rows(scope) for scope in KEYWORD_SCOPES},
    }


def normalize_workspace_rows(rows, scope):
    """Validate and normalise one scope's keyword rows for a full save."""
    if scope not in KEYWORD_SCOPES or not isinstance(rows, (list, tuple)):
        return []
    clean = []
    seen = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        value = normalize_keyword_value(item.get('value'))
        if not value or value in seen:
            continue
        seen.add(value)
        weight_group = str(item.get('weight_group') or '').strip().lower()
        if weight_group not in KEYWORD_WEIGHT_GROUPS:
            weight_group = ''
        kw_type = str(item.get('type') or 'focus').strip().lower()
        if kw_type not in KEYWORD_TYPES:
            kw_type = 'focus'
        if not weight_group and kw_type == 'score':
            kw_type = 'focus'
        clean.append({
            'scope': scope,
            'value': value,
            'weight_group': weight_group,
            'type': kw_type,
            'enabled': bool(item.get('enabled', True)),
            'match_scope': normalize_keyword_match_scope(item.get('match_scope')),
        })
        if len(clean) >= MAX_KEYWORDS_PER_SCOPE:
            break
    return clean


def save_workspace(weights, scopes):
    """Replace both keyword sets and merge the shared weights atomically."""
    from .job_dashboard import WEIGHT_FIELDS, normalize_scoring_profile

    if not isinstance(scopes, dict):
        return False
    incoming = {
        key: value for key, value in (weights or {}).items()
        if key in WEIGHT_FIELDS
    }
    clean_weights = normalize_scoring_profile(incoming)
    if not clean_weights:
        return False

    rows = []
    for scope in KEYWORD_SCOPES:
        rows.extend(normalize_workspace_rows(scopes.get(scope, []), scope))

    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        existing = _get_setting_raw(c, 'scoring_profile', {})
        merged_weights = _weights_from_profile(existing)
        merged_weights.update(clean_weights)
        c.execute('DELETE FROM keywords')
        c.executemany('''INSERT INTO keywords(
                scope, value, weight_group, type, enabled, match_scope)
            VALUES(?,?,?,?,?,?)''', [
            (row['scope'], row['value'], row['weight_group'], row['type'],
             1 if row['enabled'] else 0, row['match_scope'])
            for row in rows
        ])
        _set_setting_raw(c, 'scoring_profile', merged_weights)
        _set_setting_raw(c, KEYWORD_WORKSPACE_VERSION_SETTING, KEYWORD_WORKSPACE_VERSION)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        return False
    finally:
        conn.close()


def add_keyword(kw_type, value, weight_group='', scope='global', match_scope=None):
    if kw_type not in KEYWORD_TYPES:
        return False
    scope = scope if scope in KEYWORD_SCOPES else 'global'
    value = normalize_keyword_value(value)
    if not value:
        return False
    weight_group = weight_group if weight_group in KEYWORD_WEIGHT_GROUPS else ''
    if kw_type == 'score' and not weight_group:
        return False
    # None preserves an existing scope on upsert; new rows default to text.
    scope_value = (
        normalize_keyword_match_scope(match_scope)
        if match_scope is not None else None
    )
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('''INSERT INTO keywords(
                scope, value, weight_group, type, enabled, match_scope)
            VALUES(?,?,?,?,1,COALESCE(?, 'text'))
            ON CONFLICT(scope, value) DO UPDATE SET
                enabled=1,
                type=excluded.type,
                weight_group=CASE
                    WHEN excluded.weight_group != '' THEN excluded.weight_group
                    ELSE keywords.weight_group
                END,
                match_scope=CASE
                    WHEN ? IS NULL THEN keywords.match_scope
                    ELSE excluded.match_scope
                END''', (
            scope, value, weight_group, kw_type, scope_value, scope_value,
        ))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def set_keyword_states(kw_type, states, scope='global'):
    """Persist which keywords are active.

    `states` maps keyword value -> bool. Disabled keywords stay in the table so
    they can be re-enabled later; they are not deleted.
    """
    if kw_type not in KEYWORD_TYPES or not isinstance(states, dict):
        return False
    scope = scope if scope in KEYWORD_SCOPES else 'global'
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        for value, enabled in states.items():
            value = normalize_keyword_value(value)
            if not value:
                continue
            c.execute(
                'UPDATE keywords SET enabled=? WHERE scope=? AND type=? AND value=?',
                (1 if enabled else 0, scope, kw_type, value),
            )
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def delete_keywords(kw_type, values, scope='global'):
    if kw_type not in KEYWORD_TYPES and kw_type != 'all':
        return False
    scope = scope if scope in KEYWORD_SCOPES else 'global'
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        for value in values:
            value = normalize_keyword_value(value)
            if not value:
                continue
            if kw_type == 'all':
                c.execute(
                    'DELETE FROM keywords WHERE scope=? AND value=?',
                    (scope, value),
                )
            else:
                c.execute(
                    'DELETE FROM keywords WHERE scope=? AND type=? AND value=?',
                    (scope, kw_type, value),
                )
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Settings: small JSON documents (scoring profile, candidate profile).
# ---------------------------------------------------------------------------

def get_setting(key, default=None):
    init_db()
    conn = get_conn()
    c = conn.cursor()
    c.execute('SELECT value FROM settings WHERE key=?', (key,))
    row = c.fetchone()
    conn.close()
    if not row:
        return default
    try:
        return json.loads(row['value'])
    except Exception:
        return default


def set_setting(key, value):
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('''INSERT INTO settings(key, value, updated_at) VALUES(?,?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at''',
            (key, json.dumps(value), _now_iso()))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def delete_setting(key):
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('DELETE FROM settings WHERE key=?', (key,))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def get_scoring_profile():
    profile = get_setting('scoring_profile')
    return profile if isinstance(profile, dict) else None


def save_scoring_profile(profile):
    """Persist the shared score weights only; keyword lists live in keywords."""
    from .job_dashboard import WEIGHT_FIELDS

    if not isinstance(profile, dict):
        return False
    weights = {key: profile[key] for key in WEIGHT_FIELDS if key in profile}
    if not weights:
        return False
    return set_setting('scoring_profile', weights)


def _active_profile_map():
    value = get_setting(ACTIVE_PROFILE_SETTING, {})
    return value if isinstance(value, dict) else {}


def get_active_profile_id(scope='global'):
    """Active selector for one scope. Defaults to the Custom workspace."""
    scope = scope if scope in KEYWORD_SCOPES else 'global'
    value = _active_profile_map().get(scope)
    if isinstance(value, str) and value:
        return value[:80]
    return 'custom'


def set_active_profile_id(scope, profile_id):
    if scope not in KEYWORD_SCOPES:
        return False
    if not isinstance(profile_id, str) or not profile_id.strip():
        return False
    active = _active_profile_map()
    active[scope] = profile_id.strip()[:80]
    return set_setting(ACTIVE_PROFILE_SETTING, active)


def get_active_profiles():
    return {scope: get_active_profile_id(scope) for scope in KEYWORD_SCOPES}


def new_batch_id():
    """A sortable, per-run id: UTC timestamp plus a short random suffix."""
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')
    return f'{stamp}-{secrets.token_hex(3)}'


def get_latest_batches():
    value = get_setting(LATEST_BATCH_SETTING, {})
    if not isinstance(value, dict):
        return {}
    return {
        scope: value[scope]
        for scope in KEYWORD_SCOPES
        if isinstance(value.get(scope), str) and value[scope]
    }


def set_latest_batch(source, batch_id):
    if source not in KEYWORD_SCOPES or not isinstance(batch_id, str) or not batch_id:
        return False
    batches = get_latest_batches()
    batches[source] = batch_id
    return set_setting(LATEST_BATCH_SETTING, batches)


def _stat_int(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def save_batch_stats(batch_id, rows):
    """Persist one per-source stats row per batch, additively.

    Re-running the same batch id replaces its rows rather than duplicating
    them. Callers pass dicts with ``source`` plus any of the count fields.
    """
    if not isinstance(batch_id, str) or not batch_id:
        return 0
    init_db()
    conn = get_conn()
    c = conn.cursor()
    saved = 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        source = str(row.get("source") or "").strip()
        if not source:
            continue
        c.execute('''INSERT OR REPLACE INTO batch_stats(
                batch_id, source, fetched, kept, strict, redflag, below10,
                dropped_expired, dropped_age, error)
            VALUES(?,?,?,?,?,?,?,?,?,?)''',
            (batch_id, source, _stat_int(row.get("fetched")),
             _stat_int(row.get("kept")), _stat_int(row.get("strict")),
             _stat_int(row.get("redflag")), _stat_int(row.get("below10")),
             _stat_int(row.get("dropped_expired")),
             _stat_int(row.get("dropped_age")),
             str(row.get("error") or "")))
        saved += 1
    conn.commit()
    conn.close()
    return saved


def get_batch_stats(batch_id=None):
    """Read persisted per-source stats, newest batch first when unfiltered."""
    init_db()
    conn = get_conn()
    c = conn.cursor()
    if batch_id:
        c.execute('''SELECT batch_id, source, fetched, kept, strict, redflag,
                below10, dropped_expired, dropped_age, error, created_at
            FROM batch_stats
            WHERE batch_id=? ORDER BY source''', (batch_id,))
    else:
        c.execute('''SELECT batch_id, source, fetched, kept, strict, redflag,
                below10, dropped_expired, dropped_age, error, created_at
            FROM batch_stats
            ORDER BY batch_id DESC, source''')
    rows = [dict(row) for row in c.fetchall()]
    conn.close()
    return rows


def save_hn_snapshot(thread_id, title, thread_url, jobs, fetched_at=''):
    """Store exactly one parsed snapshot per HN monthly thread."""
    thread_id = str(thread_id or '').strip()
    if not thread_id or not isinstance(jobs, list):
        return False
    init_db()
    conn = get_conn()
    c = conn.cursor()
    c.execute('''INSERT OR REPLACE INTO hn_snapshots(
            thread_id, title, thread_url, fetched_at, job_count, jobs_json)
        VALUES(?,?,?,?,?,?)''', (
        thread_id,
        str(title or ''),
        str(thread_url or ''),
        str(fetched_at or _now_iso()),
        len(jobs),
        json.dumps(jobs),
    ))
    conn.commit()
    conn.close()
    return True


def get_hn_snapshot(thread_id=None):
    """Read one snapshot by thread id, or the newest stored snapshot."""
    init_db()
    conn = get_conn()
    c = conn.cursor()
    if thread_id:
        c.execute('SELECT * FROM hn_snapshots WHERE thread_id=?', (str(thread_id),))
    else:
        c.execute('SELECT * FROM hn_snapshots ORDER BY fetched_at DESC LIMIT 1')
    row = c.fetchone()
    conn.close()
    if row is None:
        return None
    snapshot = dict(row)
    try:
        snapshot['jobs'] = json.loads(snapshot.get('jobs_json') or '[]')
    except (TypeError, ValueError):
        snapshot['jobs'] = []
    return snapshot


def get_hn_snapshots():
    """Snapshot metadata for the settings/status view, newest first."""
    init_db()
    conn = get_conn()
    c = conn.cursor()
    c.execute('''SELECT thread_id, title, thread_url, fetched_at, job_count
        FROM hn_snapshots ORDER BY fetched_at DESC''')
    rows = [dict(row) for row in c.fetchall()]
    conn.close()
    return rows


def get_candidate_profile():
    candidate = get_setting('candidate_profile')
    return candidate if isinstance(candidate, dict) else None


def save_candidate_profile(candidate):
    return set_setting('candidate_profile', candidate)


def _clean_site_url(value):
    """Normalise a watched-source URL, or return an empty string."""
    if not isinstance(value, str):
        return ''
    url = value.strip()
    if not url or len(url) > 1000:
        return ''
    if '://' not in url:
        url = 'https://' + url
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return ''
    if parsed.scheme.lower() not in ('http', 'https'):
        return ''
    if not parsed.netloc or parsed.username or parsed.password:
        return ''
    if port not in (None, 80, 443):
        return ''
    return urlunparse((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        parsed.path or '/',
        '',
        parsed.query,
        '',
    ))


def _site_key(url):
    """Deduplicate sources while ignoring scheme, a leading www and fragments."""
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix('www.')
    path = (parsed.path or '/').rstrip('/')
    return host + path + ('?' + parsed.query if parsed.query else '')


def _site_label_from_url(url):
    host = urlparse(url).netloc.lower().removeprefix('www.')
    return host or 'Local source'


def normalize_local_sites(sites):
    """Return a safe, deduplicated list of watched local career pages."""
    if not isinstance(sites, (list, tuple)):
        return []
    clean = []
    seen = set()
    for item in sites:
        if isinstance(item, str):
            item = {'url': item}
        if not isinstance(item, dict):
            continue
        url = _clean_site_url(item.get('url'))
        if not url:
            continue
        key = _site_key(url)
        if key in seen:
            continue
        seen.add(key)
        label = ' '.join(str(item.get('label') or '').split())[:120]
        clean.append({
            'url': url,
            'label': label or _site_label_from_url(url),
            'enabled': bool(item.get('enabled', True)),
        })
        if len(clean) >= MAX_LOCAL_SITES:
            break
    return clean


def get_local_sites():
    """Watched career pages. The default is returned only before the first save."""
    value = get_setting(LOCAL_SITES_SETTING)
    if value is None:
        return normalize_local_sites(DEFAULT_LOCAL_SITES)
    return normalize_local_sites(value)


def save_local_sites(sites):
    return set_setting(LOCAL_SITES_SETTING, normalize_local_sites(sites))


def normalize_discovery_queries(values):
    """Clean user-defined searches for the local web-search source."""
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        return []
    clean = []
    seen = set()
    for value in values:
        if not isinstance(value, str):
            continue
        value = " ".join(value.split()).strip()
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        clean.append(value[:MAX_DISCOVERY_QUERY_LENGTH])
        if len(clean) >= MAX_DISCOVERY_QUERIES:
            break
    return clean


def get_discovery_queries():
    return normalize_discovery_queries(
        get_setting(DISCOVERY_QUERIES_SETTING, [])
    )


def save_discovery_queries(queries):
    return set_setting(
        DISCOVERY_QUERIES_SETTING,
        normalize_discovery_queries(queries),
    )


def seed_discovery_queries(defaults=None):
    """Add the bundled discovery searches without touching existing ones.

    This is additive and idempotent: existing queries keep their order and
    wording, duplicates are ignored case-insensitively, and a full table is
    left alone. It never writes the career-page watchlist.
    """
    existing = get_discovery_queries()
    before = list(existing)
    seen = {query.casefold() for query in existing}
    added = []
    skipped = []
    for query in normalize_discovery_queries(
        list(defaults) if defaults is not None else list(DEFAULT_DISCOVERY_QUERIES)
    ):
        if query.casefold() in seen:
            continue
        if len(existing) >= MAX_DISCOVERY_QUERIES:
            skipped.append(query)
            continue
        existing.append(query)
        seen.add(query.casefold())
        added.append(query)
    if added:
        save_discovery_queries(existing)
    return {
        'existing': before,
        'added': added,
        'skipped': skipped,
        'queries': get_discovery_queries(),
    }


def get_local_detail_cache():
    """JobsInKenya detail attempts, including the retry counter and last try."""
    init_db()
    conn = get_conn()
    c = conn.cursor()
    c.execute(
        'SELECT url, description, status, attempts, fetched_at '
        'FROM local_detail_cache'
    )
    rows = c.fetchall()
    conn.close()
    return {
        row['url']: {
            'description': row['description'] or '',
            'status': row['status'] or '',
            'attempts': int(row['attempts'] or 0),
            'fetched_at': row['fetched_at'] or '',
        }
        for row in rows
    }


def save_local_detail_entries(entries):
    """Upsert detail results by URL.

    Successes stay permanent. A failed URL can be updated by a later retry,
    but an existing success is never replaced by a failure.
    """
    cleaned = []
    for entry in entries or []:
        if isinstance(entry, dict):
            url = str(entry.get('url') or '').strip()
            description = str(entry.get('description') or '')
            status = str(entry.get('status') or '')
            attempts = entry.get('attempts', 0)
        else:
            try:
                url, description, status = entry
            except (TypeError, ValueError):
                continue
            url = str(url or '').strip()
            description = str(description or '')
            status = str(status or '')
            attempts = 0
        try:
            attempts = max(0, int(attempts or 0))
        except (TypeError, ValueError):
            attempts = 0
        if status == 'failed':
            attempts = max(1, attempts)
        if url:
            cleaned.append((url, description, status, attempts))
    if not cleaned:
        return 0
    init_db()
    conn = get_conn()
    c = conn.cursor()
    changed = 0
    for url, description, status, attempts in cleaned:
        c.execute(
            '''INSERT INTO local_detail_cache(
                   url, description, status, attempts, fetched_at)
               VALUES(?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(url) DO UPDATE SET
                   description=excluded.description,
                   status=excluded.status,
                   attempts=excluded.attempts,
                   fetched_at=CURRENT_TIMESTAMP
               WHERE local_detail_cache.status != 'ok' ''',
            (url, description, status, attempts),
        )
        changed += c.rowcount
    conn.commit()
    conn.close()
    return changed


def get_decision_reason_counts():
    """Dismissal reasons, most common first."""
    init_db()
    conn = get_conn()
    c = conn.cursor()
    c.execute('''SELECT reason, COUNT(*) AS n FROM decisions
        WHERE status='dismissed' AND reason != ''
        GROUP BY reason ORDER BY n DESC''')
    rows = c.fetchall()
    conn.close()
    return {r['reason']: r['n'] for r in rows}


def add_keywords_bulk(kw_type, values, weight_group='', scope='global'):
    """Insert several keywords at once. Returns the number accepted."""
    if kw_type not in ('focus', 'exclude') or not isinstance(values, (list, tuple)):
        return 0
    if isinstance(weight_group, dict):
        group_map = weight_group
        default_group = ''
    else:
        group_map = {}
        default_group = weight_group
    count = 0
    for value in values:
        clean = normalize_keyword_value(value)
        if not clean:
            continue
        group = group_map.get(clean, default_group)
        if add_keyword(kw_type, clean, group, scope):
            count += 1
    return count


def replace_keywords(kw_type, values, weight_group='', scope='global'):
    """Replace one visibility list in one scope. Used by the profile import."""
    if kw_type not in ('focus', 'exclude'):
        return 0
    scope = scope if scope in KEYWORD_SCOPES else 'global'
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('DELETE FROM keywords WHERE scope=? AND type=?', (scope, kw_type))
        conn.commit()
    finally:
        conn.close()
    return add_keywords_bulk(kw_type, values, weight_group, scope)


def _rows_from_profile(profile, focus, exclude):
    """Turn a flat CV proposal into managed keyword rows."""
    from .job_dashboard import WEIGHT_GROUPS

    profile = profile if isinstance(profile, dict) else {}
    weights = _weight_by_field(profile)
    list_sets = {}
    for group in WEIGHT_GROUPS:
        field = group.get('list_field')
        if field:
            list_sets[field] = set(_normalise_list(profile.get(field, [])))
    focus_set = set(_normalise_list(focus))
    exclude_set = set(_normalise_list(exclude))
    values = set(focus_set) | set(exclude_set)
    for field_values in list_sets.values():
        values.update(field_values)

    rows = {}
    for value in values:
        if value in exclude_set:
            kw_type = 'exclude'
        elif value in focus_set:
            kw_type = 'focus'
        else:
            kw_type = 'score'
        rows[value] = {
            'value': value,
            'weight_group': _pick_weight_group(value, list_sets, weights),
            'type': kw_type,
            'enabled': True,
        }
    return rows


def apply_profile_keywords(profile, focus, exclude, mode='add', scopes=('global',)):
    """Merge a CV proposal into one or both keyword sets."""
    scopes = [scope for scope in scopes if scope in KEYWORD_SCOPES]
    if not scopes:
        scopes = ['global']
    rows = _rows_from_profile(profile, focus, exclude)
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        for scope in scopes:
            if mode == 'replace':
                c.execute('DELETE FROM keywords WHERE scope=?', (scope,))
            for row in rows.values():
                c.execute('''INSERT INTO keywords(scope, value, weight_group, type, enabled)
                    VALUES(?,?,?,?,1)
                    ON CONFLICT(scope, value) DO UPDATE SET
                        type=CASE
                            WHEN excluded.type = 'score'
                                 AND keywords.type IN ('focus', 'exclude')
                            THEN keywords.type
                            ELSE excluded.type
                        END,
                        weight_group=CASE
                            WHEN excluded.weight_group != '' THEN excluded.weight_group
                            ELSE keywords.weight_group
                        END,
                        enabled=1''', (
                    scope, row['value'], row['weight_group'], row['type'],
                ))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        return False
    finally:
        conn.close()


def delete_jobs_not_in(source, urls):
    """Drop stored jobs from one source that were not in the latest fetch."""
    urls = [url for url in urls if url]
    if not urls:
        return 0
    init_db()
    conn = get_conn()
    c = conn.cursor()
    placeholders = ','.join('?' for _ in urls)
    c.execute(
        f'DELETE FROM jobs WHERE source=? AND url NOT IN ({placeholders})',
        (source, *urls),
    )
    removed = c.rowcount
    conn.commit()
    conn.close()
    return removed


def _title_only(title, description):
    """True when a description adds nothing beyond the title."""
    title = ' '.join(str(title or '').split()).casefold()
    description = ' '.join(str(description or '').split()).casefold()
    return not description or description == title


def _teaser_flag(job):
    """A row is a teaser when its description adds nothing beyond the title."""
    if job.get('teaser'):
        return 1
    return 1 if _title_only(job.get('title'), job.get('desc')) else 0


def save_jobs(jobs, source, batch_id=None, profile_id=None):
    """Store fetched roles.

    ``INSERT ... ON CONFLICT`` keeps the URL unique and re-stamps the current
    batch/profile metadata on every row a run returned, which is exactly the
    batch_id definition: the most recent run that returned the job. Rows from
    older Local runs that were not returned keep their original values.
    ``fetched_at`` is intentionally not updated, so it records when the URL
    was first seen; the freshness rules use it for undated postings. Known
    posted/expiry timestamps are not erased when a later source response omits
    them.
    """
    init_db()
    conn = get_conn()
    c = conn.cursor()
    for job in jobs:
        try:
            c.execute('''INSERT INTO jobs(
                    title, company, location, url, description, source, score,
                    matches, redflags, teaser, batch_id, fetched_under_profile,
                    origin, posted_at, expires_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(url) DO UPDATE SET
                    title=excluded.title,
                    company=excluded.company,
                    location=excluded.location,
                    description=excluded.description,
                    source=excluded.source,
                    score=excluded.score,
                    matches=excluded.matches,
                    redflags=excluded.redflags,
                    teaser=excluded.teaser,
                    batch_id=excluded.batch_id,
                    fetched_under_profile=excluded.fetched_under_profile,
                    origin=excluded.origin,
                    posted_at=CASE
                        WHEN excluded.posted_at != '' THEN excluded.posted_at
                        ELSE jobs.posted_at
                    END,
                    expires_at=CASE
                        WHEN excluded.expires_at != '' THEN excluded.expires_at
                        ELSE jobs.expires_at
                    END''',
                (job.get('title'), job.get('company'), job.get('location'), job.get('url'),
                 job.get('desc'), source, job.get('score', 0),
                 json.dumps(job.get('matches', [])), json.dumps(job.get('redFlags', [])),
                 _teaser_flag(job),
                 job.get('batch_id') or batch_id,
                 job.get('fetched_under_profile') or profile_id,
                 job.get('origin') or '',
                 job.get('posted_at') or '',
                 job.get('expires_at') or ''))
        except Exception:
            pass
    conn.commit()
    conn.close()


def get_jobs(source=None):
    init_db()
    conn = get_conn()
    c = conn.cursor()
    if source:
        c.execute('SELECT * FROM jobs WHERE source=? ORDER BY score DESC', (source,))
    else:
        c.execute('SELECT * FROM jobs ORDER BY score DESC')
    rows = c.fetchall()
    conn.close()
    result = []
    for r in rows:
        job = normalize_job({
            'title': r['title'],
            'company': r['company'],
            'location': r['location'],
            'desc': r['description'],
        })
        teaser = bool(r['teaser']) if 'teaser' in r.keys() else False
        if _title_only(job['title'], job['desc']):
            teaser = True
        result.append({
            'id': r['id'],
            'title': job['title'],
            'company': job['company'],
            'location': job['location'],
            'url': r['url'],
            'desc': job['desc'],
            'source': r['source'],
            'score': r['score'],
            'matches': json.loads(r['matches'] or '[]'),
            'redFlags': json.loads(r['redflags'] or '[]'),
            'teaser': teaser,
            'batch_id': r['batch_id'] if 'batch_id' in r.keys() else None,
            'fetched_under_profile': (
                r['fetched_under_profile']
                if 'fetched_under_profile' in r.keys() else None
            ),
            'origin': r['origin'] if 'origin' in r.keys() else '',
            'fetched_at': r['fetched_at'] if 'fetched_at' in r.keys() else None,
            'posted_at': r['posted_at'] if 'posted_at' in r.keys() else '',
            'expires_at': r['expires_at'] if 'expires_at' in r.keys() else '',
        })
    return result


# ---------------------------------------------------------------------------
# Decisions: jobs marked as applied for or dismissed.
# ---------------------------------------------------------------------------

DECISION_STATUSES = ('applied', 'dismissed')


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _decision_row(r):
    return {
        'job_key': r['job_key'],
        'status': r['status'],
        'reason': r['reason'] or '',
        'note': r['note'] or '',
        'title': r['title'] or '',
        'company': r['company'] or '',
        'location': r['location'] or '',
        'url': r['url'] or '',
        'source': r['source'] or '',
        'score': r['score'] if r['score'] is not None else 0,
        'profile_name': (r['profile_name'] or '') if 'profile_name' in r.keys() else '',
        'applied_at': r['applied_at'] or '',
        'created_at': r['created_at'] or '',
        'updated_at': r['updated_at'] or '',
    }


def _keyword_scope_cli(argv=None):
    """Inspect, apply or revert the keyword match-scope migrations."""
    import argparse

    parser = argparse.ArgumentParser(
        description='Manage keyword match_scope values and title excludes.'
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        '--revert', nargs='?', const='title-excludes',
        choices=('title-excludes', 'match-scopes', 'all'),
        help=('disable the seeded title-scoped excludes (default), set the ten '
              'migrated global excludes back to text, or revert both'),
    )
    group.add_argument('--status', action='store_true',
                       help='show both migration markers and their exact rows')
    args = parser.parse_args(argv)

    if args.status:
        init_db()
        conn = get_conn()
        try:
            c = conn.cursor()
            scope_state = _get_setting_raw(
                c, KEYWORD_MATCH_SCOPE_MIGRATION_SETTING
            )
            title_state = _get_setting_raw(
                c, KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING
            )
        finally:
            conn.close()
        print(
            'match-scope migration:',
            (scope_state or {}).get('state', 'not applied'),
        )
        for row in (scope_state or {}).get('rows') or []:
            print(
                f"  {row['value']} (id {row['id']}): "
                f"{row['from']} -> {row['to']}"
            )
        print(
            'title-exclude migration:',
            (title_state or {}).get('state', 'not applied'),
        )
        for row in (title_state or {}).get('rows') or []:
            action = f" ({row['action']})" if row.get('action') else ''
            print(
                f"  {row['value']} (id {row['id']}): "
                f"{row['from']} -> {row['to']}{action}"
            )
        for value in (title_state or {}).get('skipped') or []:
            print(f"  {value}: already existed, left untouched")
        return 0

    revert = args.revert is not None
    targets = args.revert or 'all'

    if targets in ('match-scopes', 'all'):
        rows = migrate_keyword_match_scopes(revert=revert)
        action = 'reverted to text' if revert else 'set to title'
        if not rows:
            print('match-scope migration: nothing to change.')
        for row in rows:
            print(
                f"match-scope {row['value']} (id {row['id']}): "
                f"{row['from']} -> {row['to']} ({action})"
            )

    if targets in ('title-excludes', 'all'):
        rows = migrate_keyword_title_excludes(revert=revert)
        action = 'disabled' if revert else 'enabled'
        if not rows:
            print('title-exclude migration: nothing to change.')
        for row in rows:
            print(
                f"title-exclude {row['value']} (id {row['id']}): "
                f"{row['from']} -> {row['to']} ({action})"
            )
    return 0


def set_decision(job_key, status, reason='', note='', snapshot=None):
    """Create or update the decision for a job.

    `snapshot` is the job dict shown in the UI. Copying its display fields here
    keeps the applied/hidden pages working even if the jobs table is refreshed.
    """
    if not job_key or status not in DECISION_STATUSES:
        return False

    init_db()
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('SELECT status, applied_at, created_at FROM decisions WHERE job_key=?', (job_key,))
        existing = c.fetchone()
        now = _now_iso()

        if existing:
            prev_status = existing['status']
            prev_applied_at = existing['applied_at']
            created_at = existing['created_at'] or now
            if status == 'applied':
                applied_at = prev_applied_at if prev_status == 'applied' and prev_applied_at else now
            else:
                applied_at = None
        else:
            created_at = now
            applied_at = now if status == 'applied' else None

        def text(value, limit):
            return str(value or '')[:limit]

        try:
            score = int(snapshot.get('score') or 0)
        except (TypeError, ValueError):
            score = 0

        profile_name = text(
            snapshot.get('profileName') or snapshot.get('profile_name'), 80
        )

        c.execute('''INSERT INTO decisions(
                job_key, status, reason, note, title, company, location, url, source,
                score, profile_name, applied_at, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(job_key) DO UPDATE SET
                status=excluded.status,
                reason=excluded.reason,
                note=excluded.note,
                title=excluded.title,
                company=excluded.company,
                location=excluded.location,
                url=excluded.url,
                source=excluded.source,
                score=excluded.score,
                profile_name=excluded.profile_name,
                applied_at=excluded.applied_at,
                updated_at=excluded.updated_at''',
            (job_key, status, text(reason, 200), text(note, 1000),
             text(snapshot.get('title'), 300), text(snapshot.get('company'), 300),
             text(snapshot.get('location'), 300), text(snapshot.get('url'), 1000),
             text(snapshot.get('source'), 50), score, profile_name, applied_at,
             created_at, now))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def delete_decision(job_key):
    init_db()
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute('DELETE FROM decisions WHERE job_key=?', (job_key,))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def get_decisions(status=None):
    init_db()
    conn = get_conn()
    c = conn.cursor()
    if status == 'applied':
        c.execute('SELECT * FROM decisions WHERE status=? ORDER BY applied_at DESC, updated_at DESC', (status,))
    elif status == 'dismissed':
        c.execute('SELECT * FROM decisions WHERE status=? ORDER BY updated_at DESC', (status,))
    else:
        c.execute('SELECT * FROM decisions ORDER BY updated_at DESC')
    rows = c.fetchall()
    conn.close()
    return [_decision_row(r) for r in rows]


def get_decision(job_key):
    init_db()
    conn = get_conn()
    c = conn.cursor()
    c.execute('SELECT * FROM decisions WHERE job_key=?', (job_key,))
    row = c.fetchone()
    conn.close()
    return _decision_row(row) if row else None


def get_decision_keys():
    init_db()
    conn = get_conn()
    c = conn.cursor()
    c.execute('SELECT job_key FROM decisions')
    rows = c.fetchall()
    conn.close()
    return {r['job_key'] for r in rows}


def get_decision_counts():
    init_db()
    conn = get_conn()
    c = conn.cursor()
    c.execute('SELECT status, COUNT(*) AS n FROM decisions GROUP BY status')
    rows = c.fetchall()
    conn.close()
    counts = {'applied': 0, 'dismissed': 0}
    for r in rows:
        if r['status'] in counts:
            counts[r['status']] = r['n']
    return counts


if __name__ == '__main__':
    raise SystemExit(_keyword_scope_cli())
