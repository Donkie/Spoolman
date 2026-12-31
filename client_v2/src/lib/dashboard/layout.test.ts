import { describe, expect, it } from 'vitest';
import { orderNeedsSave } from './layout';

describe('orderNeedsSave', () => {
	it('leaves an unchanged order alone', () => {
		expect(orderNeedsSave([], [])).toBe(false);
		expect(orderNeedsSave(['B', 'Empty', '', 'A'], ['B', 'Empty', '', 'A'])).toBe(false);
	});

	it('saves a new card and a changed order', () => {
		expect(orderNeedsSave([], ['A'])).toBe(true);
		expect(orderNeedsSave(['A', 'B'], ['A', 'B', 'C'])).toBe(true);
		expect(orderNeedsSave(['A', 'B'], ['B', 'A'])).toBe(true);
		expect(orderNeedsSave(['A'], ['', 'A'])).toBe(true);
	});

	it('keeps the place of the unassigned card while it is hidden', () => {
		expect(orderNeedsSave(['B', '', 'A'], ['B', 'A'])).toBe(false);
		expect(orderNeedsSave(['B', '', 'A'], ['B', 'A', 'C'])).toBe(true);
	});
});
