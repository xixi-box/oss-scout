import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
import { test, mock } from 'node:test';

const source = await readFile(new URL('../cloudflare/worker.js', import.meta.url), 'utf8');
const worker = await import(`data:text/javascript;base64,${Buffer.from(
  source + '\nexport { pollOnce };').toString('base64')}`);
const NOW = '2026-11-06T04:00:00.000Z';
const OLD = '2026-11-06T03:00:00.000Z';
const RealDate = Date;

function setup(values = {}) {
  mock.method(globalThis, 'Date', class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [NOW])); }
    static now() { return new RealDate(NOW).getTime(); }
  });
  const stored = new Map(Object.entries(values));
  const puts = [];
  return {
    REPOS: 'a/b', GH_TOKEN: 'fake', INGEST_URL: 'https://dashboard/api/ingest/issues',
    INGEST_TOKEN: 'fake', MY_LOGIN: 'me', stored, puts,
    SEEN: {
      get: async key => stored.get(key) || null,
      put: async (key, value) => { puts.push(key); stored.set(key, value); },
    },
  };
}

function response(value, status = 200, headers = {}) {
  return new Response(JSON.stringify(value), { status, headers });
}
function issue(number) {
  return { number, title: 'Bug', body: 'Reproduce bug', labels: [], comments: 0 };
}
function gqlPage(nodes = [], cursor = null) {
  return { issues: { nodes: nodes.map(it => ({ ...it, labels: { nodes: [] },
    assignees: { nodes: [] }, comments: { totalCount: 0 }, reactions: { totalCount: 0 } })),
  pageInfo: { hasNextPage: Boolean(cursor), endCursor: cursor } } };
}

