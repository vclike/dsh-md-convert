/**
 * dsh-md-convert — 后台作业与流式 OCR 消费端(v0.6.0)
 *
 * 解决「整 PDF 同步单调用被宿主中断」的 Node 半区:
 *   - spawnStream:        无 shell 子进程 + 逐行 NDJSON 消费 + 进程树终止
 *   - createOcrRun:       消费 lib/py/parallel_ocr.py 协议(start/page/done),
 *                         按 <!--PAGE:NN--> 锚点 upsert 增量写 .md + .progress.json
 *   - startBackgroundConvert: ctx.jobs 后台作业适配(cancel/done/readOutput)
 *   - runProbe/pdfPageCount/estimateEtaSec: 路由决策与 ETA 辅助
 *
 * 协议契约(与 parallel_ocr.py 对齐,勿单方面改动):
 *   {"event":"start","total":N}
 *   {"event":"page","no":3,"md":"<!--PAGE:03-->...<!--/PAGE:03-->","stats":{...}}
 *   {"event":"done","warnings":[...]}            (exit 1 时 warnings 末尾含「致命错误」)
 *   --probe 模式仅输出 {"event":"probe","pages":[{no,tables,formulas,textRegions,stamps}]}
 *   - page 事件乱序到达、失败页也发(锚点内占位注释) → 消费端必须按锚点 upsert
 *   - 断点状态 <name>.state.json 由 Python 侧原子落盘并**独占写**;Node 侧只读
 *     (v0.7.2 W3-2: 校验键 stateKey = 插件版本+渲染倍率+文档指纹(绝对路径|大小|mtime),
 *      键匹配才复用已完成页;默认不再无条件删除 state —— 同文档重复转换从整册重 OCR
 *      变为秒级接续;显式 resume:true 仍沿用 pdf/scale/total 旧校验,不清状态)
 *
 * 错误纪律: createOcrRun **永不 reject**,一切失败收敛为 {ok:false,code,...} 结果对象;
 * 基础设施异常(参数缺失等)才 throw。
 */
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join, resolve } from "node:path";
import os from "node:os";
import { createHash } from "node:crypto";
import { spawn } from "node:child_process";
import readline from "node:readline";
import { fileURLToPath } from "node:url";
import { runAsync } from "./spawn.js";
import { collapseCjkSpaces, joinWrappedCjkLines, stripOutputComments } from "./cjk.js";
import { ERROR_CODES } from "./errors.js";

/** 插件版本(进 state 复用键:算法变了就不能复用旧页结果) */
const PLUGIN_VERSION = (() => {
	try {
		const pkg = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "package.json");
		return JSON.parse(readFileSync(pkg, "utf8")).version ?? "unknown";
	} catch {
		return "unknown";
	}
})();

/**
 * v0.7.2 W3-2: state 复用校验键。
 *
 * 组成 = 插件版本 + 渲染倍率 + 文档指纹(绝对路径|大小|mtimeMs)。
 * 任一项变化即键不同 → 不复用:改算法/改参数/换文件/同名另存都不会拿旧结果。
 * (理论上"内容变了而大小与 mtime 都没变"不在覆盖范围;需要更强保证时改内容哈希。)
 * 取不到指纹(文件不存在等)返回 null,调用方按"不复用"处理。
 */
export function stateKeyFor(pdf, scale) {
	try {
		const abs = resolve(String(pdf));
		const st = statSync(abs);
		const fp = createHash("sha1")
			.update(`${abs}|${st.size}|${Math.round(st.mtimeMs)}`)
			.digest("hex")
			.slice(0, 16);
		return `v${PLUGIN_VERSION}|s${scale}|${fp}`;
	} catch {
		return null;
	}
}

/** 单流 stderr 保留尾字节数(诊断用,防长日志爆内存) */
const STDERR_TAIL_BYTES = 16 * 1024;

/* ------------------------------------------------------------------ 锚点 */

/** 页锚点: <!--PAGE:NN--> ... <!--/PAGE:NN-->(两位补零,>99 自然扩展) */
export const ANCHOR_RE = /<!--PAGE:(\d{2,})-->([\s\S]*?)<!--\/PAGE:\1-->/g;

/**
 * 从既有 md 文本解析锚点页(断点续跑预播种用)。
 * @returns {Map<number, string>} 页号 → 含锚点的完整页块
 */
export function parseAnchoredPages(mdText) {
	const map = new Map();
	if (typeof mdText !== "string" || !mdText) return map;
	ANCHOR_RE.lastIndex = 0;
	let m;
	while ((m = ANCHOR_RE.exec(mdText)) !== null) {
		map.set(parseInt(m[1], 10), m[0]);
	}
	return map;
}

/**
 * 组装完整 markdown: 标题 + 页块按页号升序拼接。
 * @param {Map<number, string>} pageMap
 * @param {string} title 标题行(可空)
 */
