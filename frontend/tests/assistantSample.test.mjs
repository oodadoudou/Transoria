import assert from 'node:assert/strict';
import test from 'node:test';
import { reviewMode } from '../src/pages/assistant/reviewMode.ts';
import { zh } from '../src/locales/zh.ts';
import { en } from '../src/locales/en.ts';

test('editing or saving the spot check rate still runs a sampled job', () => {
  for (const { assistant: { templates } } of [zh, en]) {
    const { text } = templates.find(t => t.proofread === 'sample');
    assert.match(text.split('\n')[0], /20%/);
    assert.equal(reviewMode(text.replace('20%', '50%'), templates), 'sample');
    assert.equal(reviewMode(text.split('\n')[1], templates), 'sample');
    assert.equal(reviewMode('抽检比例：５０％\n请核查本书。', templates), 'sample');
    assert.equal(reviewMode('Sample rate: 12.5%\nMy saved prompt', templates), 'sample');
    assert.equal(reviewMode(templates.find(t => t.proofread === true).text, templates), true);
    assert.equal(reviewMode('上次抽检比例：50% 的效果怎么样？', templates), false);
  }
});
