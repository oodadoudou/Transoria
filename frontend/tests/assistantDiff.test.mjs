import assert from 'node:assert/strict';
import test from 'node:test';
import { comparisonParts } from '../src/pages/assistant/comparisonParts.ts';

test('the same context surrounds independent before and after highlights', () => {
  const parts = comparisonParts('📚甲去乙家', '📚丙去丁家', [[1, 2, '丙'], [3, 4, '丁']]);
  assert.deepEqual(parts.map(p => p.before), ['📚', '甲', '去', '乙', '家']);
  assert.deepEqual(parts.map(p => p.after), ['📚', '丙', '去', '丁', '家']);
});

test('one-sided changes and shared surrogate prefixes preserve both readings', () => {
  for (const [before, after] of [['', '说'], ['说', ''], ['😄', '😅']]) {
    const parts = comparisonParts('他' + before + '。', '他' + after + '。');
    assert.deepEqual(parts[1], { before, after });
  }
});

test('long context is trimmed equally on both rows without splitting Unicode characters', () => {
  const text = '📚'.repeat(50);
  const parts = comparisonParts(text + '甲' + text, text + '乙' + text);
  for (const key of ['before', 'after']) {
    assert.equal(parts[0][key], '…' + '📚'.repeat(40));
    assert.equal(parts[2][key], '📚'.repeat(40) + '…');
  }
});
