#!/usr/bin/env node
/*
词境 · 上线前热区检查：找出「点不中」的词

用法：
  node 热区检查.js            # 查同目录或上级的 词境.html / index.html；有问题退出码 1
  node 热区检查.js 某文件.html
  node 热区检查.js --all      # 连已放行的一起列出来

规则与页面 buildHotspots() 一致：同一点被多个热区盖住时，面积最小的赢（有 poly 按轮廓面积）。
  1. 可点面积 < 50%：物体一多半点下去会选中别的东西
  2. 数据错误：poly 少于 3 点、外接框和 poly 对不上、坐标出画面、w 指不到词
报出来以后：框不准就改框；矩形圈不准就给 poly 轮廓；本来就是「大物件里有小物件」
（床/被子、车轮/轮毂盖）就加进下面 OK 名单。
*/
const fs = require('fs'), path = require('path');
const MIN = 50, GRID = 40;

// 已人工看过、属于正常嵌套或同物异名，不再报。格式：图名 → 词
const OK = {
  // 大物件上有小物件，点小的出小的，正常
  '01-汽车-4': ['wheel', 'roof'],
  '02-厨房-1': ['stove'],
  '02-厨房-面板2': ['crisper drawer'],
  '03-卧室-1': ['bed'],
  '05-客厅-1': ['TV stand', 'couch', 'rug'],
  '09-书房-1': ['mouse pad', 'desk'],
  '10-餐厅-1': ['placemat'],
  '11-玄关-1': ['console table'],
  '12-后院-1': ['fence'],
  '18-咖啡店-1': ['pastry case'],
  '19-药房-1': ['pickup window'],
  '22-服装店-1': ['clothing rack'],
  '28-走廊楼梯-1': ['banister'],
  // 同物异名，测验里点哪个都算对（见页面 QUIZ_SAME_OBJECT）
  '01-汽车-2': ['touchscreen'],
  '46-超市调料区-1': ['sauce bottle'],
  // 物体上开了传送门；测验时门会让开
  '15-街道路口-1': ['bus shelter'],
  '38-机场外观-1': ['automatic door'],
};

const args = process.argv.slice(2), showAll = args.includes('--all');
const file = args.find(a => !a.startsWith('--')) ||
  [__dirname, path.join(__dirname, '../..')].flatMap(d => ['词境.html', 'index.html'].map(f => path.join(d, f))).find(f => fs.existsSync(f));
if (!file) { console.error('找不到 词境.html / index.html'); process.exit(2); }

function loadSlides(html) {
  const m = /var slides\s*=\s*\[/.exec(html);
  if (!m) { console.error('没找到 slides 数据，页面结构变了，先修本脚本'); process.exit(2); }
  const start = m.index + m[0].length - 1;
  let depth = 0, quote = null, j = start;
  for (; j < html.length; j++) {
    const c = html[j];
    if (quote) { if (c === '\\') j++; else if (c === quote) quote = null; }
    else if (c === '/' && html[j + 1] === '/') j = html.indexOf('\n', j);
    else if (c === '/' && html[j + 1] === '*') j = html.indexOf('*/', j) + 1;
    else if (c === '"' || c === "'") quote = c;
    else if (c === '[' || c === '{') depth++;
    else if ((c === ']' || c === '}') && --depth === 0) break;
  }
  return Function('return ' + html.slice(start, j + 1))();
}

const area = h => h.poly
  ? Math.abs(h.poly.reduce((s, a, i) => { const b = h.poly[(i + 1) % h.poly.length]; return s + a[0] * b[1] - b[0] * a[1]; }, 0)) / 2
  : h.wd * h.ht;
function hit(h, x, y) {
  if (!h.poly) return x >= h.x && x <= h.x + h.wd && y >= h.y && y <= h.y + h.ht;
  let inside = false;
  h.poly.forEach((a, i) => {
    const b = h.poly[(i + 1) % h.poly.length];
    if ((a[1] > y) !== (b[1] > y) && x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]) inside = !inside;
  });
  return inside;
}

