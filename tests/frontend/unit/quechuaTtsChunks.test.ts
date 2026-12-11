import { describe, expect, it } from 'vitest';
import { splitQuechuaTtsChunks } from '../../../frontend/src/application/legal/use-cases/useSpeech';

describe('splitQuechuaTtsChunks', () => {
  it('divides long legal answers into sentence-aligned chunks under the limit', () => {
    const longAnswer = Array.from(
      { length: 12 },
      (_, i) => `**Ley 30364** nisqapiqa warmikunata amachakuy kamachikuykunam kan (${i}).`,
    ).join(' ');

    const chunks = splitQuechuaTtsChunks(longAnswer, 180);

    expect(chunks.length).toBeGreaterThan(3);
    expect(chunks[0].length).toBeLessThanOrEqual(85);
    for (const chunk of chunks) {
      expect(chunk.length).toBeGreaterThan(0);
      expect(chunk.length).toBeLessThanOrEqual(180);
      expect(chunk).not.toContain('**');
    }
  });

  it('returns empty array for blank input', () => {
    expect(splitQuechuaTtsChunks('   \n\t  ')).toEqual([]);
  });
});
