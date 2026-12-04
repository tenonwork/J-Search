export function cx(...values) {
  return values.filter(Boolean).join(' ');
}

export function escapeRegExp(value) {
  return String(value).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function skillMatches(text, skill) {
  const needle = String(skill || '').toLowerCase().replace(/\s+/g, ' ').trim();
  if (!needle) return false;
  const haystack = String(text || '').toLowerCase();
  try {
    // ASCII lookarounds, matching the Python scorer. JavaScript \b and \w are
    // ASCII here, but an explicit class keeps punctuation terms in step.
    return new RegExp(`(?:^|[^A-Za-z0-9_])${escapeRegExp(needle)}(?![A-Za-z0-9_])`).test(
      haystack,
    );
  } catch {
    return haystack.includes(needle);
  }
}

export function jobText(job) {
  const body = job?.teaser ? '' : job?.desc || '';
  return `${job?.title || ''} ${body}`.trim().toLowerCase();
}

export function titleText(job) {
  return String(job?.title || '').toLowerCase();
}

export function keywordText(job, matchScope) {
  return String(matchScope || '').toLowerCase() === 'title'
    ? titleText(job)
    : jobText(job);
}

export function enabledValues(filters, type) {
  return (filters[type] || []).filter((item) => item.enabled).map((item) => item.value);
}

export function lossReason(job, filters, strictness) {
  // A red flag is the policy reason even when a hide keyword also matches, so
  // the strict rule stays legible for roles that trip both checks.
  const redFlags = job?.redFlags || [];
  if (redFlags.length) {
    if (strictness === 'strict') return `redflag:${redFlags[0]}`;
    if (strictness === 'balanced' && job?.source === 'global') {
      return `redflag:${redFlags[0]}`;
    }
  }

  for (const item of filters?.exclude || []) {
    const keyword = typeof item === 'string' ? item : item?.value;
    if (typeof item !== 'string' && !item?.enabled) continue;
    if (!keyword) continue;
    const scope = typeof item === 'string' ? 'text' : item?.match_scope;
    if (skillMatches(keywordText(job, scope), keyword)) {
      return `exclude:${String(keyword).toLowerCase()}`;
    }
  }

  if (strictness === 'strict') {
    if (job?.source === 'global' && job.score < 10) return 'score:below-10';
    if (job?.source === 'local' && job.score < 3) return 'score:below-3';
  } else if (strictness === 'balanced') {
    if (job?.source === 'global' && job.score < 5) return 'score:below-5';
    if (job?.source === 'local' && job.score < 0) return 'score:below-0';
  }
  return null;
}

export function keywordsForScope(keywords, scope) {
  return keywords?.[scope] || { focus: [], exclude: [] };
}

export function matchingHighlights(job, filters) {
  const text = jobText(job);
  return enabledValues(filters, 'focus').filter((keyword) => skillMatches(text, keyword));
}

export function isFocused(job, filters) {
  return matchingHighlights(job, filters).length > 0;
}

export function passesFilters(job, filters, strictness) {
  return lossReason(job, filters, strictness) === null;
}

export function matchesSearch(job, query) {
  const tokens = String(query || '')
    .toLowerCase()
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (!tokens.length) return true;
  const text = `${job?.company || ''} ${job?.title || ''}`.toLowerCase();
  return tokens.every((token) => text.includes(token));
}

function regionBucket(job) {
  return job?.regionRestricted ? 1 : 0;
}

function scoreValue(job) {
  return Number(job?.score) || 0;
}

function newestValue(job) {
  const id = Number(job?.id);
  return Number.isFinite(id) ? id : 0;
}

export function sortJobs(jobs, sortOrder) {
  const sorted = [...jobs];
  const byRegion = (a, b) => regionBucket(a) - regionBucket(b);

  if (sortOrder === 'lowest') {
    return sorted.sort(
      (a, b) =>
        byRegion(a, b) ||
        scoreValue(a) - scoreValue(b) ||
        newestValue(b) - newestValue(a),
    );
  }
  if (sortOrder === 'newest') {
    return sorted.sort(
      (a, b) => byRegion(a, b) || newestValue(b) - newestValue(a),
    );
  }
  return sorted.sort(
    (a, b) =>
      byRegion(a, b) ||
      scoreValue(b) - scoreValue(a) ||
      newestValue(b) - newestValue(a),
  );
}

export function scoreTone(score) {
  const value = Math.max(0, Math.min(100, Math.round(Number(score) || 0)));
  if (value >= 80) {
    return {
      value,
      color: '#34d399',
      glow: 'rgba(52, 211, 153, 0.35)',
      label: 'Strong',
    };
  }
  if (value >= 50) {
    return {
      value,
      color: '#22d3ee',
      glow: 'rgba(34, 211, 238, 0.35)',
      label: 'Good',
    };
  }
  return {
    value,
    color: '#64748b',
    glow: 'rgba(100, 116, 139, 0.25)',
    label: 'Low',
  };
}

export function pluralize(count, singular, plural = `${singular}s`) {
  return `${count} ${count === 1 ? singular : plural}`;
}