test('new repositories do not inherit a stale shared watermark', async t => {
  t.after(() => mock.restoreAll());
  const env = setup({ since: OLD, watermarks: JSON.stringify({ 'a/b': OLD }) });
  env.REPOS = 'a/b,c/d';
  mock.method(globalThis, 'fetch', async (_url, options) => {
    const query = JSON.parse(options.body).query;
    assert.match(query, /issues\(first:25,/);
    assert.match(query, /2026-11-06T02:59:00.000Z/);
    assert.match(query, /2026-11-06T03:44:00.000Z/);
    return response({ data: { r0: gqlPage(), r1: gqlPage() } });
  });
  await worker.pollOnce(env);
  assert.equal(JSON.parse(env.stored.get('diag')).ok_repos, 2);
});

test('paused repositories skip discovery and resume with their previous cursor', async t => {
  t.after(() => mock.restoreAll());
  const env = setup({ watermarks: JSON.stringify({ 'a/b': OLD, 'c/d': OLD }) });
  env.REPOS = 'A/B,c/d';
  env.REPO_PARTICIPATION = '1';
  let paused = ['a/b'];
  const queries = [];
  mock.method(globalThis, 'fetch', async (url, options) => {
    const body = JSON.parse(options.body);
    if (url === env.INGEST_URL) {
      assert.equal(body.repo_participation, true);
      assert.equal(options.headers['X-Ingest-Token'], env.INGEST_TOKEN);
      return paused === null ? response({}, 503) : response({paused});
    }
    queries.push(body.query);
    const aliases = [...body.query.matchAll(/(r\d+): repository/g)];
    return response({data: Object.fromEntries(aliases.map(match => [match[1], gqlPage()]))});
  });

  await worker.pollOnce(env);
  assert.doesNotMatch(queries[0], /name:"B"/);
  assert.match(queries[0], /name:"d"/);
  paused = null;
  await worker.pollOnce(env);
  assert.doesNotMatch(queries[1], /name:"B"/);
  paused = [];
  await worker.pollOnce(env);
  assert.match(queries[2], /name:"B"/);
});

test('changed issues follow pagination before advancing the repository watermark', async t => {
  t.after(() => mock.restoreAll());
  const env = setup({ watermarks: JSON.stringify({ 'a/b': OLD }) });
  const delivered = [];
  mock.method(globalThis, 'fetch', async (url, options) => {
    if (url === env.INGEST_URL) {
      delivered.push(...JSON.parse(options.body).issues);
      return response({});
    }
    const query = JSON.parse(options.body).query;
    return response({ data: { r0: query.includes('after:"next"')
      ? gqlPage([issue(2)]) : gqlPage([issue(1)], 'next') } });
  });
  await worker.pollOnce(env);
  assert.deepEqual(delivered.map(x => x.number), [1, 2]);
  assert.equal(JSON.parse(env.stored.get('watermarks'))['a/b'], NOW);
});

test('a failed repository retains its own watermark while successful repositories advance', async t => {
  t.after(() => mock.restoreAll());
  const env = setup({ watermarks: JSON.stringify({ 'a/b': OLD, 'c/d': OLD }) });
  env.REPOS = 'a/b,c/d';
  mock.method(globalThis, 'fetch', async () => response({ data: {
    r0: gqlPage(), r1: null }, errors: [{ path: ['r1'], message: 'unavailable' }] }));
  await worker.pollOnce(env);
  const marks = JSON.parse(env.stored.get('watermarks'));
  assert.equal(marks['a/b'], NOW);
  assert.equal(marks['c/d'], OLD);
});

test('no watermark advances when both direct delivery and durable fallback fail', async t => {
  t.after(() => mock.restoreAll());
  const env = setup({ watermarks: JSON.stringify({ 'a/b': OLD }), since: OLD });
  const put = env.SEEN.put;
  env.SEEN.put = async (key, value) => {
    if (key.startsWith('pending:')) throw new Error('KV quota');
    return put(key, value);
  };
  mock.method(globalThis, 'fetch', async url => url === env.INGEST_URL
    ? response({}, 503) : response({ data: { r0: gqlPage([issue(1)]) } }));
  await assert.rejects(worker.pollOnce(env), /KV quota/);
  assert.equal(env.stored.get('since'), OLD);
  assert.equal(JSON.parse(env.stored.get('watermarks'))['a/b'], OLD);
});

test('fifty repositories use five batched GitHub requests', async t => {
  t.after(() => mock.restoreAll());
  const env = setup();
  env.REPOS = Array.from({ length: 50 }, (_, i) => `a/repo${i}`).join(',');
  let calls = 0;
  mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, 'https://api.github.com/graphql');
    calls++;
    const aliases = [...JSON.parse(options.body).query.matchAll(/(r\d+): repository/g)];
    return response({ data: Object.fromEntries(aliases.map(m => [m[1], gqlPage()])) });
  });
  await worker.pollOnce(env);
  assert.equal(calls, 5);
  assert.equal(Object.keys(JSON.parse(env.stored.get('watermarks'))).length, 50);
});

test('60 repositories fit in six GitHub requests within the existing budget', async t => {
  t.after(() => mock.restoreAll());
  const env = setup();
  env.REPOS = Array.from({ length: 60 }, (_, i) => `a/repo${i}`).join(',');
  let calls = 0;
  mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, 'https://api.github.com/graphql');
    calls++;
    const aliases = [...JSON.parse(options.body).query.matchAll(/(r\d+): repository/g)];
    return response({ data: Object.fromEntries(aliases.map(m => [m[1], gqlPage()])) });
  });
  await worker.pollOnce(env);
  assert.equal(calls, 6);
  assert.equal(JSON.parse(env.stored.get('diag')).ok_repos, 60);
});

test('overlapping cron invocations share the same in-flight scan', async t => {
  t.after(() => mock.restoreAll());
  const env = setup();
  let calls = 0;
  mock.method(globalThis, 'fetch', async () => {
    calls++;
    return response({ data: { r0: gqlPage() } });
  });
  const waiting = [];
  const ctx = { waitUntil: promise => waiting.push(promise) };
  worker.default.scheduled({}, env, ctx);
  worker.default.scheduled({}, env, ctx);
  await Promise.all(waiting);
  assert.equal(calls, 1);
});

