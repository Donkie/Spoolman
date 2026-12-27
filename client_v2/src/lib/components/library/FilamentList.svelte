<script lang="ts">
	import { untrack } from 'svelte';
	import ListToolbar from './ListToolbar.svelte';
	import GroupRow from './GroupRow.svelte';
	import SpoolRow from './SpoolRow.svelte';
	import Pagination from '../Pagination.svelte';
	import type { Spool } from '$lib/types';
	import type { GroupSummary } from '$lib/api/types';
	import type { LibraryState } from '$lib/library/params';
	import * as params from '$lib/library/params';
	import { inventory } from '$lib/stores/inventory.svelte';
	import { settings } from '$lib/stores/settings.svelte';
	import { spoolToVM } from '$lib/utils/library';
	import { buildGroupQuery, buildFlatSpoolQuery, isGroupedMode } from '$lib/api/query';
	import { spoolSource } from '$lib/api/spoolSource';
	import { isAbortError } from '$lib/api/http';
	import { live } from '$lib/api/live';
	import { ui } from '$lib/stores/ui.svelte';
	import Button from '../Button.svelte';
	import Plus from '@lucide/svelte/icons/plus';
	import * as m from '$lib/paraglide/messages';

	// State comes from the URL via the page load (see routes/+page.ts). Changing
	// page/pageSize navigates through the params helpers. (Named libraryState, not
	// `state`, to avoid shadowing the $state rune.)
	let { libraryState }: { libraryState: LibraryState } = $props();

	// The unlimited page size scrolls in batches instead of paging: spools in
	// chunks for the flat list, group summaries in chunks for the grouped list
	// (each GroupRow still lazily loads its own spools as before).
	const UNLIMITED_CHUNK = 100;
	const UNLIMITED_GROUPS_CHUNK = 20;

	// Two modes:
	//  - grouped: page of GROUP summaries (each GroupRow lazily loads its spools)
	//  - flat:    page of spools (group=none)
	// Finite pages count spools in both modes; unlimited loads chunks as the
	// user scrolls.
	let grouped = $derived(isGroupedMode(libraryState));
	let unlimited = $derived(libraryState.pageSize === params.UNLIMITED_PAGE_SIZE);
	let errored = $state(false);

	let groups = $state<GroupSummary[]>([]);
	let flatSpools = $state<Spool[]>([]);
	/** Pager total: spools in every mode (grouped unlimited takes total-spools). */
	let total = $state(0);
	/** Finite grouped pages paginate page units, while `total` remains the spool count. */
	let pageUnits = $state(0);
	/** Grouped unlimited mode: how many group headers exist in total. */
	let groupTotal = $state(0);
	let loading = $state(false);
	let loadingMore = $state(false);
	/** Bumped by live events; forces refetch of the page and every GroupRow. */
	let revision = $state(0);
	let moreCtrl: AbortController | undefined;
	let sentinelEl: HTMLDivElement | undefined = $state();

	// Only these URL fields change the query; selection and display-only toggles
	// shouldn't reset an infinite-scroll list back to its first chunk.
	let queryKey = $derived(
		JSON.stringify([
			libraryState.group,
			libraryState.sortKey,
			libraryState.sortAsc,
			libraryState.filters,
			libraryState.showArchived,
			libraryState.showEmpty,
			libraryState.page,
			libraryState.pageSize
		])
	);

	let reqId = 0;
	let lastKey: string | undefined;
	$effect(() => {
		const key = queryKey;
		const isGrouped = grouped;
		const isUnlimited = unlimited;
		const reset = key !== lastKey;
		lastKey = key;
		const state = untrack(() => libraryState);
		const ctrl = new AbortController();
		void revision; // refetch on live events
		const mine = ++reqId;
		// A new base load supersedes any append still in flight from the old one.
		moreCtrl?.abort();
		moreCtrl = undefined;
		loadingMore = false;
		loading = true;
		errored = false;

		void (async () => {
			try {
				if (isUnlimited) {
					if (isGrouped) {
						// Refetch the already loaded groups (from offset 0) on live events;
						// a query change resets to the first batch.
						const loaded = reset ? 0 : untrack(() => groups.length);
						const page = await spoolSource.listGroups(
							buildGroupQuery(state, ctrl.signal, {
								pageBy: 'groups',
								limit: Math.max(loaded, UNLIMITED_GROUPS_CHUNK),
								offset: 0
							})
						);
						if (mine !== reqId) return;
						groups = page.items;
						flatSpools = [];
						groupTotal = page.total;
						total = page.totalSpools ?? 0;
					} else {
						const loaded = reset ? 0 : untrack(() => flatSpools.length);
						const page = await spoolSource.listSpools(
							buildFlatSpoolQuery(state, ctrl.signal, {
								limit: Math.max(loaded, UNLIMITED_CHUNK),
								offset: 0
							})
						);
						if (mine !== reqId) return;
						flatSpools = page.items;
						groups = [];
						groupTotal = 0;
						total = page.total;
					}
				} else if (isGrouped) {
					// Grouped finite pages page by spools: a group split across pages
					// carries its slice offset/count so each page renders its own part.
					const page = await spoolSource.listGroups(buildGroupQuery(state, ctrl.signal));
					if (mine !== reqId) return;
					groups = page.items;
					flatSpools = [];
					groupTotal = 0;
					pageUnits = page.total;
					total = page.totalSpools ?? 0;
				} else {
					const page = await spoolSource.listSpools(buildFlatSpoolQuery(state, ctrl.signal));
					if (mine !== reqId) return;
					flatSpools = page.items;
					groups = [];
					groupTotal = 0;
					pageUnits = page.total;
					total = page.total;
				}
				loading = false;
			} catch (err) {
				if (mine !== reqId || isAbortError(err, ctrl.signal)) return;
				console.error('Failed to load spools', err);
				errored = true;
				loading = false;
			}
		})();

		return () => {
			ctrl.abort();
			moreCtrl?.abort();
		};
	});

	let hasMore = $derived(unlimited && (grouped ? groups.length < groupTotal : flatSpools.length < total));

	// Append one more chunk for the unlimited list. Guarded against concurrent
	// base loads / appends and superseded queries; its controller is aborted on
	// query changes and unmount.
	async function loadMore() {
		if (!hasMore || loading || loadingMore || errored) return;
		loadingMore = true;
		const ctrl = new AbortController();
		moreCtrl = ctrl;
		const mine = reqId;
		const state = untrack(() => libraryState);
		try {
			if (isGroupedMode(state)) {
				const page = await spoolSource.listGroups(
					buildGroupQuery(state, ctrl.signal, {
						pageBy: 'groups',
						limit: UNLIMITED_GROUPS_CHUNK,
						offset: groups.length
					})
				);
				if (mine !== reqId || ctrl.signal.aborted) return;
				groups = [...groups, ...page.items];
				groupTotal = page.total;
				total = page.totalSpools ?? total;
			} else {
				const page = await spoolSource.listSpools(
					buildFlatSpoolQuery(state, ctrl.signal, {
						limit: UNLIMITED_CHUNK,
						offset: flatSpools.length
					})
				);
				if (mine !== reqId || ctrl.signal.aborted) return;
				flatSpools = [...flatSpools, ...page.items];
				total = page.total;
			}
		} catch (err) {
			if (!isAbortError(err, ctrl.signal)) {
				console.error('Failed to load more spools', err);
				if (mine === reqId) errored = true;
			}
		} finally {
			if (moreCtrl === ctrl) {
				loadingMore = false;
				moreCtrl = undefined;
			}
		}
	}

	// Load the next chunk when the bottom sentinel approaches the scrollable list
	// viewport. Torn down while not unlimited, exhausted, loading or errored, and
	// recreated afterwards so it re-checks the sentinel's position: an observer
	// does not fire again while its target stays intersecting, which would stall
	// a tall viewport that still has room for another chunk after rows append.
	$effect(() => {
		const target = sentinelEl;
		const loaded = grouped ? groups.length : flatSpools.length;
		const targetTotal = grouped ? groupTotal : total;
		if (!target || !unlimited || loading || loadingMore || errored) return;
		if (loaded >= targetTotal) return;
		const io = new IntersectionObserver(
			(entries) => {
				if (entries.some((e) => e.isIntersecting)) void loadMore();
			},
			{ root: target.closest('.groups.scroll-y'), rootMargin: '200px' }
		);
		io.observe(target);
		return () => io.disconnect();
	});

	// The list fetches server-paged data outside the reactive cache, so it keeps
	// its own subscription: any change may reorder/relabel visible rows.
	//
	// Events are COALESCED: one revision bump refetches the group page AND every
	// visible GroupRow (~1 + pageSize requests). A burst — bulk import, a printer
	// streaming `use` updates, the initial sync — would otherwise fire that whole
	// fan-out once per event.
	//
	// This is a LEADING-edge throttle, not a trailing debounce: the common case is a
	// single edit by the user in another tab or a printer reporting one spool, and
	// that must land immediately — waiting out a quiet period first would make every
	// isolated change feel laggy. So the first event refetches at once and opens a
	// cooldown; anything arriving during it is folded into one catch-up refetch when
	// the cooldown ends. A burst therefore costs one fan-out per window instead of
	// one per event.
	//
	// The window is long enough to swallow the sub-second event storms the fan-out is
	// there to protect against, and short enough that the catch-up still reads as
	// "live" rather than as a delayed update.
	const COALESCE_MS = 300;
	let cooldown: ReturnType<typeof setTimeout> | undefined;
	let coalesced = false;
	function bumpRevision() {
		if (cooldown) {
			coalesced = true; // fold into the refetch that fires when the cooldown ends
			return;
		}
		revision++;
		cooldown = setTimeout(() => {
			cooldown = undefined;
			if (coalesced) {
				coalesced = false;
				bumpRevision();
			}
		}, COALESCE_MS);
	}
	$effect(() => {
		const offs = (['spool', 'filament', 'vendor'] as const).map((resource) =>
			live.subscribe(resource, {}, bumpRevision)
		);
		return () => {
			offs.forEach((off) => off());
			if (cooldown) clearTimeout(cooldown);
			cooldown = undefined;
			coalesced = false;
		};
	});

	let flatVMs = $derived(flatSpools.map((s) => spoolToVM(s, inventory, settings.lowThreshold)));
	// Pagination counts spools in every mode (grouped finite pages by spools, and
	// grouped unlimited shows the total matching spools).
	let totalLabel = $derived(m['library.unitSpools']());
	let renderedCount = $derived(grouped ? groups.length : flatSpools.length);

	function groupRowKey(group: GroupSummary): string {
		return `${group.field}:${group.key}:${group.pageSpoolOffset ?? 'all'}:${group.pageSpoolCount ?? 'all'}`;
	}

	// An empty result with no active filters means the library is genuinely empty
	// (a fresh install), not that a filter excluded everything — so we nudge the
	// user to add their first spool rather than showing "nothing matches".
	let isEmptyLibrary = $derived(libraryState.filters.length === 0);
