const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.join(__dirname, "..");
const web = file => fs.readFileSync(path.join(root, "web", file));
const snapshot = JSON.parse(fs.readFileSync(path.join(root, "data", "stories.json"), "utf8"));

function fixture(isMobile) {
  const nodes = new Map();
  const elements = selector => {
    if (!nodes.has(selector)) nodes.set(selector, {
      addEventListener() {},
      querySelector: () => ({classList:{toggle() {}}}),
      setAttribute() {},
      removeAttribute() {},
      contains: () => false,
    });
    return nodes.get(selector);
  };
  const context = vm.createContext({
    snapshot: structuredClone(snapshot),
    navigator: {},
    document: {querySelector: elements, querySelectorAll: () => [], addEventListener() {}},
    localStorage: {getItem: () => null},
    matchMedia: () => ({matches:isMobile, addEventListener() {}}),
    window: {},
    location: {protocol:"file:", hash:""},
    addEventListener() {},
    requestAnimationFrame() {},
    scrollTo() {},
  });
  const script = [...web("app.html").toString().matchAll(/<script>([\s\S]*?)<\/script>/g)].at(-1)[1];
  vm.runInContext(script.replace(/\bload\(\);\s*\}\s*$/, [
    "D = normalizeData(snapshot);",
    "globalThis.ui = {home, chrome, storyView, ordered, search: doSearch,",
    "  byDate: () => { feedSort = 'date'; }, more: () => { feedLimit += pageSize(); }};",
    "}",
  ].join("\n")), context);
  return {ui:context.ui, nodes, snapshot:context.snapshot};
}

test("mobile feed shows eight stories and opens the rest on demand", () => {
  const {ui} = fixture(true);
  const mobile = ui.home();
  assert.equal((mobile.match(/class="row feed-story"/g) || []).length, 7);
  assert.match(mobile, /Горячая тема/);
  assert.match(mobile, /data-hint="hot"/);
  assert.match(mobile, /<details class="fold" ><summary>Сводка дня/);
  assert.match(mobile, /id="feed-more"/);
  ui.more();
  assert.equal((ui.home().match(/class="row feed-story"/g) || []).length, 15);
  const desktop = fixture(false).ui.home();
  assert.equal((desktop.match(/class="row feed-story"/g) || []).length, 11);
  assert.match(desktop, /<details class="fold" open><summary>Сводка дня/);
});

test("sorting uses latest publication and coverage, and the categories are grouped", () => {
  const {ui, nodes} = fixture(true);
  const old = {id:"old", updated:"2026-11-25T09:00:00Z", sources_count:4, articles_count:5};
  const recent = {id:"recent", updated:"2026-11-28T09:00:00Z", sources_count:2, articles_count:8};
  assert.equal(ui.ordered([old,recent], "date")[0].id, "recent");
  assert.equal(ui.ordered([old,recent], "popular")[0].id, "old");
  ui.byDate();
  assert.doesNotMatch(ui.home(), /Горячая тема/);
  ui.chrome();
  assert.match(nodes.get("#topics").innerHTML, /class="home-link" href="#">Главная/);
  assert.match(nodes.get("#topics").innerHTML, /<details[^>]+id="section-menu"/);
  assert.match(nodes.get("#topics").innerHTML, /#topic\//);
});

test("comparison shows sources without a model response and supports both response shapes", async () => {
  const state = fixture(true);
  const {ui, snapshot, nodes} = state;
  const story = snapshot.stories[0];
  story.ai = null;
  const noModel = ui.storyView(story.id, "compare");
  assert.match(noModel, /class="cmp panes"/);
  assert.match(noModel, /data-side="[a-z]+"/);
  assert.match(noModel, /В подборке нет публикаций|СМИ/);
  assert.doesNotMatch(noModel, /ИИ|OPENROUTER|\.env/);
  assert.doesNotMatch(ui.storyView(story.id), /Telegram|Ground News/);
  assert.match(ui.storyView(story.id), /class="stl"/);
  const group = Object.keys(story.counts).find(group=>story.counts[group]);
  story.ai = {summary:["Краткая сводка"], views:{[group]:{framing:"Уточнение деталей"}}, differences:["Разница"]};
  assert.match(ui.storyView(story.id, "compare"), /Уточнение деталей/);
  assert.match(ui.storyView(story.id), /Краткая сводка/);
  assert.match(ui.storyView(story.id, "headlines"), /class="hl-cols"/);
  story.ai = {...story.ai, common_ground:["Совпадает"], headline_tags:{
    [story.articles[0].id]: {frame:"официальная",loaded:[]},
  }};
  assert.match(ui.storyView(story.id, "compare"), /Совпадает/);
  assert.match(ui.storyView(story.id, "headlines"), /официальная/);
  await ui.search(story.title);
  assert.match(nodes.get("#app").innerHTML, /id="feed-sort"/);
});

test("installable manifest points to real icons at declared sizes", () => {
  const manifest = JSON.parse(web("manifest.webmanifest"));
  assert.equal(manifest.display, "standalone");
  assert.equal(manifest.start_url, "./");
  for (const {src, sizes} of manifest.icons) {
    const icon = web(src);
    assert.equal(icon.subarray(1,4).toString(), "PNG");
    assert.equal(sizes, icon.readUInt32BE(16)+"x"+icon.readUInt32BE(20));
  }
  assert.match(web("app.html").toString(), /rel="manifest" href="manifest.webmanifest"/);
});

test("service worker serves the snapshot offline and leaves search and refresh on the network", async () => {
  const entries = new Map(), handlers = {};
  const scope = "https://example.test/news/";
  const cache = {
    addAll: async urls => { for (const url of urls) entries.set(url, new Response("shell")); },
    put: async (url, response) => entries.set(url, response),
    match: async url => entries.get(url)?.clone(),
  };
  let online = true;
  const context = vm.createContext({
    self: {registration:{scope}, addEventListener: (event, handler)=>{ handlers[event]=handler; }, skipWaiting:async()=>{}},
    caches: {open:async()=>cache},
    URL, Response, Headers, fetch:async()=>{
      if (!online) throw new Error("offline");
      return Response.json({stories:[{id:"saved"}]});
    },
  });
  vm.runInContext(web("sw.js").toString(), context);
  let work;
  handlers.install({waitUntil:value=>{work=value;}});
  await work;
  online = false;
  function request(url, method="GET", mode="cors"){
    let value;
    handlers.fetch({request:{url:scope+url, method, mode}, respondWith:response=>{value=response;}});
    return value;
  }
  const news = await request("api/data");
  assert.equal(news.headers.get("X-QazNews-Offline"), "1");
  assert.deepEqual(await news.json(), {stories:[{id:"saved"}]});
  assert.equal(await (await request("", "GET", "navigate")).text(), "shell");
  assert.equal(request("api/search?q=abc"), undefined);
  assert.equal(request("api/refresh", "POST"), undefined);
});
