import test from 'node:test';
import assert from 'node:assert/strict';
import { buildOutingMemoCandidate } from '../lib/care-event.js';

test('buildOutingMemoCandidate normalizes a non-empty memo without sending it', () => {
  const candidate = buildOutingMemoCandidate({
    eventId: 'synthetic-careready-memo-001',
    outingId: 'so_synthetic-001',
    memo: '  玄関で確認する  ',
    recordedAt: '2035-01-02T10:00:00+09:00',
  });
  assert.deepEqual(candidate, {
    status: 'contract-review-required',
    source: 'careready',
    eventId: 'synthetic-careready-memo-001',
    eventType: 'outing_memo_recorded',
    outingId: 'so_synthetic-001',
    memo: '玄関で確認する',
    recordedAt: '2035-01-02T10:00:00+09:00',
  });
});

test('empty memo is not exported as an event candidate', () => {
  assert.equal(
    buildOutingMemoCandidate({
      eventId: 'synthetic-careready-memo-002',
      outingId: 'so_synthetic-001',
      memo: '   ',
      recordedAt: '2035-01-02T10:00:00+09:00',
    }),
    null,
  );
});

const syntheticInput = {
  eventId: 'demo-event',
  outingId: 'demo-outing',
  memo: 'Example note',
  recordedAt: '2040-01-01T00:00:00Z',
};

test('candidate trims identifiers and the recorded timestamp', () => {
  const candidate = buildOutingMemoCandidate({
    ...syntheticInput,
    eventId: ' demo-event ',
    outingId: ' demo-outing ',
    recordedAt: ' 2040-01-01T00:00:00Z ',
  });
  assert.equal(candidate.eventId, syntheticInput.eventId);
  assert.equal(candidate.outingId, syntheticInput.outingId);
  assert.equal(candidate.recordedAt, syntheticInput.recordedAt);
});

test('candidate accepts a 500-character memo and trims an overlong memo to 500', () => {
  const limit = 'x'.repeat(500);
  for (const memo of [limit, ' ' + limit + 'y ']) {
    assert.equal(buildOutingMemoCandidate({ ...syntheticInput, memo }).memo, limit);
  }
});

for (const [field, invalid, error] of [
  ['eventId', '   ', /^eventId is required$/],
  ['outingId', null, /^outingId is required$/],
  ['memo', 123, /^memo must be a string$/],
  ['recordedAt', '', /^recordedAt is required$/],
]) {
  test(`candidate rejects invalid ${field}`, () => {
    assert.throws(() => buildOutingMemoCandidate({ ...syntheticInput, [field]: invalid }), {
      name: 'TypeError',
      message: error,
    });
  });
}
