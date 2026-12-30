#!/usr/bin/env node
// ANIT monthly digests and one-time overviews via the service account.
import {childEnv, inspect} from "./affine_probe.mjs";
import {StdioClientTransport} from "@modelcontextprotocol/sdk/client/stdio.js";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PAYLOAD_PATH = path.join(__dirname, "..", "out", "digest_payload.json");
const ROOT_FOLDER_NAME = "Дайджест проектов [NotebookLM]";

function requireEnv(name) {
  const v = process.env[name];
  if (!v) {
    console.error(`❌ Нет обязательной переменной окружения ${name}`);
    process.exit(1);
  }
  return v;
}

function textOf(result) {
  if (result.isError) throw new Error("AFFiNE отклонил запрос");
  return result.content?.[0]?.text ?? "{}";
}

function jsonOf(result) {
  return JSON.parse(textOf(result));
}

async function main() {
  const raw = await readFile(PAYLOAD_PATH, "utf-8").catch(() => "{}");
  const payload = JSON.parse(raw);
  const digests = Array.isArray(payload) ? payload : (payload.digests ?? []); // на всякий случай — совместимость со старым форматом (плоский массив)
  const overviews = Array.isArray(payload) ? [] : (payload.overviews ?? []);
  const inventory = process.argv[2] === "--inventory";
  const setup = process.argv[2] === "--prepare-root";
  if (!inventory && !setup && digests.length === 0 && overviews.length === 0) {
    console.log("Нет дайджестов/обзоров для пуша (пустой digest_payload.json) — выхожу.");
    return;
  }

  const workspaceId = requireEnv("AFFINE_WORKSPACE_ID");
  if (workspaceId !== "f4224440-719a-4a13-8479-76ca09ceadeb" ||
      process.env.AFFINE_BASE_URL !== "https://know.anitconf.ru") throw Error("Unexpected destination");
  const client = new Client({name:"b24-digest-push",version:"1.1.0"});
  let exitCode = 0;
  try {
    await client.connect(new StdioClientTransport({command:"affine-mcp", stderr:"ignore",
      env:childEnv(process.env,"service",workspaceId)}));
    const call = async (name,args) => jsonOf(await client.callTool({name,arguments:args}));
    const state = await inspect(call,requireEnv("AFFINE_EMAIL"),workspaceId,ROOT_FOLDER_NAME);
    if (!state.create || state.rootMatches > 1) throw Error("Workspace or root conflict");
    const tree = async () => {
      const result = await call("list_organize_nodes",{workspaceId});
      if (result.workspaceId !== workspaceId || !Array.isArray(result.nodes)) throw Error("Invalid tree");
      return result.nodes;
    };
    let nodes = await tree();
    const roots = () => nodes.filter(n => n.type === "folder" &&
      n.data?.trim().toLowerCase() === ROOT_FOLDER_NAME.toLowerCase());
    if (!inventory && !roots().length && state.rootMatches === 0) {
      await call("create_folder",{workspaceId,name:ROOT_FOLDER_NAME});
      nodes = await tree();
    }
    const [root] = roots();
    if (roots().length !== 1 || !root.id || root.parentId !== null || root.data !== ROOT_FOLDER_NAME)
      throw Error("Root not confirmed");

    if (inventory) {
      const {readFileSync} = await import("node:fs");
      const routes = JSON.parse(readFileSync(0,"utf8"));
      const cache = new Map();
      const {checkRoute} = await import("./affine_probe.mjs");
      const lookup = async (name,args) => {
        if (!cache.has(args.title)) cache.set(args.title,await call(name,args));
        return cache.get(args.title);
      };
      const missing = [];
      for (const route of routes) {
        try {
          const result = await checkRoute(lookup,workspaceId,nodes,root.id,route);
          if (Object.values(result).includes("review")) throw Error("review");
          if (Object.values(result).includes("no_link_found")) missing.push(route.gid);
        } catch(e) {
          if (e.message !== "folder") throw e;
          missing.push(route.gid);
        }
      }
      console.log("MISSING_IDS="+JSON.stringify(missing));
      return;
    }
    if (setup) { console.log("ANIT root confirmed"); return; }

    async function findOrCreateFolder(name, parentId) {
      const matches = nodes.filter((n) => n.type === "folder" && n.parentId === parentId && n.data?.trim().toLowerCase() === name.toLowerCase());
      if (matches.length > 1 || (matches.length && matches[0].data !== name)) throw Error("Ambiguous folder");
      if (matches.length) return matches[0];
      const node = jsonOf(await client.callTool({ name: "create_folder", arguments: { name, parentId } }));
      if (!node?.id) throw Error("Missing node ID");
      nodes.push(node);
      return node;
    }

    async function findDocInFolder(title, parentId) {
      const found = await client.callTool({ name: "find_doc_by_title", arguments: { title, limit: 200 } });
      const result = jsonOf(found);
      if (result.truncated !== false || !Array.isArray(result.matches)) throw Error("Incomplete inventory");
      const matches = result.matches;
      for (const m of matches) {
        if (nodes.some((n) => n.type === "doc" && n.parentId === parentId && n.data === m.id)) {
          return m.id;
        }
      }
      return null;
    }

    async function linkDoc(parentId, docId) {
      if (!docId) throw new Error("AFFiNE не подтвердил создание документа");
      jsonOf(await client.callTool({
        name: "add_organize_link",
        arguments: { folderId: parentId, type: "doc", targetId: docId },
      }));
      nodes = await tree();
      if (!nodes.some(n => n.type === "doc" && n.parentId === parentId && n.data === docId))
        throw Error("Document link not confirmed");
    }

    // ── Сгруппировать дайджест + обзор по проекту (group_id) ────────────────
    const byProject = new Map();
    for (const d of digests) {
      if (!byProject.has(d.group_id)) {
        byProject.set(d.group_id, { notebook_name: d.notebook_name, project_type: d.project_type });
      }
      byProject.get(d.group_id).digest = d;
    }
    for (const o of overviews) {
      if (!byProject.has(o.group_id)) {
        byProject.set(o.group_id, { notebook_name: o.notebook_name, project_type: o.project_type });
      }
      byProject.get(o.group_id).overview = o;
    }

    for (const [groupId, p] of byProject) {
      const title = p.notebook_name;
      let stage = "folders";
      console.log("Delivering project");
      try {
        const catName = p.project_type === "internal" ? "Внутренние проекты" : "Клиентские проекты";
        const catFolder = await findOrCreateFolder(catName, root.id);
        const projFolder = await findOrCreateFolder(title, catFolder.id);

        if (p.overview) {
          stage = "overview search";
          const existingId = await findDocInFolder("Обзор", projFolder.id);
          if (existingId) {
            console.log(`  · [Обзор] уже существует (docId=${existingId}) — не перезаписываю`);
          } else {
            stage = "create";
            const created = await client.callTool({
              name: "create_doc_from_markdown",
              arguments: { title: "Обзор", markdown: p.overview.markdown },
            });
            const docId = jsonOf(created).docId;
            stage = "link";
            await linkDoc(projFolder.id, docId);
            console.log(`  ✅ [Обзор] создан (docId=${docId})`);
          }
        }

        if (p.digest) {
          const journalFolder = await findOrCreateFolder("Журнал", projFolder.id);
          const period = p.digest.period_ru;
          stage = "month search";
          const existingId = await findDocInFolder(period, journalFolder.id);
          if (existingId && process.argv[2] === "--missing-only") continue;
          if (existingId) {
            textOf(await client.callTool({
              name: "replace_doc_with_markdown",
              arguments: { docId: existingId, markdown: p.digest.markdown },
            }));
            console.log(`  ✅ [${period}] обновлён (docId=${existingId})`);
          } else {
            stage = "create";
            const created = await client.callTool({
              name: "create_doc_from_markdown",
              arguments: { title: period, markdown: p.digest.markdown },
            });
            const docId = jsonOf(created).docId;
            stage = "link";
            await linkDoc(journalFolder.id, docId);
            console.log(`  ✅ [${period}] создан (docId=${docId})`);
          }
        }
      } catch (e) {
        console.error("AFFiNE project delivery failed", stage);
        exitCode = 1;
      }
    }

  } finally {
    await client.close();
  }

  process.exit(exitCode);
}

main().catch((e) => {
  console.error("AFFiNE delivery failed");
  process.exit(1);
});