export function assembleMd(pageMap, title = "") {
	const pages = [...pageMap.entries()].sort((a, b) => a[0] - b[0]).map(([, v]) => v);
	// 封面重复标题去重: 若第 1 页首个 ## 标题与文档开头 # 标题归一化后一致,去掉重复行
	if (title && pages.length) {
		const norm = (s) => String(s).replace(/^#+\s*/, "").replace(/[\s·•—\-_（）()《》]/g, "");
		const tNorm = norm(title);
		if (tNorm.length >= 4) {
			pages[0] = pages[0].replace(/(<!--PAGE:0*1-->\s*\n\s*)##\s+([^\n]+)\n+/, (m, prefix, h) =>
				norm(h) === tNorm ? prefix : m,
			);
		}
	}
	const head = title ? `${title}\n\n` : "";
	return `${head}${pages.join("\n\n")}${pages.length ? "\n" : ""}`;
}

/** 同文档域名 1/l 混淆自洽校正(如 cgg1.lzlj.com → cggl.lzlj.com,仅当两域名差 1 字符且为 1↔l 时触发) */
export function reconcileSimilarDomains(mdText) {
	const text = String(mdText ?? "");
	const matches = text.match(/\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b/gi);
	if (!matches || matches.length < 2) return { md: text, fixed: 0 };
	const unique = [...new Set(matches.map((d) => d.toLowerCase()))];
	const replaceMap = new Map();
	for (let i = 0; i < unique.length; i++) {
		for (let j = i + 1; j < unique.length; j++) {
			const a = unique[i], b = unique[j];
			if (a.length !== b.length) continue;
			let diffIdx = -1, diffs = 0;
			for (let k = 0; k < a.length; k++) {
				if (a[k] !== b[k]) { diffs++; diffIdx = k; }
			}
			if (diffs === 1) {
				const ca = a[diffIdx], cb = b[diffIdx];
				if (ca === "1" && cb === "l") replaceMap.set(a, b);
				else if (ca === "l" && cb === "1") replaceMap.set(b, a);
			}
		}
	}
	if (!replaceMap.size) return { md: text, fixed: 0 };
	let out = text;
	let fixed = 0;
	for (const [bad, good] of replaceMap.entries()) {
		const re = new RegExp(bad.replace(/\./g, "\\."), "gi");
		out = out.replace(re, () => { fixed++; return good; });
	}
	return { md: out, fixed };
}

/* ------------------------------------------------------------------ 跨页表格 */

const TABLE_LINE_RE = /^\s*\|.*\|\s*$/;
const PAGE_ANCHOR_LINE_RE = /^<!--\/?PAGE:\d+-->$/;

function isTableLine(l) {
	return TABLE_LINE_RE.test(String(l ?? ""));
}
function isSepLine(l) {
	const s = String(l ?? "").trim();
	return isTableLine(s) && s.includes("-") && /^\|[\s:|-]+\|$/.test(s);
}
/** md 管道表格的列数(`| a | b |` → 2) */
function tableWidth(l) {
	return String(l).split("|").length - 2;
}

/**
 * 跨页表格续接合并(v0.7.2,仅用于**最终装配**)。
 *
 * 场景(真实样本):一张表被分页切断 → 上一页块以表格结尾、下一页块以表格开头。
 * `routing_ocr.table_full` 只能看到本页,会把片段首行当表头输出,于是
 * **真正的数据行被"提升"为表头**、一张表变成两张
 * (实测采购文件 97p 扫描件 p4→p5:`| 备注：如需缴纳投标保证金… |  |  |` 成了 p5 的表头)。
 *
 * 合并规则(保守):
 *   - 仅当两表之间只隔空行/页锚点注释,且两表列数相同、都有分隔行时才并;
 *   - 片段首行与上一页表头**文本相同** → 视为重复表头,丢弃;
 *   - 否则**保留片段首行为数据行**(它是被提升的真数据),只丢弃片段的分隔线。
 *
 * 锚点语义不被破坏:续接行并入**上一页块内**(表格之后、该页闭合锚点之前),
 * 片段页块保留自己的锚点,只移除那几行表行。
 *
 * 只在最终装配调用:运行中的增量 md 保持逐页片段(逐页写、可被 job_kill 中断)。
 */
export function mergeCrossPageTables(mdText) {
	const text = String(mdText ?? "");
	if (!text.includes("|")) return text;
	const lines = text.split("\n");

	// 1) 收集所有表格块区间
	const blocks = [];
	for (let i = 0; i < lines.length; i++) {
		if (!isTableLine(lines[i])) continue;
		let j = i;
		while (j + 1 < lines.length && isTableLine(lines[j + 1])) j++;
		const rows = lines.slice(i, j + 1);
		blocks.push({ start: i, end: j, rows, width: tableWidth(rows[0]) });
		i = j;
	}
	if (blocks.length < 2) return text;

	// 2) 相邻块是否构成"跨页续接"
	const pairs = [];
	for (let k = 0; k + 1 < blocks.length; k++) {
		const A = blocks[k], B = blocks[k + 1];
		const between = lines.slice(A.end + 1, B.start);
		if (!between.every((l) => l.trim() === "" || PAGE_ANCHOR_LINE_RE.test(l.trim()))) continue;
		if (A.rows.length < 3 || B.rows.length < 3) continue;
		if (!isSepLine(A.rows[1]) || !isSepLine(B.rows[1])) continue;
		if (A.width !== B.width || A.width < 2) continue;
		pairs.push({ A, B });
	}
	if (!pairs.length) return text;

	// 3) 组装链(一张表连跨 3 页以上时按链一次处理)
	const chains = [];
	for (const p of pairs) {
		const last = chains[chains.length - 1];
		if (last && last.blocks[last.blocks.length - 1] === p.A) last.blocks.push(p.B);
		else chains.push({ blocks: [p.A, p.B] });
	}

	// 被搬空的页号(合并前先记录:删行后位置会漂移,不能事后判断)
	const emptiedPages = new Set();
	for (const ch of chains) {
		for (const b of ch.blocks.slice(1)) {
			for (let i = b.start; i >= 0; i--) {
				const m = /^<!--PAGE:(\d+)-->$/.exec(String(lines[i]).trim());
				if (m) {
					emptiedPages.add(m[1]);
					break;
				}
			}
		}
	}

	// 4) 从后往前应用(索引不漂移)
	const splitCells = (rowLine) => String(rowLine).trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
	const joinCells = (cells) => "| " + cells.join(" | ") + " |";
	for (const ch of [...chains].reverse()) {
		const first = ch.blocks[0];
		const headerOfFirst = first.rows[0];
		const appended = [];
		for (const b of ch.blocks.slice(1)) {
			const dupHeader = b.rows[0] === headerOfFirst;
			const dataRows = dupHeader ? b.rows.slice(2) : [b.rows[0], ...b.rows.slice(2)];
			// 跨页断行孤字合并: 续页首行序号列为空且仅含少量延续片段(如 `| | | 架 |`)→ 拼回上页末行
			if (dataRows.length > 0) {
				const cand = splitCells(dataRows[0]);
				const nonEmpty = cand.filter((c) => c.length > 0).length;
				if (cand.length >= 3 && cand[0] === "" && nonEmpty > 0 && nonEmpty <= Math.max(2, Math.floor(cand.length / 3))) {
					const prevLine = appended.length ? appended[appended.length - 1] : lines[first.end];
					const prevCells = splitCells(prevLine);
					if (prevCells.length === cand.length) {
						const merged = prevCells.map((c, idx) => {
							if (!cand[idx]) return c;
							if (!c) return cand[idx];
							// 中文直接拼接,拉丁/数字间保留空格
							return /[\u4e00-\u9fff]$/.test(c) && /^[\u4e00-\u9fff]/.test(cand[idx])
								? c + cand[idx]
								: `${c} ${cand[idx]}`;
						});
						if (appended.length) appended[appended.length - 1] = joinCells(merged);
						else lines[first.end] = joinCells(merged);
						dataRows.shift();
					}
				}
			}
			appended.push(...dataRows);
		}
		for (const b of [...ch.blocks.slice(1)].reverse()) lines.splice(b.start, b.end - b.start + 1);
		lines.splice(first.end + 1, 0, ...appended);
	}

	// 5) 被搬空的页块补一句说明(v0.7.4):否则整册里出现"空页",读者会以为该页没内容
	//    (实测 97 页扫描件有 11 个这样的页块)。只标注"确实因合并而变空"的页号。
	let out = lines.join("\n");
	if (emptiedPages.size) {
		out = out.replace(/(<!--PAGE:(\d+)-->)([\s\S]*?)(<!--\/PAGE:\2-->)/g, (m, open, no, body, close) => {
			if (!emptiedPages.has(no)) return m;
			if (body.replace(/<!--[\s\S]*?-->/g, "").trim() !== "") return m; // 还有别的正文 → 不是空页
			return `${open}\n\n<!-- 本页内容为上页表格续接(已合并) -->\n\n${close}`;
		});
	}
	return out;
}

/* ------------------------------------------------------------------ NDJSON */

/** 安全解析一行 NDJSON;非 JSON/空行返回 null(协议行只会是 JSON 对象) */
export function parseNdjsonLine(line) {
	const s = String(line ?? "").trim();
	if (!s.startsWith("{")) return null;
	try {
		const v = JSON.parse(s);
		return v && typeof v === "object" ? v : null;
	} catch {
		return null;
	}
}

/* ------------------------------------------------------------------ 进程流 */

/**
 * 无 shell 子进程 + 逐行 stdout 消费 + 进程树终止。
 * - Windows: taskkill /pid <pid> /T /F(杀整棵进程树,Pool worker 一并回收);
 * - POSIX: SIGTERM → 3s 后 SIGKILL。
 * - stdout 协议行经 onLine(已按 \n 切分,UTF-8);stderr 有界收集尾部。
 * - signal 中止 / timeoutMs 超时 → killTree,promise 以 {timedOut,killed} 结案。
 *
 * @returns {{ promise: Promise<{status, signal, stderrTail, error?, timedOut?, killed?}>, killTree: (why?: string) => void }}
 */
export function spawnStream(cmd, args, opts = {}) {
	const { onLine, signal = null, timeoutMs = 0, env = null } = opts;
	let child;
	try {
		child = spawn(cmd, args, { windowsHide: true, stdio: ["ignore", "pipe", "pipe"], ...(env ? { env } : {}) });
	} catch (e) {
		return {
			killTree: () => {},
			promise: Promise.resolve({ status: null, signal: null, stderrTail: "", error: e?.message ?? String(e) }),
		};
	}
	let stderrTail = "";
	let killed = false;
	let timedOut = false;
	let settled = false;
	let timer = null;
	let escrowTimer = null;

	const killTree = () => {
		if (killed || child.pid === undefined) return;
		killed = true;
		if (process.platform === "win32") {
			try {
				spawn("taskkill", ["/pid", String(child.pid), "/T", "/F"], { windowsHide: true, stdio: "ignore" });
			} catch { /* 兜底: close 兜底结案 */ }
		} else {
			try { child.kill("SIGTERM"); } catch { /* 忽略 */ }
			escrowTimer = setTimeout(() => { try { child.kill("SIGKILL"); } catch { /* 忽略 */ } }, 3000);
			if (escrowTimer.unref) escrowTimer.unref();
		}
	};

	const promise = new Promise((resolve) => {
		const finish = (r) => {
			if (settled) return;
			settled = true;
			if (timer) clearTimeout(timer);
			if (escrowTimer) clearTimeout(escrowTimer);
			if (signal) signal.removeEventListener("abort", onAbort);
			resolve({ timedOut, killed, ...r });
		};
		const onAbort = () => killTree();
		if (signal) {
			if (signal.aborted) killTree();
			else signal.addEventListener("abort", onAbort, { once: true });
		}
		if (timeoutMs > 0) {
			timer = setTimeout(() => { timedOut = true; killTree(); }, timeoutMs);
			if (timer.unref) timer.unref();
		}
		child.stdout?.setEncoding("utf8");
		const rl = readline.createInterface({ input: child.stdout });
		rl.on("line", (line) => {
			if (typeof onLine === "function") {
				try { onLine(line); } catch { /* 消费端回调异常不中断进程消费 */ }
			}
		});
		child.stderr?.setEncoding("utf8");
		child.stderr?.on("data", (d) => {
			stderrTail = (stderrTail + d).slice(-STDERR_TAIL_BYTES);
		});
		child.on("error", (e) => finish({ status: null, signal: null, stderrTail, error: e?.message ?? String(e) }));
		child.on("close", (code, sig) => finish({ status: code, signal: sig, stderrTail }));
	});

	return { promise, killTree };
}

/* ------------------------------------------------------------------ 辅助探查 */

/** pypdfium2 页数探查(快速,失败返回 -1;不抛错) */
export async function pdfPageCount(python, pdf, timeoutMs = 30_000) {
	const snippet = "import pypdfium2 as pdfium, sys; print(len(pdfium.PdfDocument(sys.argv[1])))";
	const r = await runAsync(python, ["-c", snippet, String(pdf)], { timeout: timeoutMs });
	if (r.status !== 0) return -1;
	const n = parseInt(`${r.stdout ?? ""}`.trim(), 10);
	return Number.isInteger(n) && n > 0 ? n : -1;
}

/* 每 worker 内存预算字节: 全 ONNX 栈(PP-DocLayoutV2 + RapidOCR + SLANet_plus) 实测 ~0.5GB */
const WORKER_MEM_BUDGET_BYTES = 0.7 * 1024 ** 3;
/* worker 数上限: 全 ONNX 栈在 16-22 核机 6 路并发最优(线程钉死 floor(cpu/workers)) */
const WORKERS_HARD_CAP = 6;

/**
 * 资源感知默认 worker 数(v0.6.1):min(CPU, 4, 内存预算)。
 * 旧口径 min(CPU,8) 只看核数不看内存,内存饱和后并行反比串行更慢,且拖垮整机。
 * @param {object} [p] 注入测试:{cpu, totalMem, cap}
 * @returns {number} ≥1
 */
export function defaultWorkers({ cpu = os.cpus?.()?.length || 4, totalMem = os.totalmem?.() ?? 0, cap = WORKERS_HARD_CAP } = {}) {
	const byMem = totalMem > 0 ? Math.max(1, Math.floor(totalMem / WORKER_MEM_BUDGET_BYTES)) : cap;
	return Math.max(1, Math.min(cpu, cap, byMem));
}

/**
 * ETA 估算 —— **运行前**的静态估计(供调用方/agent 排期)。
 *
 * v0.7.3 W3-8 重标定(按本机真实分布,不沿用单次 bench):
 *   实测 **9 页**真实扫描页(表格密集,workers=4,无争抢)逐页耗时
 *   15.89 / 18.5 / 20.09 / 22.16 / 23.53 / 27.4 / 28.06 / 31.3 / 62.8 s
 *   → 中位 23.5s、**均值 27.7s**、跨度 15.9~62.8s。
 *   默认取 **27s/页**(≈ 均值,偏保守):ETA 用于**排期承诺**,宁可略保守也不要事后惊讶;
 *   旧默认 15s/页来自 bench.md 的单次标定(14.4s/页),对表格密集页偏乐观约 1.8×。
 *   运行中会用**本次实测**自我修正,见 adaptiveEtaSec()。
 */
export function estimateEtaSec(totalPages, workers = 1, perPageSec = 7) {
	if (!Number.isInteger(totalPages) || totalPages <= 0) return null;
	const effective = (workers | 0) > 0 ? (workers | 0) : defaultWorkers();
	const w = Math.max(1, effective);
	const linear = Math.ceil((totalPages * perPageSec) / w);
	// 多 worker 固定开销: ONNX 模型冷加载 ~2-3s(已取消串行写 PNG 阶段)
	return linear + (w > 1 ? 8 : 3);
}

/**
 * 运行中自适应 ETA(v0.7.3 W3-8):用**本次已完成的逐页实测**推算剩余秒数。
 *
 * 为什么需要:运行前的静态估计只能用一个全局均耗,而真实页耗跨度极大
 * (同机实测 18.5~62.8s/页,表格密集页显著更慢)。跑了几页之后已有更好的证据,
 * 就应据实修正——**证据不足时返回 null,不用假数字占位**。
 *
 * @param {object} pageSeconds 逐页耗时 {页号:秒}(progress.json 的既有字段)
 * @param {number} done 已完成页数
 * @param {number} total 总页数
 * @param {number} workers 并行度(0=资源感知默认)
 * @returns {number|null} 预计剩余秒数
 */
export function adaptiveEtaSec(pageSeconds, done, total, workers = 1) {
	const vals = Object.values(pageSeconds ?? {}).filter((v) => Number.isFinite(v) && v > 0);
	if (!vals.length || !(total > 0)) return null;
	const remaining = Math.max(0, total - done);
	if (!remaining) return 0;
	const mean = vals.reduce((a, b) => a + b, 0) / vals.length;
	const w = Math.max(1, (workers | 0) > 0 ? (workers | 0) : defaultWorkers());
	return Math.ceil((remaining * mean) / w);
}

/* ------------------------------------------------------------------ 探针 */

/**
 * 复杂度探针: parallel_ocr.py --probe(仅版面模型,目标 ≤8s + 模型加载)。
 * @returns {Promise<{ok: boolean, pages?: object[], error?: string}>}
 */
export async function runProbe({ python, script, pdf, scale = 2, pages = "1", timeoutMs = 120_000, signal = null }) {
	let probeEvent = null;
	const { promise, killTree } = spawnStream(python, [script, String(pdf), "--scale", String(scale), "--probe", String(pages)], {
		signal,
		timeoutMs,
		onLine: (line) => {
			const ev = parseNdjsonLine(line);
			if (ev?.event === "probe") probeEvent = ev;
		},
	});
	const r = await promise;
	if (probeEvent) {
		if (probeEvent.error) return { ok: false, pages: probeEvent.pages ?? [], error: probeEvent.error };
		return { ok: true, pages: probeEvent.pages ?? [] };
	}
	const tail = r.error ? r.error : (r.stderrTail || "").trim().split("\n").slice(-4).join("\n");
	return {
		ok: false,
		error: r.timedOut
			? `复杂度探针超时(${Math.round(timeoutMs / 1000)}s)已终止:${tail || "(无输出)"}`
			: `复杂度探针执行失败:${tail || `(exit ${r.status})`}`,
	};
}

/* ------------------------------------------------------------------ 增量写入 */

/** 原子写文本: 临时文件 + rename(与 Python 侧 _save_state 同口径) */
function atomicWriteText(path, text) {
	const tmp = `${path}.tmp`;
	writeFileSync(tmp, text, "utf8");
	try {
		renameSync(tmp, path); // Windows 允许覆盖已存在目标
	} catch {
		// 极端场景(杀软锁文件)退化为非原子覆盖
		writeFileSync(path, text, "utf8");
		try { rmSync(tmp, { force: true }); } catch { /* 忽略 */ }
	}
}

/** 读取 Python 侧断点状态(只读;损坏/缺失返回 null) */
function readPythonState(statePath) {
	try {
		if (!statePath || !existsSync(statePath)) return null;
		const st = JSON.parse(readFileSync(statePath, "utf8"));
		return st && typeof st.pages === "object" && st.pages ? st : null;
	} catch {
		return null;
	}
}

/**
 * 消费 parallel_ocr.py 的一次完整 OCR 运行(前台/后台作业共用)。
 *
 * - 每页 page 事件 → 锚点 upsert → 重写 .md(免疫乱序与 resume 重发) + 写 .progress.json;
 * - statePath 始终传给 Python --resume:首跑自动建状态,后续同参数自动接续(增量断点默认开启);
 *   resume=false 时先删旧状态/进度文件(全新语义;旧 md 仅作预播种源,最终被完整覆盖);
 * - 成功结束时按需追加溯源注释(metaComment)。
 *
 * @param {object} opts
 * @param {string} opts.python Python 解释器
 * @param {string} opts.script parallel_ocr.py 绝对路径
 * @param {string} opts.pdf 源 PDF 绝对路径
 * @param {string} opts.mdPath 增量输出 md(= 最终输出路径)
 * @param {string} opts.statePath 断点状态文件(Python 独占写)
 * @param {string} opts.progressPath 进度镜像文件(Node 写)
 * @param {string} [opts.title] md 标题行(如 "# 采购文件")
 * @param {string} [opts.metaComment] 成功结束时追加的溯源注释(可空)
 * @param {number} [opts.scale=2] 渲染倍率
 * @param {number} [opts.workers=0] 0=脚本默认 min(CPU,8);1=进程内快速路径(沙箱/调试)
 * @param {boolean} [opts.resume=false] true=接续既有断点;false=全新运行
 * @param {number} [opts.timeoutMs=0] 前台超时(0=不限;超时 → E_OCR_TIMEOUT,状态已落盘可续跑)
 * @param {AbortSignal|null} [opts.signal] 取消信号(中止 → 进程树终止,cancelled:true)
 * @param {(ev: object) => void} [opts.onEvent] 协议事件回调(start/page/done)
 * @param {Function} [opts.spawnStreamImpl] 注入测试替身
 * @returns {Promise<{ok: boolean, code?: string, error?: string, warnings?: string[],
 *                     mdPath?: string, statePath?: string, progressPath?: string,
 *                     progress?: object, cancelled?: boolean, timedOut?: boolean}>}
 */
export async function createOcrRun(opts) {
	const {
		python, script, pdf, mdPath, statePath, progressPath,
		title = "", metaComment = null,
		scale = 2, workers = 0, resume = false, limitPages = 0, threads = 0, cjkMerge = true,
		timeoutMs = 0, signal = null,
		onEvent = null,
		spawnStreamImpl = spawnStream,
	} = opts;
	try {
		if (!python) throw new Error("python is required");
		if (!pdf || !mdPath || !statePath || !progressPath) throw new Error("pdf/mdPath/statePath/progressPath are required");

		// v0.7.2 W3-2: 默认**复用**而非默认删除 —— 同文档同参数重复转换时接续已完成页,
		// 避免整册重 OCR(97 页扫描件实测 1399s → 复用后秒级)。
		//   默认路径(resume 未显式指定):键一致(插件版本+倍率+文档指纹)且既有 md 有锚点页
		//   → 复用;否则按"全新"处理(清状态**且不预播种**,绝不拿旧结果)。
		//   显式 resume:true 保持旧语义 —— 绝不清状态、不传键(退回 Python 的
		//   pdf/scale/total 校验),因为"继续这份断点"本身就是调用者的明确意图,
		//   且 F3 收尾对账(下面 reconcile)依赖该状态仍在。
		const stateKey = stateKeyFor(pdf, scale);
		const priorState = readPythonState(statePath);
		const mdText = existsSync(mdPath) ? readFileSync(mdPath, "utf8") : "";
		const priorMdPages = parseAnchoredPages(mdText).size;
		const keyMatches = Boolean(stateKey && priorState && priorState.stateKey === stateKey);
		const reusable = resume === true ? true : (keyMatches && priorMdPages > 0);
		// 显式 resume 且旧状态没有键(旧版本产物)→ 不传键,避免把可续跑的断点判成不匹配
		const stateKeyToPass = resume === true && !keyMatches ? null : stateKey;
		if (!reusable) {
			for (const p of [statePath, progressPath]) {
				try { rmSync(p, { force: true }); } catch { /* 忽略 */ }
			}
		}

		// 预播种:复用(含显式 resume)时保留既有锚点页与进度统计
		const pageMap = reusable ? parseAnchoredPages(mdText) : new Map();
		let priorStats = {};
		let priorSeconds = {};
		try {
			if (reusable && existsSync(progressPath)) {
				const prev = JSON.parse(readFileSync(progressPath, "utf8"));
				if (prev && typeof prev.pageStats === "object" && prev.pageStats) priorStats = prev.pageStats;
				if (prev && typeof prev.pageSeconds === "object" && prev.pageSeconds) priorSeconds = prev.pageSeconds;
			}
		} catch { /* 进度镜像是尽力而为的观测文件 */ }

		mkdirSync(dirname(mdPath), { recursive: true });

		let total = null;
		let doneWarnings = null;
		let cjkRemoved = 0; // v0.7.4:扫描件链路中文行间空格归并计数(用于告警)
		let cjkJoined = 0; // v0.7.6:段内硬换行合并处数(用于告警)
		let sawDone = false;

		const emit = (ev) => {
			if (typeof onEvent === "function") {
				try { onEvent(ev); } catch { /* 回调异常不中断 */ }
			}
		};

		let lastMdWriteAt = 0;
		let dirtyPages = 0;
		const writeMd = (force = false) => {
			const now = Date.now();
			if (!force && dirtyPages < 5 && now - lastMdWriteAt < 2000) return;
			atomicWriteText(mdPath, assembleMd(pageMap, title));
			lastMdWriteAt = now;
			dirtyPages = 0;
		};

		const writeProgress = (extra = {}) => {
			try {
				const st = readPythonState(statePath);
				const pages = st?.pages ?? {};
				let done = 0, failed = 0;
				for (const v of Object.values(pages)) {
					if (v === "done") done++;
					else if (v === "failed") failed++;
				}
				atomicWriteText(progressPath, JSON.stringify({
					pdf: String(pdf),
					source: basename(pdf),
					total: total ?? st?.total ?? null,
					done, failed,
					pages,
					pageStats: priorStats,
					pageSeconds: priorSeconds, // v0.6.8 可观测性:逐页 OCR 耗时(秒)
					// v0.7.3 W3-8: 用本次实测逐页耗时推算的**剩余**时间(轮询者可据此改排期;
					// 证据不足时为 null,不编数字)。轮询方读 progress.json 的 etaSec 即可。
					etaSec: adaptiveEtaSec(priorSeconds, done, total ?? st?.total ?? 0, workers),
					warnings: doneWarnings ?? [],
					...extra,
					updatedAt: new Date().toISOString(),
				}, null, "\t"));
			} catch { /* 进度镜像失败不阻断主流程 */ }
		};

		// v0.6.1: workers<=0 → 资源感知默认(内存预算制),显式传给 Python,
		// 避免与 parallel_ocr.py 独立默认口径漂移(单一事实源在 Node 侧)。
		const workerCount = (workers | 0) > 0 ? (workers | 0) : defaultWorkers();
		const spawnArgs = [
			script, String(pdf),
			"--scale", String(scale),
			"--workers", String(workerCount),
			"--resume", statePath,
		];
		if (stateKeyToPass) spawnArgs.push("--state-key", stateKeyToPass); // v0.7.2 W3-2: Python 按同一键校验
		if (limitPages > 0) spawnArgs.push("--limit-pages", String(limitPages)); // v0.7.3 W4-4
		// v0.7.3 速度修复:给每个 worker **钉住线程数**,避免 N 路 worker × 满核线程互相抢。
		// 实测(8 页真实扫描片段,22 核):不钉线程时单页耗时随 worker 数暴涨
		//   —— 2 路中位 39.8s / 4 路 70.9s / 6 路 94.1s,页耗时合计 296s→715s。
		// 必须在 spawn 时就设好(OMP/MKL 在 import numpy/paddle 时读取),故走环境变量。
		const cpuCount = os.cpus?.()?.length || 4;
		const threadsPerWorker = (threads | 0) > 0 ? (threads | 0) : Math.max(1, Math.floor(cpuCount / workerCount));
		const spawnEnv = {
			...process.env,
			DSH_OCR_THREADS: String(threadsPerWorker),
			OMP_NUM_THREADS: String(threadsPerWorker),
			MKL_NUM_THREADS: String(threadsPerWorker),
			OPENBLAS_NUM_THREADS: String(threadsPerWorker),
		};
		const { promise, killTree } = spawnStreamImpl(python, spawnArgs, {
			signal,
			timeoutMs,
			env: spawnEnv,
			onLine: (line) => {
				const ev = parseNdjsonLine(line);
				if (!ev) return;
				if (ev.event === "start") {
					total = typeof ev.total === "number" ? ev.total : null;
					writeProgress();
					emit(ev);
				} else if (ev.event === "page" && Number.isInteger(ev.no)) {
					// 锚点 upsert(同页覆盖)——乱序/重发天然幂等
					// v0.7.4:扫描件链路的中文行间空格归并(与文字层链路一致)。
					// 实测:97 页真实扫描件整册 **468 处**注入(表格单元格内多行 OCR 用 " " 拼接
					// 造成),而文字层类别实测 0 处 —— 同一条缺陷在扫描件链路一直没人治。
					// 放在这里(而不是最终装配)是为了让增量 md 也干净。
					const raw = typeof ev.md === "string" ? ev.md : "";
					let pageMd = raw;
					if (cjkMerge) {
						// v0.7.6:先合并段内硬换行,再归并行内空格。
						// 实测(97 页真实扫描件,UTF-8 严格解码):OCR 按版面栏宽硬换行,
						// 中文词被从中间切开 **415 处** / 55 页 / 占正文行 39.6%
						// ("…执行与搭" ⟶换行⟶ "建,服务内容…")。joinWrappedCjkLines 内部先做
						// 结构保护(实测 415 处候选有 113 处紧邻表格/标题/列表行,直接合并会破坏表格),
						// 且只在页内合并、不跨 <!--PAGE:NN--> 锚点。
						const j = joinWrappedCjkLines(raw);
						if (j.joined > 0) cjkJoined += j.joined;
						// 注意 collapseCjkSpaces() 返回 {md, removed, ...} **对象**,不是字符串
						// (我第一版按字符串用,pageMap 里直接写进了 "[object Object]" —— 由真实扫描件
						//  A/B 与单测同时抓出)
						const m = collapseCjkSpaces(j.md);
						if (m.removed > 0) cjkRemoved += m.removed;
						pageMd = m.md;
					}
					pageMap.set(ev.no, pageMd);
					dirtyPages++;
					if (ev.stats && typeof ev.stats === "object") priorStats[String(ev.no)] = ev.stats;
					if (Number.isFinite(ev.duration)) priorSeconds[String(ev.no)] = ev.duration; // v0.6.8 逐页耗时
					writeMd(false);
					writeProgress();
					emit(ev);
				} else if (ev.event === "done") {
					sawDone = true;
					doneWarnings = Array.isArray(ev.warnings) ? ev.warnings : [];
					writeProgress();
					emit(ev);
				}
			},
		});

		const r = await promise;

		if (signal?.aborted) {
			if (dirtyPages > 0) writeMd(true);
			writeProgress({ status: "cancelled" });
			return {
				ok: false, cancelled: true,
				code: ERROR_CODES.E_OCR_RUN,
				error: "OCR 已取消(进程树已终止);已完成的页保留在 state.json,可 resume 接续",
				mdPath, statePath, progressPath,
			};
		}
		if (r.timedOut) {
			if (dirtyPages > 0) writeMd(true);
			writeProgress({ status: "timeout" });
			return {
				ok: false, timedOut: true,
				code: ERROR_CODES.E_OCR_TIMEOUT,
				error: `OCR 执行超时已终止:${(r.stderrTail || "").trim().split("\n").slice(-3).join("\n") || "(无输出)"}。已完成页已落盘,可用 resume 接续`,
				mdPath, statePath, progressPath,
			};
		}

		// F3 收尾对账:state 标记 done 但 md 无该页 = job_kill/超时窗口在途事件静默丢失。
		// Node 不写 state(captain 裁定,Python 独占),故以 warnings+progress 标注并给出恢复指引;
		// 若不检出,--resume 会跳过这些页 → 最终文档静默缺页,断点恢复路径不闭环。
		const reconcile = () => {
			const st = readPythonState(statePath);
			if (!st?.pages) return null;
			const lost = [];
			for (const [k, v] of Object.entries(st.pages)) {
				const no = Number(k);
				if (v === "done" && Number.isInteger(no) && !pageMap.has(no)) lost.push(no);
			}
			lost.sort((a, b) => a - b);
			return lost.length ? lost : null;
		};
		const lost = reconcile();

		if (r.status === 0 && sawDone) {
			const warnings = doneWarnings ?? [];
			if (cjkRemoved > 0) {
				// 与文字层链路的 `[中文归并]` 告警同一语义:报告**已修复**的注入处数
				warnings.push(`[中文归并] 归并中文行间空格 ${cjkRemoved} 处(表格单元格内多行 OCR 拼接所致)`);
			}
			if (cjkJoined > 0) {
				// v0.7.6:OCR 按版面栏宽硬换行把中文词切开,这是**另一类**缺陷,单独报
				warnings.push(`[断行合并] 合并段内硬换行 ${cjkJoined} 处(OCR 按栏宽换行切开中文词)`);
			}
			if (lost) {
				warnings.push(`对账发现 ${lost.length} 页已在断点状态标记完成但未写入 md(第 ${lost.join("、")} 页):resume 会跳过这些页,请删除 ${basename(statePath)} 后全新重跑,或对该页单独补 OCR`);
			}
			// 成功收尾:重写一次(含标题)+ 跨页表合并 + 同文档域名 1/l 自洽校正 + 追加溯源注释
			const rawAssembled = mergeCrossPageTables(assembleMd(pageMap, title));
			const domFix = reconcileSimilarDomains(rawAssembled);
			if (domFix.fixed > 0) {
				warnings.push(`[域名校验] 同文档自洽校正 ${domFix.fixed} 处 1/l 混淆域名`);
			}
			// 复选框风险显式提示(纯 OCR 无法可靠判断 ☑/□ 勾选状态)
			const cbPages = [];
			for (const [pno, pmd] of [...pageMap.entries()].sort((a, b) => a[0] - b[0])) {
				if (pmd.includes("□")) cbPages.push(pno);
			}
			if (cbPages.length) {
				warnings.push(`[勾选框] 第 ${cbPages.join("、")} 页含复选框(□),本地 OCR 无法可靠判断勾选状态,建议用 engine:"vision" + onlyPages="${cbPages.join(",")}" 复核`);
			}
			const rawFinal = domFix.md + (metaComment ? `${metaComment}\n` : "");
			const finalText = opts.keepPageComments === true ? rawFinal : stripOutputComments(rawFinal);
			// v0.7.14: 公式占位出现时给**可操作**的补救提示(放在 finalText 就绪之后,
			// 避免重复整册装配 —— 这里直接复用已算好的文本)。
			// 实测:缺 ftfy 时公式必然失败,而底层报错极具误导性
			// ("'NoneType' object has no attribute 'predict'"),用户无从下手。
			if (finalText.includes("$$[公式未识别]$$")) {
				warnings.push(
					"[公式] 存在未识别的公式(产物中以 $$[公式未识别]$$ 占位)。常见原因:缺 Python 包 ftfy —— 请执行 python -m pip install ftfy",
				);
			}
			atomicWriteText(mdPath, finalText);
			writeProgress({ status: "done", ...(lost ? { reconciliation: { missingInMd: lost } } : {}) });
			const progress = readProgressSnapshot(progressPath);
			return { ok: true, warnings, mdPath, statePath, progressPath, progress };
		}

		// 非 0 退出:done 已到 → Python 层致命错误(已完成页保留,resumable);否则进程级异常
		writeProgress({ status: "failed", ...(lost ? { reconciliation: { missingInMd: lost } } : {}) });
		if (sawDone) {
			const fatal = (doneWarnings ?? []).filter((w) => String(w).includes("致命错误"));
			const warnings = doneWarnings ?? [];
			if (lost) {
				warnings.push(`对账发现 ${lost.length} 页已在断点状态标记完成但未写入 md(第 ${lost.join("、")} 页):resume 会跳过这些页,请删除 ${basename(statePath)} 后全新重跑,或对该页单独补 OCR`);
			}
			return {
				ok: false,
				code: ERROR_CODES.E_OCR_RUN,
				error: `OCR 致命错误(已完成页可 resume 接续):${fatal.join("; ") || (r.stderrTail || "").trim().split("\n").slice(-3).join("\n") || `(exit ${r.status})`}`,
				warnings,
				mdPath, statePath, progressPath,
				progress: readProgressSnapshot(progressPath),
			};
		}
		return {
			ok: false,
			code: ERROR_CODES.E_OCR_RUN,
			error: `OCR 进程异常退出(exit ${r.status}):${(r.stderrTail || "").trim().split("\n").slice(-4).join("\n") || "(无输出)"}`,
			mdPath, statePath, progressPath,
		};
	} catch (e) {
		return { ok: false, code: ERROR_CODES.E_UNKNOWN, error: e?.message ?? String(e) };
	}
}

/** 读取进度镜像快照(损坏返回 null) */
function readProgressSnapshot(progressPath) {
	try {
		return JSON.parse(readFileSync(progressPath, "utf8"));
	} catch {
		return null;
	}
}

/* ------------------------------------------------------------------ 后台作业 */

/**
 * 把一次 convertFile 型长任务挂到 ctx.jobs 后台作业。
 *
 * 契约(与 dsh-tool-bash/dsh-tool-subagent 一致):
 *   - ctx.get("jobs") 不可用 → 返回 null(调用方走前台降级,不得报错);
 *   - exec.signal 已中止 → throw AbortError(预中止调用判失败);
 *   - v0.6.1 降级链:带 owner 启动 → 宿主拒绝时改无 owner(unowned bucket)启动 →
 *     仍拒绝则返回 {ok:false,reason}(调用方前台降级)。jobs.start 裸调用会让宿主侧
 *     拒绝(如 `session "[object Object]" has no live agent`)打穿整个工具调用——
 *     违反「绝不因缺服务而失败」承诺(2026-10-05 事故;dsh-tabbit installer 同位有此保护)。
 *   - run() 内用任务自有 AbortController(发布 id 后外层取消不再杀作业);
 *   - done 永不 reject(convertFile 自身收敛为结果对象)。
 *
 * @param {object} p
 * @param {object} p.ctx cordis ctx(读 jobs 服务)
 * @param {object} [p.exec] 工具 execute 的 exec(owner/signal)
 * @param {string} p.label 作业标签
 * @param {number|null} [p.etaSec] 预估秒数(仅透传给调用方展示)
 * @param {(signal: AbortSignal, onEvent?: (ev: object) => void) => Promise<object>} p.runFn
 *        真正的长任务(convertFile 等);onEvent 用于 readOutput 进度行
 * @returns {{ ok: true, jobId: string, etaSec?: number, ownerDetached?: true }
 *           | { ok: false, reason: string }
 *           | null}  null 仅表示 jobs 服务不可用(调用方按缺控制器口径降级)
 */
export function startBackgroundConvert({ ctx, exec, label, etaSec = null, runFn }) {
	const jobs = ctx?.get?.("jobs");
	if (!jobs) return null;
	if (exec?.signal?.aborted) {
		const e = new Error("tool call aborted");
		e.name = "AbortError";
		throw e;
	}
	const run = () => {
		const ctrl = new AbortController();
		let progressLine = "started";
		const onEvent = (ev) => {
			if (ev?.event === "start") progressLine = `total ${ev.total} 页处理中`;
			else if (ev?.event === "page") progressLine = `第 ${ev.no} 页完成`;
			else if (ev?.event === "done") progressLine = "done";
		};
		const p = (async () => {
			try {
				return await runFn(ctrl.signal, onEvent);
			} catch (e) {
				// runFn 异常也收敛为结果对象,保证 done 永不 reject
				return { ok: false, code: ERROR_CODES.E_UNKNOWN, error: e?.message ?? String(e) };
			}
		})();
		return {
			cancel: (reason) => ctrl.abort(reason ?? "job killed"),
			// 官方 JobOutcome 契约(dsh-jobs types.d.ts):{status:'completed'|'killed'|'failed', detail?, output?}
			// 必填 status——注册表 settle()/isTerminal 只认三值,缺省=永非终态(F1)。
			// 映射口径:cancelled→killed;成功→completed(富字段并入 detail);其余→failed。
			done: p.then((r) => {
				if (r?.cancelled) {
					return { status: "killed", detail: r.error ?? "job killed" };
				}
				if (r?.ok === true) {
					const target = r.outFile ?? r.mdPath ?? r.output ?? "";
					const extras = [];
					if (r.chain) extras.push(r.chain);
					if (r.mode) extras.push(r.mode);
					if (Array.isArray(r.warnings) && r.warnings.length) extras.push(`${r.warnings.length} 条警告`);
					return {
						status: "completed",
						detail: `${target}${extras.length ? ` (${extras.join(", ")})` : ""}`,
						output: target,
					};
				}
				return { status: "failed", detail: `${r?.code ? `[${r.code}] ` : ""}${r?.error ?? "未知错误"}` };
			}),
			// 官方 JobHooks.readOutput?(): string(F2)——必须返回字符串,否则 job_output 渲染 [object Object]
			readOutput: () => `md_convert 后台作业 ${progressLine}`,
		};
	};
	// v0.6.1 降级链:①带 owner(完成可注入唤醒) → 宿主拒绝则 ②无 owner(unowned bucket,
	// 完成不自动唤醒,调用方须以 warning 注明轮询 job_output) → 仍拒绝则 ③{ok:false}
	// 交调用方前台降级。jobs.start 每次失败的异常只记录,绝不外抛。
	const hasAgent = Boolean(exec?.agent);
	const attempts = [
		...(hasAgent ? [{ owner: exec.agent, degraded: false }] : []),
		{ degraded: hasAgent },
	];
	let lastError = null;
	for (const attempt of attempts) {
		const params = { kind: "md-convert", label: String(label ?? "md_convert"), run };
		if (!attempt.degraded && hasAgent) params.owner = attempt.owner;
		try {
			const jobId = jobs.start(params);
			return {
				ok: true,
				jobId,
				...(etaSec != null ? { etaSec } : {}),
				...(attempt.degraded ? { ownerDetached: true } : {}),
			};
		} catch (e) {
			lastError = e;
		}
	}
	return { ok: false, reason: lastError?.message ?? String(lastError ?? "未知错误") };
}
