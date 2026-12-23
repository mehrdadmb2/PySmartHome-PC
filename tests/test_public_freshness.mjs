import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const source = readFileSync(new URL('../app.js', import.meta.url), 'utf8');
const freshnessStart = source.indexOf('  function getPublicSnapshotFreshness(payload) {');
const safeStart = source.indexOf('  function safeGetPublicSnapshotFreshness(payload) {', freshnessStart);
const renderStart = source.indexOf('  function renderPublicFreshness(payload, freshness) {', safeStart);

assert.notEqual(freshnessStart, -1, 'freshness validator must exist');
assert.notEqual(safeStart, -1, 'safe freshness wrapper must exist');
assert.notEqual(renderStart, -1, 'freshness renderer must exist');

const freshnessSource = source.slice(freshnessStart, safeStart);
const safeSource = source.slice(safeStart, renderStart);
assert.match(freshnessSource, /let message\s*=\s*stateName/);
assert.doesNotMatch(freshnessSource, /const message\s*=\s*stateName/);

const CONFIG = { publicSnapshotFreshSeconds: 8 * 60, publicSnapshotStaleSeconds: 15 * 60 };
const formatDuration = seconds => `${Math.floor(seconds)}s`;
const validators = new Function('CONFIG', 'formatDuration', `${freshnessSource}\n${safeSource}\nreturn { getPublicSnapshotFreshness, safeGetPublicSnapshotFreshness };`)(CONFIG, formatDuration);

const now = new Date().toISOString();
const payload = {
  generated_at: now,
  nodes: {
    esp32_1: { online: true, last_seen: now },
    esp32_s3: { online: true, last_seen: now },
  },
  server: {
    publish_attempt_at: now,
    active_day: '2026-12-23',
    active_day_files: {
      'esp32_1_2026-12-23.csv': { valid: true, rows: 10 },
      'esp32_s3_2026-12-23.csv': { valid: true, rows: 10 },
    },
  },
};

const freshness = validators.getPublicSnapshotFreshness(payload);
assert.equal(freshness.state, 'fresh');
assert.match(freshness.message, /Age is estimated with this browser device clock/);

const failingSafe = new Function('getPublicSnapshotFreshness', `${safeSource}\nreturn safeGetPublicSnapshotFreshness;`)(() => {
  throw new Error('simulated freshness regression');
});
const fallback = failingSafe(payload);
assert.equal(fallback.state, 'unknown');
assert.match(fallback.message, /simulated freshness regression/);

process.stdout.write('Public freshness regression tests passed (mutable message + fail-safe rendering).\n');
