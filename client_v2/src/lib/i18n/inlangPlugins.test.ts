import { existsSync, readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

// The plugins in project.inlang/settings.json are code that every build runs. They come
// from the installed packages, so package-lock.json pins them. From a URL they would be
// unpinned, and a build that cannot reach it only warns and ships without its texts.

const root = new URL('../../../', import.meta.url);
const { modules } = JSON.parse(readFileSync(new URL('project.inlang/settings.json', root), 'utf8')) as {
	modules: string[];
};

describe('inlang plugins', () => {
	it('are loaded from installed packages', () => {
		expect(modules.length).toBeGreaterThan(0);
		for (const path of modules) {
			expect(path).toMatch(/^\.\/node_modules\//);
			expect(existsSync(new URL(path, root)), path).toBe(true);
		}
	});
});
