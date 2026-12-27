import type { APIRequestContext, Page, Route } from "@playwright/test";
import { test, expect } from "./fixtures";
import { unique } from "./helpers";

// A grouped library row loads the next block of its spools by itself once its
// "show more" button scrolls into view. These tests pin down that it does, and
// that it stops on its own when an append fails or comes back short instead of
// re-requesting the same block in a tight loop.

const API_BASE =
  process.env.SPOOLMAN_API_URL ?? `${process.env.SPOOLMAN_BASE_URL ?? "http://localhost:8001"}/api/v1`;

const SPOOL_COUNT = 40;

// Tall enough that the button sits in view right after the first block, so the
// observer fires without scrolling and keeps firing for as long as it is re-armed.
test.use({ viewport: { width: 1920, height: 2160 } });

interface Seed {
  filamentId: number;
  location: string;
  spoolIds: number[];
}

async function seed(request: APIRequestContext): Promise<Seed> {
  const location = unique("AutoLoad");
  const res = await request.post(`${API_BASE}/filament`, {
    data: { name: unique("Filament"), density: 1.24, diameter: 1.75, weight: 1000 },
  });
  expect(res.ok()).toBeTruthy();
  const filamentId = (await res.json()).id;
  const spoolIds: number[] = [];
  for (let i = 0; i < SPOOL_COUNT; i++) {
    const spool = await request.post(`${API_BASE}/spool`, { data: { filament_id: filamentId, location } });
    expect(spool.ok()).toBeTruthy();
    spoolIds.push((await spool.json()).id);
  }
  return { filamentId, location, spoolIds };
}

async function cleanup(request: APIRequestContext, s: Seed): Promise<void> {
  // Leave the shared database as the other specs expect it.
  for (const id of s.spoolIds) await request.delete(`${API_BASE}/spool/${id}`);
  await request.delete(`${API_BASE}/filament/${s.filamentId}`);
}

/** Intercept the group's append requests (offset > 0) and count them. */
async function interceptAppends(
  page: Page,
  filamentId: number,
  handle: (route: Route) => Promise<void>,
): Promise<{ count: () => number }> {
  let count = 0;
  await page.route(
    (url) =>
      url.pathname.endsWith("/api/v1/spool") &&
      url.searchParams.get("filament.id") === String(filamentId) &&
      Number(url.searchParams.get("offset") ?? "0") > 0,
    async (route) => {
      count++;
      await handle(route);
    },
  );
  return { count: () => count };
}

/** The library grouped by filament, unlimited, showing only the seeded spools. */
async function openGroup(page: Page, location: string): Promise<void> {
  const query = new URLSearchParams({
    group: "filament",
    size: "all",
    f: `location:${encodeURIComponent(location)}`,
  });
  await page.goto(`/?${query}`);
}

test("a group loads its remaining spools as the show-more button comes into view", async ({ page, request }) => {
  const s = await seed(request);
  try {
    const appends = await interceptAppends(page, s.filamentId, (route) => route.continue());
    await openGroup(page, s.location);

    // 8 up front, then two appends (20 + 12) fill the group without a click.
    await expect.poll(appends.count).toBe(2);
    await expect(page.locator("button.more")).toHaveCount(0);
    await page.waitForTimeout(1000);
    expect(appends.count()).toBe(2);
  } finally {
    await cleanup(request, s);
  }
});

test("a failing append stops auto-loading instead of retrying in a loop", async ({ page, request }) => {
  const s = await seed(request);
  try {
    const appends = await interceptAppends(page, s.filamentId, (route) =>
      route.fulfill({ status: 500, body: "boom" }),
    );
    await openGroup(page, s.location);

    const more = page.locator("button.more");
    await expect(more).toBeVisible();
    await expect.poll(appends.count).toBeGreaterThan(0);
    // Give a runaway loop time to show itself.
    await page.waitForTimeout(2000);
    expect(appends.count()).toBe(1);

    // The button still retries by hand, once per click.
    await more.click();
    await expect.poll(appends.count).toBe(2);
    await page.waitForTimeout(1000);
    expect(appends.count()).toBe(2);
  } finally {
    await cleanup(request, s);
  }
});

test("a short append stops auto-loading instead of retrying in a loop", async ({ page, request }) => {
  const s = await seed(request);
  try {
    // The group still claims 40 spools, but the server has none past the first
    // block, as when spools went away before the live update arrived.
    const appends = await interceptAppends(page, s.filamentId, (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "x-total-count": String(SPOOL_COUNT) },
        body: "[]",
      }),
    );
    await openGroup(page, s.location);

    await expect(page.locator("button.more")).toBeVisible();
    await expect.poll(appends.count).toBeGreaterThan(0);
    await page.waitForTimeout(2000);
    expect(appends.count()).toBe(1);
  } finally {
    await cleanup(request, s);
  }
});
