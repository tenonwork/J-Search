// Run the dashboard's real visibility code over the stored-row fixtures.
//
//     node parity_runner.mjs <jobs.json> <keywords.json> <strictness>
//
// Prints one JSON object per job so the Python regression test can compare
// the browser and server rules without duplicating either implementation.

import fs from 'node:fs';

import { lossReason } from '../../../frontend/src/lib/utils.js';

const [jobsPath, keywordsPath, strictness = 'strict'] = process.argv.slice(2);
if (!jobsPath || !keywordsPath) {
  throw new Error('usage: parity_runner.mjs jobs.json keywords.json strictness');
}

const jobs = JSON.parse(fs.readFileSync(jobsPath, 'utf8'));
const keywords = JSON.parse(fs.readFileSync(keywordsPath, 'utf8'));
const filters = {
  exclude: keywords.filter((item) => item.type === 'exclude'),
};

const result = jobs.map((raw) => {
  // The browser receives the read-time score and red flags, which the stored
  // fixture rows keep under their original names.
  const job = {
    ...raw,
    score: raw.stored_score ?? raw.score,
    redFlags: raw.stored_red_flags ?? raw.redFlags,
  };
  const reason = lossReason(job, filters, strictness);
  return { id: job.id, reason, visible: reason === null };
});

process.stdout.write(JSON.stringify(result));
