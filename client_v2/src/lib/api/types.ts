import type { Filament, MultiColorDirection, Spool, Vendor } from '$lib/types';

// The query/data-source contract. Filtering, sorting, aggregation and
// pagination are the SERVER's job. Two shapes of list:
//   - listGroups(): a page of GROUPS with server-computed aggregates (the list's
//     top-level unit when grouping is on — so groups never split across pages).
//   - listSpools(): a page of spools, either flat (group=none / color search) or
//     scoped to one group (to fill a group's rows lazily).

export type SortDir = 'asc' | 'desc';

export interface SortField {
	/** API field path, e.g. "filament.material", "remaining_weight", "group.total_remaining". */
	field: string;
	dir: SortDir;
}

/**
 * The entity/axis a group is keyed on. These are the API's own `group_by` values, so
 * they travel to the server unchanged — `extra.<key>` groups on a spool custom field.
 */
export type GroupField = 'filament' | 'vendor' | 'material' | 'location' | `extra.${string}`;

/** One group returned by listGroups — the header + server aggregates. */
export interface GroupSummary {
	field: GroupField;
	/** Stable key: filament id / vendor id / material name / location name. */
	key: string;
	title: string;
	subtitle: string;
	badge: string;
	/** Filament groups only: the manufacturer, so the header can link to it.
	 *  Both absent when the filament has no manufacturer set. */
	vendorId?: string;
	vendorName?: string;
	colors: string[];
	/** Multi-color layout, when grouping by a single filament; undefined otherwise. */
	direction?: MultiColorDirection;
	spoolCount: number;
	inUseCount: number;
	unusedCount: number;
	/** Sum of remaining weight across the group, grams (server aggregate). */
	totalRemaining: number;
	hasStock: boolean;
	lastUsedLabel: string;
	/** Numeric recency for group ordering (higher = more recent). */
	lastUsedSort: number;
	/** Vendor groups only: how many filaments the group spans — every matching
	 *  filament of the manufacturer when includeEmpty, else those with spools. */
	filamentCount?: number;
	/** Spool-paged group responses only: 0-based offset of this page's spool
	 *  slice within the group. Absent when groups are paged whole. */
	pageSpoolOffset?: number;
	/** Spool-paged group responses only: how many of this group's spools are on
	 *  this page. Absent when groups are paged whole. */
	pageSpoolCount?: number;
	/** Filament groups, with GroupQuery.preview: the first few spools (by id). */
	previewSpools?: SpoolPreview[];
	/** Vendor groups, with GroupQuery.preview: the first few filaments (by name). */
	previewFilaments?: FilamentPreview[];
}

/** Just enough of a spool to draw its fill pip. Grams; null when unknown. */
export interface SpoolPreview {
	id: string;
	remaining: number | null;
	initial: number | null;
}

/** Just enough of a filament to draw its swatch. */
export interface FilamentPreview {
	id: string;
	colors: string[];
	direction?: MultiColorDirection;
}

export interface GroupScope {
	field: GroupField;
	key: string;
}

export interface SpoolQuery {
	/** field path -> allowed values (OR within a field, AND across fields). */
	filters: Record<string, string[]>;
	sort: SortField[];
	/** Restrict to one group's spools (for lazy per-group loading). */
	groupScope?: GroupScope;
	/** Include archived spools in the results (default: excluded). */
	allowArchived?: boolean;
	limit: number;
	offset: number;
	lowThreshold: number;
	/** Cancels the request when the view that asked for it is gone or superseded. */
	signal?: AbortSignal;
}

export interface GroupQuery {
	field: GroupField;
	filters: Record<string, string[]>;
	/** Group-level ordering (by aggregate: group.total_remaining, group.last_used, group.title). */
	sort: SortField[];
	/** Include archived spools in the group aggregates (default: excluded). */
	allowArchived?: boolean;
	/** List matching filaments (filament grouping) or manufacturers (vendor
	 *  grouping) that hold no matching spools, as groups of zero. */
	includeEmpty?: boolean;
	/** Attach previewSpools / previewFilaments to filament / vendor groups. */
	preview?: boolean;
	/** What `limit`/`offset` count: groups (the default) or spools. In spools
	 *  mode groups intersecting the spool slice are returned with their slice. */
	pageBy?: 'groups' | 'spools';
	limit: number;
	offset: number;
	lowThreshold: number;
	/** Cancels the request when the view that asked for it is gone or superseded. */
	signal?: AbortSignal;
}

export interface Page<T> {
	items: T[];
	/** Total matching rows across all pages (from X-Total-Count). */
	total: number;
	/** Group pages only: spools and remaining grams summed over ALL matching
	 *  groups, not just this page (X-Total-Spools / X-Total-Remaining-Weight). */
	totalSpools?: number;
	totalRemaining?: number;
}

// --- cross-entity search (GET /search) -----------------------------------

/** One search hit: the matched entity plus which field matched it. */
export interface SearchMatch<T> {
	entity: T;
	/**
	 * Which field matched: a native field name ("name", "comment", "location",
	 * "lot_nr", "material", "article_number"), "id" for an exact spool id, "color"
	 * for a color-similarity match, or "extra.<key>" for an extra field.
	 */
	matchField: string;
}

/** One of a matched filament's spools, in the fields a shortcut pill shows. */
export interface FilamentSpoolHit {
	id: number;
	remainingWeight?: number;
	location?: string;
	archived: boolean;
}

/** A filament search hit, plus the spools offered as shortcuts beneath it. */
export interface FilamentSearchMatch extends SearchMatch<Filament> {
	spools: FilamentSpoolHit[];
	/** Total spools of this filament, of which `spools` holds at most the first few. */
	spoolCount: number;
}

/** Categorized results of a cross-entity search. */
export interface SearchResults {
	spools: SearchMatch<Spool>[];
	filaments: FilamentSearchMatch[];
	vendors: SearchMatch<Vendor>[];
	/** True when the query was recognized as a color (a threshold slider is relevant). */
	isColorQuery: boolean;
}

export interface SpoolDataSource {
	listGroups(query: GroupQuery): Promise<Page<GroupSummary>>;
	listSpools(query: SpoolQuery): Promise<Page<Spool>>;
}