test('repeated fallback delivery writes one durable batch instead of spending KV quota again', async t => {
  t.after(() => mock.restoreAll());
  const env = setup();
  mock.method(globalThis, 'fetch', async url => url === env.INGEST_URL
    ? response({}, 503) : response({ data: { r0: gqlPage([issue(1)]) } }));
  await worker.pollOnce(env);
  await worker.pollOnce(env);
  assert.equal(env.puts.filter(key => key.startsWith('pending:')).length, 1);
});


test('stale PR tracking KV never causes PR polling or callback delivery', async t => {
  t.after(() => mock.restoreAll());
  const env = setup({ prs: JSON.stringify(['a/b#1']), pr_since: OLD });
  const calls = [];
  mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push(String(url));
    assert.equal(url, 'https://api.github.com/graphql');
    return response({ data: { r0: gqlPage() } });
  });
  await worker.pollOnce(env);
  assert.deepEqual(calls, ['https://api.github.com/graphql']);
  assert.equal(env.stored.get('pr_since'), OLD);
});


test('warm cursor advances only after a durable delivery', async t => {
  t.after(() => mock.restoreAll());
  const env = setup({watermarks: JSON.stringify({'a/b': OLD})});
  const memory = {};
  mock.method(globalThis, 'fetch', async (url, options) => {
    if (url === env.INGEST_URL) return response({});
    return response({data: {r0: gqlPage([issue(1)])}});
  });
  await worker.pollOnce(env, memory);
  assert.equal(memory['a/b'], NOW);
});


test('edge rejects unauthenticated and unmonitored requests without GitHub calls', async t => {
  t.after(() => mock.restoreAll());
  const env = setup();
  const fn = mock.method(globalThis, 'fetch', async () => { throw new Error('must not fetch'); });
  const url = 'https://worker/internal/v1/issue-context';
  const denied = await worker.default.fetch(new Request(url, {method:'POST', body:'{}'}), env);
  assert.equal(denied.status, 403);
  const unmonitored = await worker.default.fetch(new Request(url, {method:'POST',headers:{'X-Ingest-Token':'fake'},body:JSON.stringify({repo:'other/repo',number:1})}), env);
  assert.equal(unmonitored.status, 400);
  assert.equal(fn.mock.callCount(), 0);
});

test('edge issue context requires complete comment and timeline pages', async t => {
  t.after(() => mock.restoreAll());
  const env = setup();
  mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(options.redirect, 'manual');
    if (url.includes('/comments?')) return response([{id:1,body:'comment'}]);
    if (url.includes('/timeline?')) return response([]);
    return response({number:1,state:'open',comments:1});
  });
  const make = () => new Request('https://worker/internal/v1/issue-context',{method:'POST',headers:{'X-Ingest-Token':'fake'},body:JSON.stringify({repo:'a/b',number:1})});
  const result = await worker.default.fetch(make(),env);
  assert.equal(result.status,200);
  assert.equal((await result.json()).comments.length,1);
  mock.restoreAll();
  mock.method(globalThis,'fetch',async url => url.includes('/comments?') ? response({},503) : url.includes('/timeline?') ? response([]) : response({number:1,state:'open',comments:1}));
  assert.equal((await worker.default.fetch(make(),env)).status,503);
  mock.restoreAll();
  const redirect = mock.method(globalThis, 'fetch', async (_url, options) => {
    assert.equal(options.redirect, 'manual');
    return response({}, 302, {Location:'https://untrusted.invalid/'});
  });
  assert.equal((await worker.default.fetch(make(),env)).status,503);
  assert.equal(redirect.mock.callCount(),3);
});

