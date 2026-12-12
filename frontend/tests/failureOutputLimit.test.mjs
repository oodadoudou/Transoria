import assert from 'node:assert/strict';
import test from 'node:test';
import { zh } from '../src/locales/zh.ts';
import { en } from '../src/locales/en.ts';

test('output-truncated failures name the settings that actually shrink replies', () => {
  for (const messages of [zh, en]) {
    const hint = messages.failedSubtasksModal.diagnosis.recommendations.outputLimit;
    assert.ok(hint.includes(messages.glossaryReview.settings.batchSize), 'batch size label');
    assert.ok(hint.includes(messages.model.inputTokenLimit), 'chunk input limit label');
    assert.ok(hint.includes(messages.model.outputTokenLimit), 'output token limit label');
  }
  assert.equal(zh.failedSubtasksModal.failureTypes.outputLimit, '输出被截断');
});

test('older chapter reviews show counts and localized errors without tool instructions', async () => {
  const { legacyReviewBatch, reviewFailureReason } = await import('../src/components/failureType.ts');
  const error = "Provider returned finish_reason='length' for model 'test'.";
  const evidence = "reviewed 280/400 segments (1/1:1 to 1/1:400)\nFindings are already saved. Do not resubmit them.\n"
    + "failed requests: 6; first: 1/1:61: " + error + "\n1/1:1 [name] reason";
  const batch = legacyReviewBatch(evidence);
  assert.deepEqual(batch, { reviewed: 280, total: 400, failed: 6, error });
  assert.equal(legacyReviewBatch('Error: missing book'), undefined);
  for (const { assistant } of [zh, en]) {
    assert.equal(reviewFailureReason(batch.error, assistant), assistant.jobOutputLimit);
    assert.equal(reviewFailureReason("finish_reason='max_tokens'", assistant), assistant.jobOutputLimit);
    assert.equal(reviewFailureReason("finish_reason='content_filter'", assistant), assistant.jobFilteredReply);
  }
});
