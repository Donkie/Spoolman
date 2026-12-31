import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { EntityType, FieldDef } from '$lib/api/fields';

const getFields = vi.fn<(entity: EntityType) => Promise<FieldDef[]>>();
vi.mock('$lib/api/fields', () => ({
	getFields: (entity: EntityType) => getFields(entity),
	setField: vi.fn(),
	deleteField: vi.fn()
}));

/** A fresh store per test: the module exports a singleton that remembers its loads. */
async function freshStore() {
	vi.resetModules();
	return (await import('./fields.svelte')).fields;
}

/** Lets the pending load settle, its cleanup included. */
const settle = () => new Promise((resolve) => setTimeout(resolve));

describe('fields.ensure', () => {
	beforeEach(() => {
		getFields.mockReset();
	});
	afterEach(() => {
		vi.restoreAllMocks();
	});

	it('shares one request between calls made before the answer arrives', async () => {
		let answer!: (list: FieldDef[]) => void;
		getFields.mockReturnValue(new Promise((resolve) => (answer = resolve)));
		const fields = await freshStore();

		fields.ensure('vendor');
		fields.ensure('vendor');
		await settle();
		fields.ensure('vendor');
		expect(getFields).toHaveBeenCalledTimes(1);

		answer([]);
		await settle();
		expect(fields.isLoaded('vendor')).toBe(true);
		fields.ensure('vendor');
		expect(getFields).toHaveBeenCalledTimes(1);
	});

	it('tracks each entity on its own', async () => {
		getFields.mockReturnValue(new Promise(() => {}));
		const fields = await freshStore();

		fields.ensure('spool');
		fields.ensure('filament');
		fields.ensure('spool');
		expect(getFields.mock.calls).toEqual([['spool'], ['filament']]);
	});

	it('requests again after a failed load', async () => {
		vi.spyOn(console, 'error').mockImplementation(() => {});
		getFields.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce([]);
		const fields = await freshStore();

		fields.ensure('spool');
		await settle();
		expect(fields.isLoaded('spool')).toBe(false);

		fields.ensure('spool');
		await settle();
		expect(getFields).toHaveBeenCalledTimes(2);
		expect(fields.isLoaded('spool')).toBe(true);
	});
});
