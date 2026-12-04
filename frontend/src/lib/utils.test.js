import test from 'node:test';
import assert from 'node:assert/strict';

import { matchesSearch, sortJobs } from './utils.js';

const JOBS = [
  { id: 1, title: 'Open High', company: 'Acme', score: 90, regionRestricted: false },
  { id: 2, title: 'Restricted Low', company: 'Beta', score: 5, regionRestricted: true },
  { id: 3, title: 'Open Low', company: 'Gamma', score: 10, regionRestricted: false },
  { id: 4, title: 'Restricted High', company: 'Delta', score: 99, regionRestricted: true },
];

test('recommended keeps open roles first and orders by displayed score', () => {
  assert.deepEqual(
    sortJobs(JOBS, 'recommended').map((job) => job.id),
    [1, 3, 4, 2],
  );
});

test('lowest keeps open roles first and orders ascending', () => {
  assert.deepEqual(
    sortJobs(JOBS, 'lowest').map((job) => job.id),
    [3, 1, 2, 4],
  );
});

test('newest keeps open roles first and orders by id', () => {
  assert.deepEqual(
    sortJobs(JOBS, 'newest').map((job) => job.id),
    [3, 1, 4, 2],
  );
});

test('sorting does not mutate the input array', () => {
  const input = [...JOBS];
  sortJobs(input, 'recommended');
  assert.deepEqual(input.map((job) => job.id), [1, 2, 3, 4]);
});

test('search matches company and title case-insensitively', () => {
  const job = { title: 'Senior Support Engineer', company: 'Supabase' };
  assert.equal(matchesSearch(job, 'supabase'), true);
  assert.equal(matchesSearch(job, 'SUPPORT'), true);
  assert.equal(matchesSearch(job, 'supabase support'), true);
  assert.equal(matchesSearch(job, 'supabase sales'), false);
});

test('empty or whitespace search matches everything', () => {
  assert.equal(matchesSearch({ title: 'Anything' }, ''), true);
  assert.equal(matchesSearch({ title: 'Anything' }, '   '), true);
});

test('search ignores location', () => {
  const job = {
    title: 'Support Engineer',
    company: 'Supabase',
    location: 'Remote (EMEA)',
  };
  assert.equal(matchesSearch(job, 'emea'), false);
});
