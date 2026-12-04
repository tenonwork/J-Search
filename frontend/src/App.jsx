import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ArrowUpRight, Download, Layers3, Sparkles } from 'lucide-react';
import Header from './components/Header';
import PreferencesPanel from './components/PreferencesPanel';
import FilterBar from './components/FilterBar';
import JobCard from './components/JobCard';
import JobDrawer from './components/JobDrawer';
import EmptyState from './components/EmptyState';
import KeywordWorkspaceModal from './components/KeywordWorkspaceModal';
import DecisionModal from './components/DecisionModal';
import LocalSourcesModal from './components/LocalSourcesModal';
import ProfileModal from './components/ProfileModal';
import Pagination from './components/Pagination';
import Toast from './components/Toast';
import { api } from './lib/api';
import {
  enabledValues,
  isFocused,
  keywordsForScope,
  lossReason,
  matchingHighlights,
  matchesSearch,
  passesFilters,
  sortJobs,
} from './lib/utils';
import { paginate } from './lib/pagination';

const SOURCE_CREDITS = [
  { name: 'Working Nomads', url: 'https://www.workingnomads.com/' },
  { name: 'Jobicy', url: 'https://jobicy.com/' },
  { name: 'Himalayas', url: 'https://himalayas.app/' },
  { name: 'Remote OK', url: 'https://remoteok.com/' },
  { name: 'We Work Remotely', url: 'https://weworkremotely.com/' },
  { name: 'Hacker News', url: 'https://news.ycombinator.com/' },
];

