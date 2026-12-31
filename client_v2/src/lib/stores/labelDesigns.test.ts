import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { LabelDesign } from '$lib/labels/types';

// Stands in for the `label_designs` setting on the server.
let stored: LabelDesign[] | null = null;
let online = true;
let presets: LabelDesign[] = [];

vi.mock('$lib/api/labelDesigns', () => ({
	getDesignsSetting: async () => {
		if (!online) throw new Error('503');
		return { designs: structuredClone(stored ?? []), isSet: stored !== null };
	},
	saveDesigns: async (designs: LabelDesign[]) => {
		if (!online) throw new Error('503');
		stored = JSON.parse(JSON.stringify(designs)) as LabelDesign[];
	}
}));
vi.mock('$lib/labels/migrateV1', () => ({ importV1Presets: async () => presets }));

const { newDesign } = await import('$lib/labels/types');

const design = (id: string, name = id): LabelDesign => ({ ...newDesign(id), name });
const names = (list: LabelDesign[] | null) => list?.map((d) => d.name);

/** A store of its own per test: the module exports one shared instance. */
async function freshStore() {
	vi.resetModules();
	return (await import('./labelDesigns.svelte')).labelDesigns;
}

beforeEach(() => {
	stored = null;
	online = true;
	presets = [];
	vi.spyOn(console, 'error').mockImplementation(() => {});
});

describe('loading', () => {
	it('is not loaded after a failure, and loads on a later try', async () => {
		stored = [design('a'), design('b')];
		online = false;
		const store = await freshStore();
		await store.load();
		expect([store.loaded, store.failed]).toEqual([false, true]);

		online = true;
		await store.load();
		expect([store.loaded, store.failed]).toEqual([true, false]);
		expect(names(store.designs)).toEqual(['a', 'b']);
	});

	it('imports the v1 presets when the setting was never written', async () => {
		presets = [design('old')];
		const store = await freshStore();
		await store.load();
		expect(names(store.designs)).toEqual(['old']);
		expect(names(stored)).toEqual(['old']);
	});

	it('does not write anything for a new user without presets', async () => {
		const store = await freshStore();
		await store.load();
		expect(store.loaded).toBe(true);
		expect(stored).toBeNull();
	});
});

describe('saving after another client changed the designs', () => {
	async function loadedStore() {
		stored = [design('a'), design('b')];
		const store = await freshStore();
		await store.load();
		// The other client edits one design and adds another.
		stored = [design('a', 'a2'), design('b'), design('c')];
		return store;
	}

	it('updates only the design being saved', async () => {
		const store = await loadedStore();
		await store.save(design('b', 'b2'));
		expect(names(stored)).toEqual(['a2', 'b2', 'c']);
		expect(names(store.designs)).toEqual(['a2', 'b2', 'c']);
	});

	it('adds a new design and a copy next to the others', async () => {
		const store = await loadedStore();
		const created = await store.create();
		await store.duplicate('b');
		expect(names(stored)).toEqual(['a2', 'b', 'c', created.name, 'b copy']);
	});

	it('removes only the given design', async () => {
		const store = await loadedStore();
		await store.remove('b');
		expect(names(stored)).toEqual(['a2', 'c']);
	});

	it('keeps both of two changes made at the same time', async () => {
		const store = await loadedStore();
		await Promise.all([store.create(), store.remove('a')]);
		expect(stored?.map((d) => d.id).slice(0, 2)).toEqual(['b', 'c']);
		expect(stored).toHaveLength(3);
	});

	it('changes nothing when the request fails, and works again afterwards', async () => {
		const store = await loadedStore();
		online = false;
		await expect(store.remove('b')).rejects.toThrow();
		expect(names(store.designs)).toEqual(['a', 'b']);

		online = true;
		await store.remove('b');
		expect(names(stored)).toEqual(['a2', 'c']);
	});
});
