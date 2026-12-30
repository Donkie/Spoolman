<script lang="ts">
	import Swatch from '../Swatch.svelte';
	import ChevronRight from '@lucide/svelte/icons/chevron-right';
	import SpoolRow from './SpoolRow.svelte';
	import { unusedRowTitle, type RowContext, type SpoolVM } from '$lib/utils/library';
	import { isSelected } from '$lib/library/params';
	import { truncTitle } from '$lib/actions/truncated';
	import { page } from '$app/state';
	import * as m from '$lib/paraglide/messages';

	interface Props {
		unused: SpoolVM[];
		showSwatch?: boolean;
		indent?: number;
		/** Listing context, forwarded to the expanded per-instance rows. */
		context?: RowContext;
		showLotNumbers?: boolean;
	}

	let { unused, showSwatch = false, indent = 14, context = 'flat', showLotNumbers = false }: Props = $props();

	// Unused spools (never drawn from — used_weight 0) of one filament are
	// collapsed into a single summary row. Clicking can't know *which* instance
	// the user wants, so instead of selecting one it expands to reveal the
	// individual spools, each selectable and distinguishable by its #id.
	//
	// "of one filament" is a hard precondition, not a description: the name, swatch
	// and "N g each" all come from `unused[0]` and are claimed for the whole pile.
	// Callers listing a multi-filament group must bucket first — see
	// groupUnusedByFilament (#1012).
	let expanded = $state(false);

	// Under the filament group the used SpoolRows have shed their #id-column
	// identity and leading swatch (see rowIdentity), so a row-shaped summary
	// clashes with them. There we render as a quiet sub-section divider instead
	// of imitating a spool row; every other axis keeps the filament-led row,
	// which is what actually distinguishes one filament's unused pile from the
	// next in those views.
	let asDivider = $derived(context === 'filament');

	let first = $derived(unused[0]);
	// Name the pile like its expanded spool rows (see contextualIdentity, #1318).
	let title = $derived(unusedRowTitle(first, context));
	// "Y g each" only makes sense when every collapsed spool shares that weight.
	// When they differ (rare) we drop the weight rather than quote a misleading
	// one taken from whichever spool happens to sort first. A weight of 0 means
	// unknown, not empty — mapSpool falls back to 0 when neither the spool nor its
	// filament carries one — so that reads as "differ" too rather than "0 g each".
	let sameWeight = $derived(
		first.spool.initial > 0 && unused.every((vm) => vm.spool.initial === first.spool.initial)
	);
	let location = $derived(first.spool.location || m['library.unassigned']());
	let sub = $derived(
		sameWeight
			? m['library.unusedSub']({ weight: first.spool.initial, location })
			: m['library.unusedSubMixed']({ location })
	);
	let dividerLabel = $derived(
		sameWeight
			? m['library.unusedGroup']({ count: unused.length, weight: first.spool.initial })
			: m['library.unusedGroupMixed']({ count: unused.length })
	);

	// Auto-open when one of these spools becomes the active selection, while
	// still allowing the header to collapse it again afterwards.
	let hasSelected = $derived(
		unused.some((vm) => isSelected(page.url.searchParams, 'spool', String(vm.spool.id)))
	);
	$effect(() => {
		if (hasSelected) expanded = true;
	});

	function toggle() {
		expanded = !expanded;
	}
</script>

{#if asDivider}
	<button class="divider" style="padding-left:{indent}px" aria-expanded={expanded} onclick={toggle}>
		<span class="chev" class:open={expanded}><ChevronRight size={13} /></span>
		<span class="dlabel">{dividerLabel}</span>
		<span class="rule"></span>
	</button>
{:else}
	<button
		class="row"
		class:expanded
		style="padding-left:{indent}px"
		aria-expanded={expanded}
		onclick={toggle}
	>
		<span class="spacer"></span>
		{#if showSwatch}
			<Swatch
				colors={first.filament.colors}
				direction={first.filament.multiColorDirection}
				size={22}
				opacity={0.75}
			/>
		{/if}
		<span class="label" use:truncTitle>
			<span class="fname">{title}</span>
			<span class="badge mono">{m['library.nUnused']({ count: unused.length })}</span>
		</span>
		<span class="sub">{sub}</span>
		<span class="chev" class:open={expanded}><ChevronRight size={13} /></span>
	</button>
{/if}

{#if expanded}
	<div class="instances">
		{#each unused as vm (vm.spool.id)}
			<!-- Divider-mode instances align with the sibling used rows (same indent)
			     so the divider reads as the header for the section beneath it. -->
			<SpoolRow {vm} {showSwatch} indent={asDivider ? indent : indent + 14} {context} {showLotNumbers} />
		{/each}
	</div>
{/if}

<style>
	/* --- filament-group divider ------------------------------------------ */
	.divider {
		display: flex;
		align-items: center;
		gap: 6px;
		width: 100%;
		padding: 6px 14px;
		border: none;
		border-top: 1px solid var(--hairline);
		background: none;
		color: var(--text-dim);
		text-align: left;
		cursor: pointer;
		font: inherit;
	}
	.divider:hover {
		background: var(--surface-2);
	}
	.divider .dlabel {
		font-size: 11px;
		font-weight: 600;
		letter-spacing: 0.01em;
		white-space: nowrap;
		flex: none;
	}
	.divider .rule {
		flex: 1;
		height: 0;
		border-top: 1px dashed var(--hairline);
	}

	/* --- filament-led summary row (vendor/material/location/flat) --------- */
	.row {
		display: flex;
		align-items: center;
		gap: 9px;
		width: 100%;
		padding: 8px 14px;
		border: none;
		border-top: 1px solid var(--hairline);
		background: rgba(255, 255, 255, 0.015);
		color: inherit;
		text-align: left;
		cursor: pointer;
		font: inherit;
	}
	.row:hover {
		background: var(--surface-2);
	}
	.spacer {
		width: 36px;
		flex: none;
	}
	.label {
		min-width: 0;
		flex: 1;
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.fname {
		font-weight: 600;
		font-size: 12.5px;
		color: var(--text-2);
	}
	.badge {
		font-size: 10.5px;
		font-weight: 600;
		padding: 0 6px;
		border-radius: 8px;
		background: var(--unused-bg);
		border: 1px solid var(--unused-border);
		color: var(--unused-text);
		margin-left: 6px;
	}
	.sub {
		font-size: 11px;
		color: var(--text-dim);
		flex: none;
	}

	/* --- shared ----------------------------------------------------------- */
	.chev {
		color: var(--text-faint);
		flex: none;
		transition: transform 0.12s ease;
	}
	.chev.open {
		transform: rotate(90deg);
	}
	.instances {
		background: rgba(255, 255, 255, 0.01);
	}
	@media (max-width: 860px) {
		.sub {
			display: none;
		}
	}
</style>
