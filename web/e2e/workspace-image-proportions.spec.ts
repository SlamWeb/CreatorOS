import { expect, test } from "@playwright/test";

test("workspace covers preserve the real image ratio and show missing-image feedback", async ({ page, request }, info) => {
  const creatorResponse = await request.post("/api/creators", { data: { display_name: `图片比例-${crypto.randomUUID().slice(0, 8)}` } });
  expect(creatorResponse.ok()).toBeTruthy();
  const creator = await creatorResponse.json();
  const seriesResponse = await request.post(`/api/creators/${creator.id}/series`, { data: { name: "图片比例栏目" } });
  expect(seriesResponse.ok()).toBeTruthy();
  const series = await seriesResponse.json();
  const queue = await request.post(`/api/series/${series.id}/queue`, { data: { request_id: crypto.randomUUID(), topics: [
    { title: "正方形图片" }, { title: "横向图片" }, { title: "竖版图片" }, { title: "丢失图片" },
  ] } });
  expect(queue.ok()).toBeTruthy();
  const { topic_ids: topicIds } = await queue.json();
  const images = ["square", "wide", "portrait", "missing"];
  const dimensions = [[400, 400], [600, 300], [300, 400], [300, 400]];
  const originals: string[] = [];
  page.on("request", event => {
    const url = new URL(event.url());
    if (url.pathname.startsWith("/api/original-image-")) originals.push(url.pathname);
  });
  await page.route("**/api/series/*/topic-library?**", async route => {
    const response = await route.fetch();
    const data = await response.json();
    data.items = data.items.map((item: { id: string }) => {
      const index = topicIds.indexOf(item.id);
      if (index < 0) return item;
      const [preview_width, preview_height] = dimensions[index];
      return { ...item, cover_url: `/api/original-image-${images[index]}`,
        preview_url: `/api/image-proportion-${images[index]}`, preview_width, preview_height };
    });
    await route.fulfill({ response, json: data });
  });
  await page.route("**/api/image-proportion-*", async route => {
    const id = route.request().url().split("-").at(-1);
    if (id === "missing") return route.fulfill({ status: 404, body: "missing" });
    const [width, height] = id === "square" ? [400, 400] : id === "portrait" ? [300, 400] : [600, 300];
    return route.fulfill({ contentType: "image/svg+xml", body: `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}"><rect width="100%" height="100%" fill="#a9c2d8"/></svg>` });
  });
  await page.goto(`/workspace?creator=${creator.id}&series=${series.id}`);
  const square = page.getByRole("img", { name: "正方形图片 · 第一张图片" });
  const wide = page.getByRole("img", { name: "横向图片 · 第一张图片" });
  const portrait = page.getByRole("img", { name: "竖版图片 · 第一张图片" });
  await expect(square).toBeVisible({ timeout: 15000 });
  await expect.poll(() => square.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBe(400);
  await expect.poll(() => wide.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBe(600);
  await expect.poll(() => portrait.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBe(300);
  for (const [image, ratio] of [[square, 1], [wide, 2], [portrait, 0.75]] as const) {
    const box = await image.boundingBox();
    expect(box).toBeTruthy();
    expect(Math.abs(box!.width / box!.height - ratio)).toBeLessThan(0.02);
    await expect(image).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
  }
  await expect(page.getByText("封面暂不可读取")).toBeVisible();
  expect(originals).toEqual([]);
  await page.screenshot({ path: info.outputPath("uncropped-column-covers-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  const mobileSquare = await square.boundingBox();
  expect(mobileSquare).toBeTruthy();
  expect(Math.abs(mobileSquare!.width / mobileSquare!.height - 1)).toBeLessThan(0.02);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("uncropped-column-covers-mobile.png"), fullPage: true });
});

test("column navigation reads preview metadata without loading full work lists", async ({ page, request }, info) => {
  const created = await request.post("/api/creators", { data: { display_name: `近期图片-${crypto.randomUUID().slice(0, 8)}` } });
  expect(created.ok()).toBeTruthy();
  const creator = await created.json();
  const createdSeries = await request.post(`/api/creators/${creator.id}/series`, { data: { name: "图片栏目" } });
  expect(createdSeries.ok()).toBeTruthy();
  const series = await createdSeries.json();
  const other = await request.post(`/api/creators/${creator.id}/series`, { data: { name: "没有封面的栏目" } });
  expect(other.ok()).toBeTruthy();
  const sent: URL[] = [];
  page.on("request", event => { if (event.method() === "GET") sent.push(new URL(event.url())); });
  let releaseWorkspace!: () => void;
  const blockedWorkspace = new Promise<void>(resolve => { releaseWorkspace = resolve; });
  await page.route(url => /\/assets\/WorkspacePage-[^/]+\.js$/.test(url.pathname) || url.pathname === "/src/pages/WorkspacePage.tsx", async route => {
    await blockedWorkspace;
    await route.continue();
  });
  await page.route("**/api/series?preview=true", async route => {
    const response = await route.fetch();
    const body = await response.json() as Array<{ id: string; preview_url?: string }>;
    const target = body.find(item => item.id === series.id)!;
    target.preview_url = "/api/image-proportion-square";
    await route.fulfill({ response, json: body });
  });
  await page.route("**/api/image-proportion-*", route => {
    const square = route.request().url().endsWith("square");
    const [width, height] = square ? [400, 400] : [600, 300];
    return route.fulfill({ contentType: "image/svg+xml", body: `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}"><rect width="100%" height="100%" fill="#a9c2d8"/></svg>` });
  });
  try {
    await page.goto(`/workspace?creator=${creator.id}&series=${series.id}`, { waitUntil: "commit" });
    await expect.poll(() => sent.some(url => url.pathname === "/api/creator-directory")
      && sent.some(url => url.pathname === "/api/series" && url.searchParams.get("preview") === "true")).toBe(true);
  } finally { releaseWorkspace(); }
  const thumbnail = page.getByRole("navigation", { name: "当前账号的栏目" }).getByRole("button", { name: "图片栏目" }).locator("img");
  await expect(thumbnail).toBeVisible({ timeout: 15000 });
  await expect.poll(() => thumbnail.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBe(400);
  await expect(thumbnail).toHaveAttribute("src", /image-proportion-square/);
  await expect(thumbnail).toHaveCSS("object-fit", "cover");
  await expect(page.getByText("还没有选题。", { exact: true })).toBeVisible();
  expect(sent.filter(url => url.pathname === "/api/creator-directory")).toHaveLength(1);
  expect(sent.filter(url => url.pathname === "/api/series")).toHaveLength(1);
  expect(sent.filter(url => url.pathname.endsWith("/topic-library")).map(url => url.pathname)).toEqual([
    `/api/series/${series.id}/topic-library`,
  ]);
  expect(sent.filter(url => url.pathname === "/api/runs")).toEqual([]);
  expect(sent.filter(url => url.pathname === `/api/creators/${creator.id}`)).toEqual([]);
  expect(sent.filter(url => url.pathname === "/api/producer-skills")).toEqual([]);
  expect(sent.filter(url => url.pathname.endsWith("/skills")).map(url => url.search)).toEqual(["?summary=true"]);
  await page.screenshot({ path: info.outputPath("column-cover-thumbnail.png"), fullPage: true });
});

test("the visible page polls active tasks and loads offscreen previews only on approach", async ({ page, request }) => {
  const creator = await request.post("/api/creators", { data: { display_name: `按需读取-${crypto.randomUUID().slice(0, 8)}` } });
  expect(creator.ok()).toBeTruthy();
  const account = await creator.json();
  const created = await request.post(`/api/creators/${account.id}/series`, { data: { name: "按需读取的栏目" } });
  expect(created.ok()).toBeTruthy();
  const series = await created.json();
  const otherName = "另一个空栏目";
  const other = await request.post(`/api/creators/${account.id}/series`, { data: { name: otherName } });
  expect(other.ok()).toBeTruthy();
  const topics = Array.from({ length: 20 }, (_, i) => ({
    id: `on-demand-${i}`, series_id: series.id, selection_state: "queued", available_actions: [],
    title: `受控作品 ${i}`, status: "queued", preview_url: `/api/on-demand-preview-${i}`,
    preview_width: 480, preview_height: 640, production_task_count: i === 0 ? 1 : 0,
  }));
  const sent: URL[] = [];
  let libraryReads = 0;
  await page.clock.install();
  page.on("request", event => { if (event.method() === "GET") sent.push(new URL(event.url())); });
  await page.route(`**/api/series/${series.id}/topic-library?**`, route => {
    libraryReads++;
    const items = topics.map((topic, i) => ({ ...topic, production_task_active_count: libraryReads === 1 && !i ? 1 : 0 }));
    return route.fulfill({ json: { items, page: { offset: 0, limit: 20, total: items.length } } });
  });
  await page.route("**/api/on-demand-preview-*", route => route.fulfill({
    contentType: "image/svg+xml",
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="480" height="640"><rect width="100%" height="100%" fill="#a9c2d8"/></svg>',
  }));
  await page.goto(`/workspace?creator=${account.id}&series=${series.id}`);
  await expect(page.getByRole("button", { name: "1 项制作 · 1 项进行中" })).toBeVisible();
  const previewRequests = () => sent.filter(url => url.pathname.startsWith("/api/on-demand-preview-"));
  await expect.poll(() => previewRequests().length).toBeGreaterThan(0);
  const offscreen = page.getByRole("img", { name: "受控作品 19 · 第一张图片" });
  await expect(offscreen).not.toHaveAttribute("src", /./);
  expect(previewRequests().map(url => url.pathname)).not.toContain("/api/on-demand-preview-19");
  const seriesRequests = () => sent.filter(url => url.pathname === "/api/series").length;
  const inboxRequests = () => sent.filter(url => url.pathname === "/api/work-inbox").length;
  expect(seriesRequests()).toBe(1);
  await page.clock.fastForward(3200);
  await expect(page.getByRole("button", { name: "1 项制作", exact: true })).toBeVisible();
  await expect.poll(seriesRequests).toBe(2);
  const inboxBefore = inboxRequests();
  await page.clock.fastForward(11000);
  await page.getByRole("button", { name: "查看选题 受控作品 1", exact: true }).click();
  await page.getByRole("button", { name: "关闭选题详情" }).click();
  expect(inboxRequests()).toBe(inboxBefore);
  expect(libraryReads).toBe(2);
  expect(seriesRequests()).toBe(2);
  await offscreen.scrollIntoViewIfNeeded();
  await expect(offscreen).toHaveAttribute("src", /on-demand-preview-19$/);
  await expect.poll(() => offscreen.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBe(480);
  const priorY = await page.evaluate(() => window.scrollY);
  expect(priorY).toBeGreaterThan(300);
  const switcher = page.getByRole("navigation", { name: "当前账号的栏目" });
  // Keep the deep scroll position while changing routes, as keyboard history navigation can.
  await switcher.getByRole("button", { name: otherName, exact: true }).evaluate((button: HTMLButtonElement) => button.click());
  await expect(page.getByRole("heading", { name: otherName, exact: true })).toBeVisible();
  await expect(page.getByText("还没有选题。", { exact: true })).toBeVisible();
  await page.goBack();
  await expect(offscreen).toBeVisible();
  await expect.poll(async () => Math.abs(await page.evaluate(() => window.scrollY) - priorY)).toBeLessThan(4);
  expect(libraryReads).toBe(2);
});
