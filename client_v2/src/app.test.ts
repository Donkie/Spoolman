import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

// Spoolman is self-hosted and has to render without reaching a third party: an
// external stylesheet or font in the page shell blocks the first paint on a network
// without internet and hands every visitor's address to that host.

const read = (file: string) => readFileSync(new URL(file, import.meta.url), 'utf8');

/** Tags that load a resource from another origin, protocol-relative URLs included. */
function externalTags(html: string): string[] {
	const markup = html.replace(/<!--[\s\S]*?-->/g, '');
	const tags = markup.match(/<(?:link|script|img)\b[^>]*>/gi) ?? [];
	return tags.filter((tag) => /\b(?:href|src|srcset)\s*=\s*["']?\s*(?:https?:)?\/\//i.test(tag));
}

/** `@import` rules that load a stylesheet from another origin. */
function externalImports(css: string): string[] {
	return css.match(/@import\s+(?:url\(\s*)?["']?(?:https?:)?\/\/[^;]*/gi) ?? [];
}

describe('page shell', () => {
	it('loads nothing from another origin in app.html', () => {
		const html = read('./app.html');
		expect(html).toContain('%sveltekit.head%');
		expect(externalTags(html)).toEqual([]);
		expect(externalImports(html)).toEqual([]);
	});

	it('imports no stylesheet from another origin in app.css', () => {
		expect(externalImports(read('./app.css'))).toEqual([]);
	});

	it('recognises external references', () => {
		expect(externalTags('<link\n\thref="https://fonts.example/css"\n\trel="stylesheet"\n/>')).toHaveLength(1);
		expect(externalTags('<script src="//cdn.example/x.js"></script>')).toHaveLength(1);
		expect(externalTags('<link rel="icon" href="%sveltekit.assets%/favicon.svg" />')).toEqual([]);
		expect(externalImports("@import url('https://fonts.example/css');")).toHaveLength(1);
	});
});