const views = [];
(function walk(o) {
  if (!o || typeof o !== 'object') return;
  if (Array.isArray(o.hotspots) && Array.isArray(o.words)) views.push(o);
  for (const k in o) if (k !== 'hotspots' && k !== 'words') walk(o[k]);
})(loadSlides(fs.readFileSync(file, 'utf8')));

const errors = [], low = []; let total = 0, passed = 0;
for (const v of views) {
  const stage = (v.stage || '').replace(/^images\//, '').replace(/^舞台|\.webp$/g, ''), H = v.hotspots;
  const name = h => h.portal !== undefined ? '[门]' : h.panel !== undefined ? `[面板]${h.panel}` : v.words[h.w] && v.words[h.w].terms.en;
  // 与页面同序：面积大→小排层级，同面积时后写的在上
  const rank = H.map((h, i) => i).sort((a, b) => area(H[b]) - area(H[a]) || a - b), z = []; rank.forEach((i, r) => { z[i] = r; });
  H.forEach((h, k) => {
    total++;
    const n = name(h), where = `${stage}: ${n || `第 ${k + 1} 个热区`}`;
    if (!n) return errors.push(`${where} 的 w=${h.w} 指不到词`);
    if (![h.x, h.y, h.wd, h.ht].every(Number.isFinite) || h.wd <= 0 || h.ht <= 0) return errors.push(`${where} 坐标缺失或为 0`);
    if (h.x < -2 || h.y < -2 || h.x + h.wd > 102 || h.y + h.ht > 102)   // 贴边的框出去一点点不影响点击
      errors.push(`${where} 超出画面`);
    if (h.poly) {
      if (h.poly.length < 3) return errors.push(`${where} poly 少于 3 个点`);
      const xs = h.poly.map(p => p[0]), ys = h.poly.map(p => p[1]), box = [Math.min(...xs), Math.min(...ys), Math.max(...xs) - Math.min(...xs), Math.max(...ys) - Math.min(...ys)];
      if ([h.x, h.y, h.wd, h.ht].some((a, i) => Math.abs(a - box[i]) > 0.15)) errors.push(`${where} 外接框和 poly 对不上，应为 ${box.map(b => b.toFixed(1))}`);
    }
    if (h.w === undefined) return;                       // 门/面板入口不是词
    let own = 0, all = 0; const thief = {};
    for (let i = 0; i < GRID; i++) for (let j = 0; j < GRID; j++) {
      const x = h.x + h.wd * (i + .5) / GRID, y = h.y + h.ht * (j + .5) / GRID;
      if (!hit(h, x, y)) continue;
      all++;
      let top = k; H.forEach((o, m) => { if (z[m] > z[top] && hit(o, x, y)) top = m; });
      if (H[top].w === h.w) own++; else thief[name(H[top])] = (thief[name(H[top])] || 0) + 1;
    }
    const pct = Math.round(own / Math.max(all, 1) * 100);
    if (pct >= MIN) return;
    const ok = (OK[stage] || []).includes(n);
    if (ok) passed++;
    if (!ok || showAll) low.push([pct, `${ok ? '（已放行）' : ''}${where} 只有 ${pct}% 可点，主要被 ${Object.entries(thief).sort((a, b) => b[1] - a[1]).slice(0, 2).map(t => t[0]).join('、')} 盖住`]);
  });
}
if (!total) { console.error('一个热区都没读到，数据格式变了，先修本脚本'); process.exit(2); }
errors.forEach(e => console.log('✗ ' + e));
low.sort((a, b) => a[0] - b[0]).forEach(l => console.log((l[1].startsWith('（') ? '  ' : '✗ ') + l[1]));
const bad = errors.length + low.filter(l => !l[1].startsWith('（')).length;
console.log(`${path.basename(file)}：${views.length} 张图 ${total} 个热区，问题 ${bad}，已放行 ${passed}`);
process.exit(bad ? 1 : 0);
