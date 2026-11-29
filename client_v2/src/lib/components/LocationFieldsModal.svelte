<script lang="ts">
	// The extra fields of one location. A location is only a name, with no page of its
	// own, so they are edited here, from its card on the dashboard. Saved as typed,
	// like the inspectors.
	import ExtraFieldsSection from './ExtraFieldsSection.svelte';
	import X from '@lucide/svelte/icons/x';
	import { getLocationExtra, saveLocationExtra } from '$lib/api/locations';
	import { makeExtraSaver } from '$lib/utils/saver';
	import { trackSave } from '$lib/utils/autosave';
	import type { Extra } from '$lib/types';
	import * as m from '$lib/paraglide/messages';

	interface Props {
		/** The location being edited; the dialog is closed without one. */
		name: string | null;
		onclose: () => void;
	}
	let { name, onclose }: Props = $props();

	let extra = $state<Extra>({});
	let loaded = $state<string | null>(null);

	$effect(() => {
		const location = name;
		loaded = null;
		extra = {};
		if (location === null) return;
		getLocationExtra(location).then(
			(values) => {
				if (location !== name) return;
				extra = values;
				loaded = location;
			},
			(e: unknown) => void trackSave(Promise.reject(e), 'Failed to load location')
		);
	});

	const saver = makeExtraSaver(
		() => name ?? '',
		(_, values) => (extra = values),
		(location, patch) => void trackSave(saveLocationExtra(location, patch)),
		() => extra
	);
	$effect(() => () => saver.flush());

	function close() {
		saver.flush();
		onclose();
	}
</script>

<svelte:window
	onkeydown={(e) => {
		if (name !== null && e.key === 'Escape') close();
	}}
/>

{#if name !== null}
	<div class="overlay">
		<button class="backdrop" tabindex="-1" aria-hidden="true" onclick={close}></button>
		<div class="dialog" role="dialog" aria-modal="true" aria-labelledby="location-fields-title">
			<div class="head">
				<span class="title" id="location-fields-title">{name}</span>
				<button class="x" onclick={close} aria-label={m['buttons.close']()}><X size={16} /></button>
			</div>
			<div class="body">
				{#if loaded === name}
					<ExtraFieldsSection entity="location" {extra} onchange={saver.change} manage />
				{/if}
			</div>
		</div>
	</div>
{/if}

<style>
	.overlay {
		position: fixed;
		inset: 0;
		background: rgba(0, 0, 0, 0.6);
		z-index: 60;
		display: flex;
		align-items: flex-start;
		justify-content: center;
		padding: 12vh 16px 16px;
	}
	.backdrop {
		position: fixed;
		inset: 0;
		border: none;
		margin: 0;
		padding: 0;
		background: transparent;
		cursor: default;
	}
	.dialog {
		position: relative;
		z-index: 1;
		width: 420px;
		max-width: 100%;
		max-height: 100%;
		overflow-y: auto;
		background: var(--bg);
		border: 1px solid var(--border-strong);
		border-radius: var(--radius-xl);
		box-shadow: 0 20px 60px rgba(0, 0, 0, 0.6);
	}
	.head {
		display: flex;
		align-items: center;
		gap: 10px;
		padding: 16px 20px 0;
	}
	.title {
		font-weight: 700;
		font-size: 15px;
	}
	.x {
		margin-left: auto;
		color: var(--text-dim);
		cursor: pointer;
		padding: 4px 8px;
		background: none;
		border: none;
		display: inline-flex;
	}
	.x:hover {
		color: var(--text);
	}
	.body {
		padding: 12px 20px 18px;
	}
</style>