test('edge PR snapshot validates author and complete count', async t => {
  t.after(() => mock.restoreAll());
  const env = setup();
  const node = {repository:{nameWithOwner:'a/b'},number:2,state:'OPEN',title:'Fix',url:'https://github.com/a/b/pull/2',createdAt:NOW,updatedAt:NOW,closedAt:null};
  mock.method(globalThis,'fetch',async (_url, options)=> {
    const query = JSON.parse(options.body);
    assert.match(query.query,/viewer/);
    return response({data:{viewer:{login:'xixi-box',pullRequests:{totalCount:1,nodes:[node],pageInfo:{hasNextPage:false}}}}});
  });
  const result = await worker.default.fetch(new Request('https://worker/internal/v1/pr-snapshot',{method:'POST',headers:{'X-Ingest-Token':'fake'},body:JSON.stringify({cutoff:null})}),env);
  assert.equal(result.status,200);
  assert.equal((await result.json()).nodes.length,1);
});


test('durable ingress retains failures and hands off unacknowledged batches through KV', async t => {
  t.after(() => mock.restoreAll());
  let DatabaseSync;
  try { ({ DatabaseSync } = await import('node:sqlite')); }
  catch { t.skip('node:sqlite unavailable'); return; }
  const db = new DatabaseSync(':memory:');
  t.after(() => db.close());
  const env = setup();
  let alarm = null;
  const storage = {
    sql: {exec(sql, ...params) {
      const statement = db.prepare(sql);
      if (/^SELECT/i.test(sql)) return {toArray:()=>statement.all(...params)};
      statement.run(...params); return {};
    }},
    transactionSync(fn) { db.exec('BEGIN'); try {fn(); db.exec('COMMIT');} catch(e){db.exec('ROLLBACK');throw e;} },
    async getAlarm(){return alarm;}, async setAlarm(value){alarm=value;}, async deleteAlarm(){alarm=null;},
  };
  const stage = object => new Request('https://internal/stage',{method:'POST',body:JSON.stringify({issues:[object]})});
  const item = {repo:'a/b',number:1,updated_at:NOW};
  let ingress = new worker.IssueIngress({storage},env);
  assert.equal((await ingress.fetch(stage(item))).status,200);
  assert.ok(alarm);
  assert.equal((await ingress.fetch(stage(item))).status,200);
  assert.equal(db.prepare('SELECT COUNT(*) AS n FROM outbox').get().n,1);
  const put = env.SEEN.put;
  env.SEEN.put = async () => { throw new Error('KV unavailable'); };
  mock.method(globalThis,'fetch',async () => { throw new TypeError('Network failure'); });
  await assert.rejects(ingress.alarm(),/KV unavailable/);
  assert.equal(db.prepare('SELECT COUNT(*) AS n FROM outbox WHERE sent IS NULL').get().n,1);
  assert.ok(alarm);
  env.SEEN.put = put;
  mock.restoreAll();
  const redirected = mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, env.INGEST_URL);
    assert.equal(options.redirect,'manual');
    return response({}, 307, {Location:'https://untrusted.invalid/'});
  });
  await ingress.alarm();
  assert.equal(redirected.mock.callCount(),1);
  const pending = env.puts.filter(key => key.startsWith('pending:'));
  assert.equal(pending.length, 1);
  assert.deepEqual(JSON.parse(env.stored.get(pending[0])), {issues:[item]});
  assert.equal(db.prepare('SELECT COUNT(*) AS n FROM outbox WHERE sent IS NULL').get().n,0);
  mock.restoreAll();
  let sends=0;
  const second = {...item, number:2};
  mock.method(globalThis,'fetch',async (_url,options)=>{
    sends++;
    assert.equal(options.redirect, 'manual');
    assert.deepEqual(JSON.parse(options.body).issues,[second]);
    return response({stored:1});
  });
  ingress = new worker.IssueIngress({storage},env);
  await ingress.fetch(stage(second));
  await ingress.alarm();
  assert.equal(sends,1);
  assert.equal(db.prepare('SELECT COUNT(*) AS n FROM outbox WHERE sent IS NULL').get().n,0);
  await ingress.fetch(stage(item));
  await ingress.alarm();
  assert.equal(sends,1);
});


