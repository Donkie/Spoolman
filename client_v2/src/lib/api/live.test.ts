import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { LiveConnection } from './live';

vi.mock('./config', () => ({ wsUrl: (path: string) => 'ws://spoolman.test/api/v1' + path }));
vi.mock('./http', () => ({ getJson: async () => ({}) }));

/** The part of a browser WebSocket that live.ts uses, driven by the test. */
class FakeSocket {
	static readonly CONNECTING = 0;
	static readonly OPEN = 1;
	static readonly CLOSED = 3;
	static all: FakeSocket[] = [];

	readyState = FakeSocket.CONNECTING;
	onopen?: () => void;
	onclose?: () => void;
	onmessage?: (ev: { data: string }) => void;
	onerror?: () => void;

	constructor() {
		FakeSocket.all.push(this);
	}
	accept() {
		this.readyState = FakeSocket.OPEN;
		this.onopen?.();
	}
	close() {
		if (this.readyState === FakeSocket.CLOSED) return;
		this.readyState = FakeSocket.CLOSED;
		this.onclose?.();
	}
	send() {}
}

const latest = () => FakeSocket.all[FakeSocket.all.length - 1];

describe('live onReconnect', () => {
	let live: LiveConnection;
	let browser: EventTarget;

	beforeEach(async () => {
		vi.useFakeTimers();
		FakeSocket.all = [];
		browser = new EventTarget();
		vi.stubGlobal('WebSocket', FakeSocket);
		vi.stubGlobal('window', browser);
		vi.stubGlobal('document', new EventTarget());
		vi.resetModules();
		({ live } = await import('./live'));
	});
	afterEach(() => {
		vi.useRealTimers();
		vi.unstubAllGlobals();
	});

	it('stays quiet on the first connect and reports each later one', () => {
		const onReconnect = vi.fn();
		live.subscribe('spool', { onReconnect }, () => {});
		latest().accept();
		expect(onReconnect).not.toHaveBeenCalled();

		for (const times of [1, 2]) {
			latest().close();
			vi.advanceTimersByTime(30000);
			expect(onReconnect).toHaveBeenCalledTimes(times - 1);
			latest().accept();
			expect(onReconnect).toHaveBeenCalledTimes(times);
		}
	});

	it('reports a first connect that only succeeded on a retry', () => {
		const onReconnect = vi.fn();
		live.subscribe('spool', { onReconnect }, () => {});
		latest().close();
		vi.advanceTimersByTime(30000);
		latest().accept();
		expect(onReconnect).toHaveBeenCalledTimes(1);
	});

	it('reports once when the network returns, whether or not the socket survived', () => {
		const onReconnect = vi.fn();
		live.subscribe('spool', { onReconnect }, () => {});
		latest().accept();

		browser.dispatchEvent(new Event('online'));
		expect(onReconnect).toHaveBeenCalledTimes(1);

		latest().close();
		browser.dispatchEvent(new Event('online'));
		expect(onReconnect).toHaveBeenCalledTimes(1);
		latest().accept();
		expect(onReconnect).toHaveBeenCalledTimes(2);
	});

	it('stops after unsubscribing', () => {
		const onReconnect = vi.fn();
		const off = live.subscribe('spool', { onReconnect }, () => {});
		live.subscribe('spool', {}, () => {});
		latest().accept();
		off();
		latest().close();
		vi.advanceTimersByTime(30000);
		latest().accept();
		expect(onReconnect).not.toHaveBeenCalled();
	});
});
