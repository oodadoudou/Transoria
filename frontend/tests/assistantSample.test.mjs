import assert from 'node:assert/strict';
import test from 'node:test';
import { editPrompt, mergePrompts, reviewMode } from '../src/pages/assistant/reviewMode.ts';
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

test('saved shortcuts keep edits, mode and order across a catalog update and locale switch', () => {
  const custom = { label: '我的模板', text: '只看角色称呼' };
  const initial = mergePrompts(zh.assistant.templates, [custom]);
  const ids = initial.map(t => t.template_id);
  assert.deepEqual(ids, ['sample', 'deep', 'glossary', 'names', 'gender', 'residue', 'epub', undefined]);
  assert.deepEqual(ids.slice(0, -1), en.assistant.templates.map(t => t.template_id));
  const saved = editPrompt(editPrompt(initial, 0, { label: '抽三成', text: '抽检比例：30%\n只审称谓' }),
                           1, { label: '细读', text: '仔细校对这本小说' });
  const next = { template_id: 'new', text: 'New prompt', label: 'New' };
  const defaults = [next, ...en.assistant.templates.toReversed()];
  const rows = mergePrompts(defaults, JSON.parse(JSON.stringify(saved)));
  assert.deepEqual(rows.map(t => t.template_id), [...ids, 'new']);
  assert.deepEqual(mergePrompts(defaults, rows), rows);
  assert.equal(rows[0].label, '抽三成');
  assert.equal(rows[0].text, '抽检比例：30%\n只审称谓');
  assert.equal(rows[1].text, '仔细校对这本小说');
  assert.equal(rows[2].text, en.assistant.templates[2].text);
  assert.deepEqual(rows[7], custom);
  assert.equal(reviewMode(rows[0].text, rows), 'sample');
  assert.equal(reviewMode(rows[1].text, rows), true);
  assert.equal(reviewMode('只审称谓还是检查错译？', rows), false);
  const customSample = mergePrompts(defaults, editPrompt(rows, 0, { label: '自选', text: '检查全书抽样' }));
  assert.equal(reviewMode('检查全书抽样', customSample), 'sample');
  assert.equal(reviewMode('检查全书抽样是不是很慢？', customSample), false);
  assert.equal(mergePrompts(defaults, [custom]).at(-1).template_id, 'new');
});
