// No mutation tools. Do not pass the parent environment to the MCP process.
import { readFileSync, existsSync, unlinkSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

export async function checkRoute(call, workspaceId, nodes, root, route) {
  function folder(parent, name) {
    const matches = nodes.filter(n => n.type === 'folder' && n.parentId === parent &&
      typeof n.data === 'string' && n.data.trim().toLowerCase() === name.toLowerCase());
    if (matches.length !== 1 || matches[0].data !== name || !matches[0].id) throw Error('folder');
    return matches[0].id;
  }
  const category = folder(root, route.kind === 'internal' ? 'Внутренние проекты' : 'Клиентские проекты');
  const project = folder(category, route.title);
  const journal = folder(project, 'Журнал');
  async function check(title, parent) {
    const data = await call('find_doc_by_title', {workspaceId,title,limit:200,caseInsensitive:true});
    if (data?.truncated !== false || !Array.isArray(data.matches) || data.query !== title ||
        !(data.workspaceDocCount > 0)) throw Error('inventory');
    let count = 0;
    for (const match of data.matches) {
      const links = nodes.filter(n => n.type === 'doc' && n.data === match.id);
      if (!match.id || links.length !== 1 || match.inTrash !== false) return 'review';
      if (links[0].parentId === parent) {
        if (match.title !== title || ++count > 1) return 'review';
      }
    }
    return count ? 'linked' : 'no_link_found';
  }
  return {overview:await check('Обзор',project), monthly:await check(route.period,journal)};
}

export async function inspect(call, email, workspaceId, rootName, route) {
  const who = await call('current_user', {});
  if (!email || who?.email !== email || !who.id || who.disabled !== false)
    throw Error('identity');
  const spaces = await call('list_workspaces', {});
  if (!Array.isArray(spaces)) throw Error('inventory');
  if (!spaces.some(s => s.id === workspaceId)) return {member:false};
  const space = await call('get_workspace', {id: workspaceId});
  if (space?.id !== workspaceId || space.permissions?.Workspace_Read !== true)
    throw Error('read');
  const tree = await call('list_organize_nodes', {workspaceId});
  if (tree?.workspaceId !== workspaceId || !Array.isArray(tree.nodes)) throw Error('tree');
  const roots = tree.nodes.filter(n => n.type === 'folder' && n.parentId === null &&
    n.data === rootName && n.id);
  const result = {member:true, read:true, create:space.permissions.Workspace_CreateDoc === true,
    rootMatches:roots.length};
  if (route && roots.length === 1) {
    try { result.documents = await checkRoute(call,workspaceId,tree.nodes,roots[0].id,route); }
    catch { result.documents = 'unconfirmed'; }
  }
  return result;
}

export function childEnv(env, mode, workspaceId) {
  const result = {PATH:env.PATH, HOME:env.RUNNER_TEMP, MCP_TRANSPORT:'stdio',
    AFFINE_BASE_URL:env.AFFINE_BASE_URL, AFFINE_WORKSPACE_ID:workspaceId};
  if (mode === 'service') {
    // The default async login can race the first current_user request.
    result.AFFINE_LOGIN_AT_START = 'sync';
    result.AFFINE_EMAIL = env.AFFINE_EMAIL;
    result.AFFINE_PASSWORD = env.AFFINE_SERVICE_PASSWORD;
  } else if (mode === 'delivery') result.AFFINE_API_TOKEN = env.AFFINE_API_TOKEN;
  else throw Error('mode');
  if (!Object.values(result).every(Boolean)) throw Error('configuration');
  return result;
}

async function main() {
  const {Client} = await import('@modelcontextprotocol/sdk/client/index.js');
  const {StdioClientTransport} = await import('@modelcontextprotocol/sdk/client/stdio.js');
  const read = path => readFileSync(path, 'utf8');
  const sync = read('.github/workflows/sync.yml');
  const ids = [...sync.matchAll(/AFFINE_WORKSPACE_ID: ([a-f0-9-]{36})/g)].map(m=>m[1]);
  const candidate = read('.github/workflows/check-affine.yml').match(/==\s*"([a-f0-9-]{36})"/)?.[1];
  const root = read('scripts/affine_digest_push.mjs').match(/const ROOT_FOLDER_NAME = "([^"]+)"/)?.[1];
  if (!candidate || !root || ids.length !== 2 || new Set(ids).size !== 1) throw Error('config');
  const file = process.env.RUNNER_TEMP + '/digest-route.json';
  let route;
  if (existsSync(file)) {
    try { route = JSON.parse(read(file)); } finally { unlinkSync(file); }
  }
  let ready = false;
  for (const [label, mode, id] of [['delivery','delivery',ids[0]],['service-current','service',ids[0]],
                                  ['service-candidate','service',candidate]]) {
    const client = new Client({name:'delivery-check',version:'1'});
    let stage = 'startup';
    try {
      const transport = new StdioClientTransport({command:'affine-mcp', stderr:'ignore',
        env:childEnv(process.env, mode, id)});
      await client.connect(transport);
      const result = await inspect(async (name,args) => {
        stage = name;
        const response = await client.callTool({name,arguments:args});
        if (response.isError) throw Error('tool');
        return JSON.parse(response.content[0].text);
      },process.env.AFFINE_EMAIL,id,root,route);
      console.log(label,JSON.stringify(result));
      if (label === 'delivery') ready = result.rootMatches === 1 && result.create &&
        ['overview','monthly'].every(k => ['linked','no_link_found'].includes(result.documents?.[k]));
    } catch { console.log(label, 'unconfirmed', stage); }
    finally { await client.close(); }
  }
  if (!ready) process.exitCode = 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href)
  main().catch(() => { console.error('Probe incomplete'); process.exitCode = 1; });
