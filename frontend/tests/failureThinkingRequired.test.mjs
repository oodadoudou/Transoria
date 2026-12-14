import assert from 'node:assert/strict';
import test from 'node:test';
import { zh } from '../src/locales/zh.ts';
import { en } from '../src/locales/en.ts';

test('thinking failure guidance uses the model controls in the selected language', () => {
  for (const [messages, labels] of [[zh, ['关', '低', '中', '高']], [en, ['Off', 'Low', 'Medium', 'High']]]) {
    const { off, low, medium, high } = messages.model.thinking;
    assert.deepEqual([off, low, medium, high], labels);
    const { thinkingRequired, thinkingIgnored } = messages.failedSubtasksModal.diagnosis.recommendations;
    for (const hint of [thinkingRequired, thinkingIgnored]) {
      for (const label of [low, medium, high]) assert.ok(hint.includes(label), label);
      if (messages === zh) assert.doesNotMatch(hint, /Off|Low|Medium|High/);
    }
    assert.ok(thinkingIgnored.includes(off));
  }
});
