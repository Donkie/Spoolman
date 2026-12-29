import { describe, it, expect } from 'vitest';
import { resolveTemplate, type LabelBinding } from './template';

describe('zero-padded label IDs', () => {
	const binding = { filament: { id: '7' }, spool: { id: 42 } } as LabelBinding;

	it('pads filament and spool IDs independently of plain placeholders', () => {
		expect(resolveTemplate('{filament.id:03} {spool.id:04} {spool.id}', binding)).toBe('007 0042 42');
	});

	it('keeps longer IDs and handles missing IDs in conditional blocks', () => {
		expect(resolveTemplate('{#{spool.id:01}}', binding)).toBe('#42');
		expect(resolveTemplate('{spool.id:03}{#{spool.id:03}}', {})).toBe('?');
	});

	it('rejects malformed and excessive widths', () => {
		expect(resolveTemplate('{spool.id:3} {spool.id:0999999999}', binding)).toBe('? ?');
	});
});
