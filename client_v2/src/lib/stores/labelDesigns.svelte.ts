import { getDesignsSetting, saveDesigns } from '$lib/api/labelDesigns';
import { importV1Presets } from '$lib/labels/migrateV1';
import { newDesign, type LabelDesign } from '$lib/labels/types';

// Reactive, server-backed collection of label designs. Mirrors the pattern in
// settings.svelte.ts: a singleton runes class loaded once, mutations persisted
// to the `label_designs` setting.

function uid(): string {
	return typeof crypto !== 'undefined' && crypto.randomUUID
		? crypto.randomUUID()
		: `d-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

class LabelDesigns {
	designs = $state<LabelDesign[]>([]);
	/** Set only once the stored designs are in hand, so a failed load can be retried. */
	loaded = $state(false);
	/** The last load failed: what is stored is unknown, which is not the same as empty. */
	failed = $state(false);

	// Changes run one after the other, so each one reads what the previous one stored.
	private queue: Promise<unknown> = Promise.resolve();

	async load(): Promise<void> {
		if (this.loaded) return;
		this.failed = false;
		try {
			const { designs, isSet } = await getDesignsSetting();
			// First run (setting never written): pull the v1 client's print presets
			// across so upgrading users keep their labels. Only persist when there was
			// something to import, so a genuinely new user still starts empty.
			if (!isSet) {
				const imported = await importV1Presets();
				if (imported.length > 0) {
					await saveDesigns(imported);
					this.designs = imported;
				} else {
					this.designs = designs;
				}
			} else {
				this.designs = designs;
			}
			this.loaded = true;
		} catch (e) {
			console.error('Failed to load label designs', e);
			this.failed = true;
		}
	}

	/**
	 * Apply one change to the designs as stored right now, then save and show the result.
	 * The setting holds every design in one value, so posting this tab's own copy would
	 * undo whatever another tab or device saved since it was loaded.
	 */
	private update(change: (stored: LabelDesign[]) => LabelDesign[]): Promise<void> {
		const run = this.queue.then(async () => {
			const { designs } = await getDesignsSetting();
			const next = change(designs);
			await saveDesigns(next);
			this.designs = next;
		});
		this.queue = run.catch(() => {});
		return run;
	}

	/** Create and persist a fresh design; returns it. */
	async create(): Promise<LabelDesign> {
		const design = newDesign(uid());
		await this.update((stored) => [...stored, design]);
		return design;
	}

	/** Insert or replace a design by id, then persist. */
	async save(design: LabelDesign): Promise<void> {
		await this.update((stored) =>
			stored.some((d) => d.id === design.id)
				? stored.map((d) => (d.id === design.id ? design : d))
				: [...stored, design]
		);
	}

	/** Duplicate a design under a new id/name; returns the copy. */
	async duplicate(id: string): Promise<LabelDesign | undefined> {
		const src = this.designs.find((d) => d.id === id);
		if (!src) return undefined;
		const copy: LabelDesign = {
			...structuredClone($state.snapshot(src) as LabelDesign),
			id: uid(),
			name: `${src.name} copy`
		};
		await this.update((stored) => [...stored, copy]);
		return copy;
	}

	async remove(id: string): Promise<void> {
		await this.update((stored) => stored.filter((d) => d.id !== id));
	}
}

export const labelDesigns = new LabelDesigns();
