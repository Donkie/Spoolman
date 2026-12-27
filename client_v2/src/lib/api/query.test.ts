import { describe, expect, it } from 'vitest';
import { allPages, buildCatalogQuery, buildGroupQuery, buildVendorTotalsQuery } from './query';
import type { LibraryState } from '$lib/library/params';

// A filament with no spools is the one you need to re-order, and grouping by
// filament used to drop it entirely — the library then looked fully stocked
// (#1092). Listing them is opt-in (showEmpty), and on top of that the query
// builder has a rule worth pinning down: a filter about SPOOLS (where they are,
// when they were used) is a question an empty filament cannot answer, so the API
// refuses that combination and the client must not send it.
//
// These cases run with showEmpty on unless they say otherwise; the default-off
// behaviour is its own case below.

function state(over: Partial<LibraryState> = {}): LibraryState {
	return {
		view: 'spools',
		selection: null,
		group: 'filament',
		sortKey: 'last_used',
		sortAsc: false,
		filters: [],
		showArchived: false,
		showEmpty: true,
		showLotNumbers: false,
		page: 1,
		pageSize: 20,
		...over
	};
}

describe('buildGroupQuery — includeEmpty', () => {
	it('asks for empty groups when grouping by filament with no filters', () => {
		expect(buildGroupQuery(state()).includeEmpty).toBe(true);
	});

	it('does not ask unless the user turned it on', () => {
		// Off by default: a filament you own none of cannot serve the daily job of
		// finding something to print with, and how many of them there are depends
		// on how big a catalogue the user keeps.
		expect(buildGroupQuery(state({ showEmpty: false })).includeEmpty).toBe(false);
	});

	it('does not ask on any other grouping, which has no empty groups to list', () => {
		for (const group of ['vendor', 'material', 'location'] as const) {
			expect(buildGroupQuery(state({ group })).includeEmpty).toBe(false);
		}
	});

	it('keeps asking under filters the filament itself answers', () => {
		const filters = [
			{ prop: 'filament', value: '4' },
			{ prop: 'material', value: 'PLA' },
			{ prop: 'vendor', value: 'Acme' },
			{ prop: 'direction', value: 'coaxial' },
			{ prop: 'filament.extra.shelf', value: '"A"' },
			{ prop: 'filament.vendor.extra.tier', value: '"gold"' }
		];
		for (const f of filters) {
			expect(buildGroupQuery(state({ filters: [f] })).includeEmpty).toBe(true);
		}
	});

	it('stops asking under a filter about the spools themselves', () => {
		const filters = [
			{ prop: 'location', value: 'Shelf A' },
			{ prop: 'lot', value: 'B12' },
			{ prop: 'last_used', value: '7d' },
			{ prop: 'first_used', value: '7d' },
			{ prop: 'registered', value: '7d' },
			{ prop: 'extra.opened', value: 'true' }
		];
		for (const f of filters) {
			expect(buildGroupQuery(state({ filters: [f] })).includeEmpty).toBe(false);
		}
	});

	it('lets one spool-scoped filter veto a set of filament-scoped ones', () => {
		const filters = [
			{ prop: 'material', value: 'PLA' },
			{ prop: 'location', value: 'Shelf A' }
		];
		expect(buildGroupQuery(state({ filters })).includeEmpty).toBe(false);
	});

	it('still asks when only archived spools are hidden, which is the default view', () => {
		// A filament whose every spool is archived has none to print with, so it
		// belongs in the list for the same reason a filament with no spools does.
		expect(buildGroupQuery(state({ showArchived: false })).includeEmpty).toBe(true);
	});
});

describe('buildGroupQuery — sort', () => {
	const sortOf = (sortKey: string, group: LibraryState['group'] = 'filament', sortAsc = true) =>
		buildGroupQuery(state({ group, sortKey, sortAsc })).sort;

	it('maps aggregate and axis-name sorts', () => {
		expect(sortOf('remaining_weight', 'filament', false)).toEqual([
			{ field: 'group.total_remaining', dir: 'desc' }
		]);
		expect(sortOf('last_used', 'filament', false)).toEqual([{ field: 'group.last_used', dir: 'desc' }]);
		expect(sortOf('filament.name', 'filament', false)).toEqual([{ field: 'group.title', dir: 'desc' }]);
		expect(sortOf('location', 'location', true)).toEqual([{ field: 'group.title', dir: 'asc' }]);
	});

	it('orders groups by filament and manufacturer columns', () => {
		// The group endpoint accepts filament.* and filament.vendor.* fields directly,
		// so selecting those sorts while grouped reorders the groups instead of
		// flattening the view (#1367).
		expect(sortOf('filament.material')).toEqual([{ field: 'filament.material', dir: 'asc' }]);
		expect(sortOf('filament.settings_extruder_temp')).toEqual([
			{ field: 'filament.settings_extruder_temp', dir: 'asc' }
		]);
		expect(sortOf('filament.vendor.name')).toEqual([{ field: 'group.vendor_name', dir: 'asc' }]);
	});

	it('falls back to ascending title for spool-only sorts', () => {
		// Those still sort the spools within each group (see buildScopedSpoolQuery),
		// but cannot rank the groups, so the group order stays alphabetical.
		expect(sortOf('price', 'filament', false)).toEqual([{ field: 'group.title', dir: 'asc' }]);
		expect(sortOf('extra.dryer', 'filament', false)).toEqual([{ field: 'group.title', dir: 'asc' }]);
	});
});