test('edge policy pins repository revision and uses inherited policy only after confirmed 404s', async t => {
  t.after(()=>mock.restoreAll());
  const env=setup();
  const head='a'.repeat(40), content='Keep fixes focused. 中文规则';
  const calls=[];
  mock.method(globalThis,'fetch',async url=>{
    calls.push(url);
    if(url.endsWith('/repos/a/b')) return response({default_branch:'main'});
    if(url.endsWith('/commits/main')) return response({sha:head});
    if(url.includes('/repos/a/b/contents/SECURITY.md')) {
      assert.ok(url.endsWith('?ref='+head));
      return response({},404);
    }
    if(url.includes('/repos/a/b/contents/CONTRIBUTING.md')) {
      assert.ok(url.endsWith('?ref='+head));
      return response({type:'file',encoding:'base64',sha:'b'.repeat(40),size:Buffer.byteLength(content),content:Buffer.from(content).toString('base64')});
    }
    return response({},404);
  });
  const result=await worker.default.fetch(new Request('https://worker/internal/v1/repository-policy',{method:'POST',headers:{'X-Ingest-Token':'fake'},body:JSON.stringify({repo:'a/b'})}),env);
  assert.equal(result.status,200);
  const body=await result.json();
  assert.deepEqual(body.confirmed_absent,['security']);
  assert.equal(body.documents[0].content,content);
  assert.ok(calls.some(url=>url.includes('/repos/a/.github/contents/SECURITY.md')));
});

test('edge competition uses bounded repo queries and preserves the original evidence',async t=>{
  t.after(()=>mock.restoreAll());
  const env=setup();
  const item={number:2,title:'Fix',body:'Fixes #1',state:'open',user:{login:'someone'}};
  mock.method(globalThis,'fetch',async url=>{
    assert.match(new URL(url).searchParams.get('q'),/^repo:a\/b is:pr is:open (?:1|parser)$/);
    return response({items:[item],incomplete_results:false});
  });
  const request=new Request('https://worker/internal/v1/competition-search',{method:'POST',headers:{'X-Ingest-Token':'fake'},body:JSON.stringify({repo:'a/b',terms:['1','parser']})});
  const result=await worker.default.fetch(request,env);
  assert.equal(result.status,200);
  assert.deepEqual((await result.json()).results.map(r=>r.term),['1','parser']);
});


test('edge Feishu index is read-only, checks table binding and normalizes fields', async t=>{
  t.after(()=>mock.restoreAll());
  const env=setup();
  const url='https://worker/internal/v1/feishu-record-index';
  const req=()=>new Request(url,{method:'POST',headers:{'X-Ingest-Token':'fake','X-Feishu-Tenant-Token':'tenant-fixture'},
    body:JSON.stringify({app_token:'app1',table_id:'tbl1',table_name:'扫描发现'})});
  let calls=0;
  mock.method(globalThis,'fetch',async (url,options)=>{
    calls++;
    assert.equal(options.redirect,'manual');
    assert.ok(url.startsWith('https://open.feishu.cn/open-apis/bitable/v1/apps/app1/tables'));
    assert.equal(options.headers.Authorization,'Bearer tenant-fixture');
    assert.ok(!options.method || options.method==='GET');
    if(calls===1) return response({code:0,data:{items:[{name:'扫描发现',table_id:'tbl1'}],has_more:false}});
    return response({code:0,data:{items:[{record_id:'r1',fields:{'键':[{type:'url',text:'a/b#1',link:'https://github.com/a/b/issues/1',extra:'x'}],
      '最终结果':[{type:'text',text:'细筛淘汰'}]}}],has_more:false}});
  });
  const result=await worker.default.fetch(req(),env);
  assert.equal(result.status,200);
  const row=(await result.json()).rows[0];
  assert.equal(row.key,'a/b#1');
  assert.equal(row.fields['最终结果'],'细筛淘汰');
  assert.equal(row.fields['键'][0].extra,undefined);
  assert.equal(row.fields['发现时间'],null);
});
