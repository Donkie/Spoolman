import { getJson, patchJson } from './http';
import type { Extra, ExtraPatch } from '$lib/types';

// A location is identified by its name (/api/v1/location/{name}); its extra field
// definitions are those of /field/location.

export async function getLocationExtra(name: string): Promise<Extra> {
	const location = await getJson<{ name: string; extra: Extra }>(`/location/${encodeURIComponent(name)}`);
	return location.extra;
}

export async function saveLocationExtra(name: string, extra: ExtraPatch): Promise<void> {
	await patchJson(`/location/${encodeURIComponent(name)}`, { extra });
}