</script>

<div class="list">
	<ListToolbar {libraryState} />
	<div class="groups scroll-y" class:loading>
		{#if grouped}
			{#each groups as group (groupRowKey(group))}
				<GroupRow {group} {libraryState} {revision} />
			{/each}
		{:else}
			{#each flatVMs as vm (vm.spool.id)}
				<SpoolRow showLotNumbers={libraryState.showLotNumbers} {vm} showSwatch indent={14} />
			{/each}
		{/if}

		{#if errored}
			<div class="empty">{m['library.apiError']()}</div>
		{:else if total === 0 && renderedCount === 0 && !loading}
			{#if isEmptyLibrary}
				<div class="empty empty-cta">
					<p class="empty-title">{m['library.emptyTitle']()}</p>
					<p class="empty-body">{m['library.emptyBody']()}</p>
					<Button onclick={() => ui.openAddModal()}>
						<Plus size={15} />
						{m['topbar.addSpools']()}
					</Button>
				</div>
			{:else}
				<div class="empty">{m['library.emptyFiltered']({ unit: totalLabel })}</div>
			{/if}
		{/if}
		<div class="sentinel" bind:this={sentinelEl} aria-hidden="true"></div>
	</div>
	<Pagination
		page={libraryState.page}
		pageSize={libraryState.pageSize}
		{total}
		pageCount={grouped && !unlimited ? Math.ceil(pageUnits / libraryState.pageSize) : undefined}
		unit={totalLabel}
		allowUnlimited
		onpage={(p) => params.setPage(p)}
		onpagesize={(s) => params.setPageSize(s)}
		hrefFor={(p) => params.pageHrefFromState(libraryState, p)}
	/>
</div>

<style>
	.list {
		display: flex;
		flex-direction: column;
		min-height: 0;
		height: 100%;
	}
	.groups {
		flex: 1;
		transition: opacity 0.1s;
	}
	.groups.loading {
		opacity: 0.6;
	}
	.empty {
		padding: 40px 14px;
		text-align: center;
		font-size: 12.5px;
		color: var(--text-dim);
	}
	.empty-cta {
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: 8px;
		padding-top: 56px;
	}
	.empty-title {
		margin: 0;
		font-size: 15px;
		font-weight: 600;
		color: var(--text-2);
	}
	.empty-body {
		margin: 0 0 8px;
		max-width: 280px;
		font-size: 12.5px;
		color: var(--text-dim);
	}
	.sentinel {
		height: 1px;
	}
</style>