export default function App({ bootstrap }) {
  const [jobs, setJobs] = useState(Array.isArray(bootstrap.jobs) ? bootstrap.jobs : []);
  const [keywords, setKeywords] = useState({
    global: { focus: [], exclude: [] },
    local: { focus: [], exclude: [] },
  });
  const [tab, setTab] = useState('global');
  const [strictness, setStrictness] = useState('balanced');
  const [sortOrder, setSortOrder] = useState('recommended');
  const [query, setQuery] = useState('');
  const [appliedCount, setAppliedCount] = useState(Number(bootstrap.appliedCount) || 0);
  const [hiddenCount, setHiddenCount] = useState(Number(bootstrap.dismissedCount) || 0);
  const [profiles, setProfiles] = useState(bootstrap.profiles || {});
  const [activeProfiles, setActiveProfiles] = useState(bootstrap.activeProfiles || {});
  const [workspaceScope, setWorkspaceScope] = useState(null);
  const [decisionJob, setDecisionJob] = useState(null);
  const [drawerJob, setDrawerJob] = useState(null);
  const [localOpen, setLocalOpen] = useState(false);
  const [profileOpen, setProfileOpen] = useState(false);
  const [page, setPage] = useState(1);
  const [exporting, setExporting] = useState(null);
  const [toast, setToast] = useState(null);
  const feedRef = useRef(null);

  const notify = useCallback((message, action = null) => {
    setToast({ message, action, key: Date.now() });
  }, []);

  const dismissToast = useCallback(() => setToast(null), []);

  const loadKeywords = useCallback(async () => {
    try {
      const data = await api('/api/keywords');
      setKeywords({
        global: {
          focus: data.global?.focus || [],
          exclude: data.global?.exclude || [],
        },
        local: {
          focus: data.local?.focus || [],
          exclude: data.local?.exclude || [],
        },
      });
    } catch {
      notify('Could not load keywords');
    }
  }, [notify]);

  useEffect(() => {
    loadKeywords();
  }, [loadKeywords]);

  const updateCounts = (data) => {
    if (!data) return;
    if (typeof data.applied_count === 'number') setAppliedCount(data.applied_count);
    if (typeof data.dismissed_count === 'number') setHiddenCount(data.dismissed_count);
  };

  const undoDecision = async (job) => {
    try {
      const data = await api('/api/decisions/delete', 'POST', { key: job.key });
      setJobs((current) => (current.some((item) => item.key === job.key) ? current : [...current, job]));
      updateCounts(data);
      notify('Restored to results');
    } catch {
      notify('Could not undo');
    }
  };

  const decide = async (job, status, reason = '', note = '') => {
    try {
      const data = await api('/api/decisions', 'POST', {
        key: job.key,
        status,
        reason,
        note,
        job: {
          title: job.title,
          company: job.company,
          location: job.location,
          url: job.url,
          source: job.source,
          score: job.score,
          profileName: job.profileName,
        },
      });
      setJobs((current) => current.filter((item) => item.key !== job.key));
      setDrawerJob(null);
      updateCounts(data);
      notify(status === 'applied' ? 'Marked as applied' : 'Hidden from results', {
        label: 'Undo',
        handler: () => undoDecision(job),
      });
    } catch {
      notify('Could not save that decision');
    }
  };

  const refreshJobs = async () => {
    try {
      const data = await api(`/api/jobs?strictness=${strictness}`);
      if (Array.isArray(data)) setJobs(data);
    } catch {
      /* Keep the current list if the refresh fails. */
    }
  };

  const loadProfiles = useCallback(async () => {
    try {
      const data = await api('/api/profiles');
      setProfiles(data.profiles || {});
      setActiveProfiles(data.active || {});
    } catch {
      notify('Could not load profiles');
    }
  }, [notify]);

  useEffect(() => {
    loadProfiles();
  }, [loadProfiles]);

  const changeProfile = async (profileId) => {
    if (!profileId || profileId === activeProfiles[tab]?.id) return;
    try {
      const data = await api('/api/profile/active', 'POST', {
        scope: tab,
        profile_id: profileId,
      });
      setProfiles(data.profiles || {});
      setActiveProfiles(data.active || {});
      await refreshJobs();
      notify(`Profile: ${data.active?.[tab]?.name || profileId}`);
    } catch (error) {
      notify(error.message || 'Could not switch profile');
    }
  };

  const handleLocalImported = async () => {
    await refreshJobs();
    setTab('local');
  };

  const submitDismissal = async (reason, note) => {
    if (!reason) {
      notify('Pick a reason first');
      return;
    }
    const job = decisionJob;
    setDecisionJob(null);
    if (job) await decide(job, 'dismissed', reason, note);
  };

  const activeFilters = keywordsForScope(keywords, tab);
  const activeFocus = activeFilters.focus.filter((item) => item.enabled).length;
  const activeExclude = activeFilters.exclude.filter((item) => item.enabled).length;

  const tabCounts = useMemo(
    () => ({
      global: jobs.filter((job) => job.source === 'global').length,
      local: jobs.filter((job) => job.source === 'local').length,
    }),
    [jobs],
  );

  const filteredJobs = useMemo(() => {
    return jobs.filter(
      (job) => job.source === tab && passesFilters(job, activeFilters, strictness),
    );
  }, [jobs, tab, activeFilters, strictness]);

  const visibleJobs = useMemo(() => {
    return sortJobs(
      filteredJobs.filter((job) => matchesSearch(job, query)),
      sortOrder,
    );
  }, [filteredJobs, query, sortOrder]);

  const regionRestrictedCount = useMemo(
    () => visibleJobs.filter((job) => job.regionRestricted).length,
    [visibleJobs],
  );

  const pageData = useMemo(() => paginate(visibleJobs, page), [visibleJobs, page]);
  const restrictedBoundary = useMemo(
    () => visibleJobs.findIndex((job) => job.regionRestricted),
    [visibleJobs],
  );
  const pageOffset = pageData.start ? pageData.start - 1 : 0;
  const dividerIndex =
    restrictedBoundary >= pageOffset ? restrictedBoundary - pageOffset : -1;

  useEffect(() => {
    setPage(1);
  }, [tab, keywords, strictness, sortOrder, query]);

  useEffect(() => {
    if (page > pageData.totalPages) setPage(pageData.totalPages);
  }, [page, pageData.totalPages]);

  const exportResults = async (format) => {
    if (!visibleJobs.length || exporting) return;
    setExporting(format);
    try {
      const response = await fetch('/api/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          format,
          scope: tab,
          strictness,
          sort: sortOrder,
          highlight_keywords: enabledValues(activeFilters, 'focus'),
          jobs: visibleJobs.map((job) => ({
            title: job.title,
            company: job.company,
            location: job.location,
            url: job.url,
            source: job.source,
            score: job.score,
            description: job.desc,
            matches: job.matches || [],
            red_flags: job.redFlags || [],
            highlights: matchingHighlights(job, activeFilters),
            teaser: Boolean(job.teaser),
            profile_id: job.profile_id,
            batch_id: job.batch_id,
            scored_at: job.scored_at,
            fetched_under_profile: job.fetched_under_profile,
            loss_reason: lossReason(job, activeFilters, strictness) || undefined,
          })),
        }),
      });
      if (!response.ok) {
        let message = 'Could not export these results.';
        const isJson = (response.headers.get('content-type') || '').includes('json');
        if (isJson) {
          const data = await response.json();
          message = data.error || message;
        }
        throw new Error(message);
      }
      const blob = await response.blob();
      const disposition = response.headers.get('Content-Disposition') || '';
      const named = disposition.match(/filename="([^"]+)"/);
      const filename = named?.[1] || `jsearch-export.${format === 'docx' ? 'docx' : 'json'}`;
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
    } catch (error) {
      notify(error.message || 'Could not export these results.');
    } finally {
      setExporting(null);
    }
  };

  const goToPage = (next) => {
    const target = Math.min(Math.max(1, Number(next) || 1), pageData.totalPages);
    if (target === pageData.page) return;
    setPage(target);
    const reduceMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    requestAnimationFrame(() => {
      feedRef.current?.scrollIntoView({
        behavior: reduceMotion ? 'auto' : 'smooth',
        block: 'start',
      });
    });
  };

  return (
    <div className="relative min-h-screen overflow-x-hidden">
      <div className="pointer-events-none fixed inset-0 -z-10">
        <div className="absolute inset-0 bg-ink-900" />
        <div className="ambient-grid absolute inset-0 opacity-60" />
        <div className="absolute -left-40 top-[-180px] h-[520px] w-[520px] rounded-full bg-cyan-500/[0.07] blur-[120px]" />
        <div className="absolute left-[45%] top-[-260px] h-[620px] w-[620px] rounded-full bg-blue-600/[0.09] blur-[140px]" />
        <div className="absolute right-[-160px] top-[160px] h-[380px] w-[380px] rounded-full bg-cyan-400/[0.04] blur-[100px]" />
        <div className="absolute bottom-0 left-1/2 h-[300px] w-[700px] -translate-x-1/2 rounded-full bg-blue-700/[0.04] blur-[120px]" />
      </div>

      <main className="relative mx-auto max-w-[1240px] px-4 py-5 sm:px-6 sm:py-7 lg:px-8">
        <Header appliedCount={appliedCount} hiddenCount={hiddenCount} />

        <div className="mt-4 space-y-4">
          <PreferencesPanel
            keywords={keywords}
            activeScope={tab}
            onManageKeywords={setWorkspaceScope}
            onOpenLocalSources={() => setLocalOpen(true)}
            onOpenProfile={() => setProfileOpen(true)}
          />

          <FilterBar
            tab={tab}
            onTabChange={setTab}
            counts={tabCounts}
            strictness={strictness}
            onStrictnessChange={setStrictness}
            sortOrder={sortOrder}
            onSortChange={setSortOrder}
            searchQuery={query}
            onSearchChange={setQuery}
            visibleCount={visibleJobs.length}
            totalVisible={filteredJobs.length}
            profiles={profiles[tab] || []}
            activeProfileId={activeProfiles[tab]?.id || 'custom'}
            onProfileChange={changeProfile}
          />

          <div
            ref={feedRef}
            className="flex scroll-mt-24 flex-wrap items-end justify-between gap-3 px-0.5 pt-1"
          >
            <div>
              <div className="flex items-center gap-2 text-[9px] font-semibold uppercase tracking-[0.24em] text-cyan-300/60">
                <Layers3 className="h-3 w-3" />
                Opportunity feed
              </div>
              <h2 className="mt-1 text-[19px] font-semibold tracking-[-0.025em] text-slate-100">
                {tab === 'global' ? 'Global Results' : 'Local Results'}
              </h2>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-[10px] text-slate-500">
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => exportResults('json')}
                disabled={!visibleJobs.length || Boolean(exporting)}
              >
                <Download className="h-3.5 w-3.5" />
                {exporting === 'json' ? 'Exporting…' : 'Export JSON'}
              </button>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => exportResults('docx')}
                disabled={!visibleJobs.length || Boolean(exporting)}
              >
                <Download className="h-3.5 w-3.5" />
                {exporting === 'docx' ? 'Exporting…' : 'Export Word'}
              </button>
              <Sparkles className="h-3 w-3 text-cyan-300/50" />
              {query.trim() ? (
                <>
                  <span className="tabular-nums">{visibleJobs.length}</span>
                  <span>of</span>
                  <span className="tabular-nums">{filteredJobs.length}</span>
                  result{filteredJobs.length === 1 ? '' : 's'}
                </>
              ) : (
                <>
                  <span className="tabular-nums">{visibleJobs.length}</span>
                  result{visibleJobs.length === 1 ? '' : 's'}
                </>
              )}
              {activeFocus > 0 && (
                <span className="ml-1 hidden rounded-md border border-cyan-400/10 bg-cyan-400/[0.04] px-1.5 py-0.5 text-[9px] text-cyan-300/60 sm:inline">
                  {activeFocus} highlight signals
                </span>
              )}
              {regionRestrictedCount > 0 && (
                <span className="ml-1 hidden rounded-md border border-orange-400/10 bg-orange-500/[0.04] px-1.5 py-0.5 text-[9px] text-orange-200/70 sm:inline">
                  {regionRestrictedCount} region-restricted sorted last
                </span>
              )}
            </div>
          </div>

          {visibleJobs.length ? (
            <div className="space-y-2.5">
              {pageData.items.map((job, index) => (
                <Fragment key={job.key || `${job.source}-${job.url}-${job.title}`}>
                  {index === dividerIndex && (
                    <div className="flex items-center gap-3 px-1 pt-3 text-[9px] font-semibold uppercase tracking-[0.18em] text-orange-200/60">
                      <span className="h-px flex-1 bg-orange-400/10" />
                      Region-restricted roles · sorted last
                      <span className="h-px flex-1 bg-orange-400/10" />
                    </div>
                  )}
                  <JobCard
                    job={job}
                    focused={isFocused(job, activeFilters)}
                    onReview={setDrawerJob}
                    onApplied={(target) => decide(target, 'applied')}
                    onDismiss={setDecisionJob}
                  />
                </Fragment>
              ))}
            </div>
          ) : query.trim() ? (
            <EmptyState
              title={`No jobs match “${query.trim()}”`}
              message="Try a company name, a shorter title, or clear the search to see the full feed again."
              action={
                <button
                  type="button"
                  className="btn btn-secondary btn-sm mt-4"
                  onClick={() => setQuery('')}
                >
                  Clear search
                </button>
              }
            />
          ) : (
            <EmptyState
              title="No roles match this view"
              message="Try a more lenient strictness level, adjust your hide keywords, or run the scrapers to refresh the feed."
            />
          )}

          {visibleJobs.length > 0 && (
            <Pagination
              page={pageData.page}
              totalPages={pageData.totalPages}
              total={pageData.total}
              start={pageData.start}
              end={pageData.end}
              onPageChange={goToPage}
            />
          )}
        </div>

        <footer className="mt-8 border-t border-white/[0.04] py-4 text-[9px] text-slate-700">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="uppercase tracking-[0.18em]">J-Search · Your digital navigator</span>
            <span className="inline-flex items-center gap-1.5">
              Review-gated imports
              <ArrowUpRight className="h-2.5 w-2.5" />
              Local-first
            </span>
          </div>
          <p className="mt-2 leading-relaxed">
            Listings via{' '}
            {SOURCE_CREDITS.map((source, index) => (
              <span key={source.name}>
                <a
                  href={source.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="underline decoration-white/[0.12] underline-offset-2 transition hover:text-slate-400"
                >
                  {source.name}
                </a>
                {index < SOURCE_CREDITS.length - 1 ? ', ' : '. '}
              </span>
            ))}
            Every card links to its original posting.
          </p>
        </footer>
      </main>

      {workspaceScope && (
        <KeywordWorkspaceModal
          defaultScope={workspaceScope}
          onClose={() => setWorkspaceScope(null)}
          onSaved={async () => {
            setWorkspaceScope(null);
            await loadKeywords();
            await loadProfiles();
            await refreshJobs();
            notify('Keyword workspace saved — scores refreshed');
          }}
        />
      )}

      {decisionJob && (
        <DecisionModal
          job={decisionJob}
          onClose={() => setDecisionJob(null)}
          onSubmit={submitDismissal}
        />
      )}

      {localOpen && (
        <LocalSourcesModal
          onClose={() => setLocalOpen(false)}
          notify={notify}
          onImported={handleLocalImported}
        />
      )}

      {profileOpen && (
        <ProfileModal
          strictness={strictness}
          defaultScope={tab}
          onClose={() => setProfileOpen(false)}
        />
      )}

      <JobDrawer
        job={drawerJob}
        onClose={() => setDrawerJob(null)}
        onApplied={(job) => decide(job, 'applied')}
        onDismiss={(job) => {
          setDrawerJob(null);
          setDecisionJob(job);
        }}
      />

      <Toast toast={toast} onDismiss={dismissToast} />
    </div>
  );
}
