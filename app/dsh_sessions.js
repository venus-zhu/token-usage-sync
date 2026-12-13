#!/usr/bin/env node
// dsh_sessions.js —— 解压并提取 DSH 会话用量事件(供 token_widget.py 调用)
// 用法: node dsh_sessions.js <sessionsRoot>
// 输出: JSON 数组 [{"file":...,"mtimeMs":...,"size":...,"events":[{t,seq,model,in,cr,out}]}]
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

const MAGIC = Buffer.from([0x28, 0xB5, 0x2F, 0xFD]);

function decompressAll(buf) {
  // 会话文件是多个 zstd 帧拼接;按 magic 扫描切分,逐帧解压
  const offs = [];
  let i = 0;
  while (true) {
    const idx = buf.indexOf(MAGIC, i);
    if (idx < 0) break;
    offs.push(idx);
    i = idx + 4;
  }
  if (!offs.length) return null;
  const parts = [];
  for (let k = 0; k < offs.length; k++) {
    const s = offs[k];
    const e = (k + 1 < offs.length) ? offs[k + 1] : buf.length;
    try { parts.push(zlib.zstdDecompressSync(buf.subarray(s, e)).toString('utf8')); } catch (err) { /* 跳过坏帧 */ }
  }
  return parts.join('');
}

function findV4Files(root) {
  const out = [];
  const walk = (dir) => {
    let entries;
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch (e) { return; }
    for (const ent of entries) {
      const p = path.join(dir, ent.name);
      if (ent.isDirectory()) walk(p);
      else if (ent.name === 'session.v4.jsonl.zstd') out.push(p);
    }
  };
  walk(root);
  return out;
}

function extract(file) {
  let buf;
  try { buf = fs.readFileSync(file); } catch (e) { return null; }
  const text = decompressAll(buf);
  if (!text) return null;
  const events = [];
  for (const line of text.split(/\r?\n/)) {
    if (!line) continue;
    let o;
    try { o = JSON.parse(line); } catch (e) { continue; }
    if (o.type !== 'assistant/message') continue;
    const d = o.data || {};
    const u = d.usage;
    if (!u) continue;
    const src = ((d.message || {}).source) || {};
    const model = src.model || src.provider || 'unknown';
    events.push({
      t: o.time,
      seq: o.seq,
      model: model,
      in: u.inputTokens || 0,
      cr: u.cacheReadTokens || 0,
      out: u.outputTokens || 0,
    });
  }
  let st = null;
  try { st = fs.statSync(file); } catch (e) {}
  return { file: file, mtimeMs: st ? st.mtimeMs : 0, size: st ? st.size : 0, events: events };
}

const root = process.argv[2];
if (!root || !fs.existsSync(root)) { console.log('[]'); process.exit(0); }
const result = [];
for (const f of findV4Files(root)) {
  const r = extract(f);
  if (r) result.push(r);
}
process.stdout.write(JSON.stringify(result));