// The catalog sub-views page the group endpoint too, always including the empty
// groups. The order is what holds the filament list's manufacturer sections
// together across pages, so it is pinned down here.
describe('buildCatalogQuery', () => {
	const catalog = (over: Partial<LibraryState> = {}) =>
		state({ view: 'filaments', group: 'vendor', sortKey: 'name', sortAsc: true, showEmpty: false, ...over });

	it('lists every filament, manufacturer first, then by name', () => {
		const q = buildCatalogQuery(catalog({ page: 3, pageSize: 50 }));
		expect(q).toMatchObject({ field: 'filament', includeEmpty: true, preview: true, limit: 50, offset: 100 });
		expect(q.sort).toEqual([
			{ field: 'group.vendor_name', dir: 'asc' },
			{ field: 'group.title', dir: 'asc' }
		]);
	});

	it('drops the manufacturer lead when the list is flat', () => {
		expect(buildCatalogQuery(catalog({ group: 'none', sortAsc: false })).sort).toEqual([
			{ field: 'group.title', dir: 'desc' }
		]);
	});

	it('breaks weight and recency ties by name', () => {
		expect(buildCatalogQuery(catalog({ sortKey: 'remaining_weight', sortAsc: false })).sort).toEqual([
			{ field: 'group.vendor_name', dir: 'asc' },
			{ field: 'group.total_remaining', dir: 'desc' },
			{ field: 'group.title', dir: 'asc' }
		]);
		expect(buildCatalogQuery(catalog({ group: 'none', sortKey: 'last_used' })).sort).toEqual([
			{ field: 'group.last_used', dir: 'asc' },
			{ field: 'group.title', dir: 'asc' }
		]);
	});

	it('pages manufacturers in the manufacturer view', () => {
		const q = buildCatalogQuery(catalog({ view: 'manufacturers', group: 'none' }));
		expect(q).toMatchObject({ field: 'vendor', includeEmpty: true, preview: true });
		expect(q.sort).toEqual([{ field: 'group.title', dir: 'asc' }]);
	});

	it('orders by the fields of the filament and manufacturer, custom ones too', () => {
		const sortOf = (sortKey: string, view: LibraryState['view'] = 'filaments') =>
			buildCatalogQuery(catalog({ view, group: 'none', sortKey, sortAsc: false })).sort[0];
		expect(sortOf('filament.settings_extruder_temp')).toEqual({
			field: 'filament.settings_extruder_temp',
			dir: 'desc'
		});
		expect(sortOf('filament.extra.shelf')).toEqual({ field: 'filament.extra.shelf', dir: 'desc' });
		expect(sortOf('filament.vendor.extra.country', 'manufacturers')).toEqual({
			field: 'filament.vendor.extra.country',
			dir: 'desc'
		});
		expect(sortOf('filament_count', 'manufacturers')).toEqual({ field: 'group.filament_count', dir: 'desc' });
		// A filament's custom field means nothing to a manufacturer, nor a spool's to either.
		expect(sortOf('filament.extra.shelf', 'manufacturers').field).toBe('group.title');
		expect(sortOf('location').field).toBe('group.title');
	});

	it('takes any filter, leaving out the empty ones under a filter about spools', () => {
		// "Which filaments do I have on Shelf A" is a fair question of the catalog,
		// but a filament with no spools isn't anywhere, and the API refuses to say.
		const filters = [{ prop: 'location', value: 'Shelf A' }];
		expect(buildCatalogQuery(catalog({ filters }))).toMatchObject({ includeEmpty: false });
		expect(buildVendorTotalsQuery(catalog({ filters }), ['1'])).toMatchObject({ includeEmpty: false });
		expect(buildCatalogQuery(catalog({ filters: [{ prop: 'material', value: 'PLA' }] }))).toMatchObject({
			includeEmpty: true
		});
	});

	it('narrows the section totals to the manufacturers on the page', () => {
		const filters = [{ prop: 'material', value: 'PLA' }];
		const q = buildVendorTotalsQuery(catalog({ filters, showArchived: true }), ['1', '4']);
		expect(q).toMatchObject({
			field: 'vendor',
			includeEmpty: true,
			allowArchived: true,
			limit: 2,
			offset: 0
		});
		expect(q.filters).toEqual({ material: ['PLA'], vendorId: ['1', '4'] });
	});
});

// The dashboard and the filament inspector used to stop at their first page
// (1000 groups, 100 spools) and show the rest as if it didn't exist.
describe('allPages', () => {
	const rows = Array.from({ length: 25 }, (_, i) => i);
	const pager = (size: number) => {
		const offsets: number[] = [];
		const fetchPage = async (offset: number) => {
			offsets.push(offset);
			return { items: rows.slice(offset, offset + size), total: rows.length };
		};
		return { offsets, fetchPage };
	};

	it('keeps fetching until it has every row', async () => {
		const { offsets, fetchPage } = pager(10);
		expect(await allPages(10, fetchPage)).toEqual(rows);
		expect(offsets).toEqual([0, 10, 20]);
	});

	it('stops after one request when the first page holds everything', async () => {
		const { offsets, fetchPage } = pager(100);
		expect(await allPages(100, fetchPage)).toEqual(rows);
		expect(offsets).toEqual([0]);
	});

	it('stops on an exact multiple without asking for an empty page', async () => {
		const { offsets, fetchPage } = pager(5);
		expect(await allPages(5, fetchPage)).toHaveLength(25);
		expect(offsets).toEqual([0, 5, 10, 15, 20]);
	});
});
