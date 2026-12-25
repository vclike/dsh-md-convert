# -*- coding: utf-8 -*-
"""
dsh-md-convert — 页级并行 OCR 主程序(基于 routing_ocr.py 的 RoutingOCR 引擎)

解决「整 PDF 同步单调用被宿主中断」的结构性缺陷:逐页并行 + NDJSON 流式输出 +
断点续跑,供 Node 侧后台作业(lib/core/jobs.js)逐行消费。

CLI:
  python parallel_ocr.py <pdf> [--scale 2] [--workers N]
                             [--resume <state.json>] [--limit-pages N]
                             [--probe "1,5,50"]

NDJSON stdout 协议(逐行 JSON,每行立即 flush;**禁止最后一次性输出**):
  {"event":"start","total":97}
  {"event":"page","no":3,"md":"<!--PAGE:03-->...<!--/PAGE:03-->","stats":{"tables":2,"formulas":0,"textChars":1834}}
  {"event":"done","warnings":["第 5 页处理失败:..."]}
  --probe 模式则只输出: {"event":"probe","pages":[{"no":1,"tables":n,"formulas":n,"textRegions":n,"stamps":n}, ...]}

协议约定:
  - 页号 no 从 1 起;页锚点统一 <!--PAGE:NN-->...<!--/PAGE:NN-->(两位补零,
    >99 页自然扩展为三位);page 事件**完成即发、乱序到达**(并行语义,消费端
    按锚点归位/幂等覆盖,不得假设顺序)
  - 单页失败**不中断整体**:该页仍发 page 事件,md 为锚点内失败占位注释,
    同时记入 done.warnings,state.json 标 failed(--resume 时自动重试)
  - 退出码: 0=正常跑完(含页级降级警告);1=致命错误(打不开 PDF/进程池崩溃,
    此时 done.warnings 末尾附「致命错误」条目,已完成的页仍可 --resume 接续)
  - 诊断/计时一律走 stderr,stdout 只允许协议行
  - stdout/stderr 强制 UTF-8(Windows 管道默认 GBK,必须 reconfigure)

断点续跑(--resume <state.json>):
  - state.json 每页完成立即原子落盘(临时文件 + os.replace),崩溃后重跑
    同命令即跳过 done 页;failed 页自动重试
  - state 与当前任务不匹配(pdf/scale/total 不一致)时忽略旧状态并告警

复杂度探针(--probe "1,5,50",供 auto 路由换轨决策,目标 ≤8s):
  - 仅加载 PP-DocLayout-L 版面模型(不加载表格/公式/RapidOCR),仅渲染抽中页
  - 页码从 1 起、逗号分隔;输出分类区域计数后即退出(不发 start/done)

Windows spawn 语义:全部并行逻辑(multiprocessing.Pool)位于 __main__ 保护内;
worker 进程经 initializer 首次加载一次 RoutingOCR 模型并跨任务复用;
本模块顶层只做轻量 import,可被 spawn 安全地再导入。
--workers 1 特例:进程内顺序执行(不启进程池/不依赖命名管道),行为语义与
Pool(1) 一致,适用于禁用命名管道的受限环境(容器/沙箱)与单机调试。

依赖与环境: 与 routing_ocr.py 相同(paddleocr/paddlex/rapidocr/pypdfium2);
模型缓存于 ~/.paddlex/official_models,齐全后离线可用。
"""
import argparse
import json
import multiprocessing
import os
import sys
import tempfile
import time

os.environ.setdefault("FLAGS_use_mkldnn", "0")
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "true")
os.environ.setdefault("PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT", "false")

import numpy as np
import pypdfium2 as pdfium
from PIL import Image

# routing_ocr.py 是参考实现,此处复用其引擎、渲染口径与多栏阅读顺序
from routing_ocr import (
    FORMULA_LABELS,
    LAYOUT_THRESHOLD,
    ROUTE_TEXT_ALL,
    ROUTE_TITLE,
    STAMP_LABELS,
    RoutingOCR,
    _RapidLayoutAdapter,
    _cap_max_side,
    _detect_ort_gpu,
    adaptive_pad,
    dedup_regions,
    heading_prefix,
    order_boxes_by_columns,
)


# ---------------------------------------------------------------- stdio

def _utf8_stdio():
    """Windows 管道默认编码跟随 ANSI 代码页(GBK),协议输出必须强制 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _emit(obj):
    """stdout 协议行:单行 JSON + 立即 flush(流式语义的关键)。"""
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _log(msg):
    sys.stderr.write("[parallel-ocr] %s\n" % msg)
    sys.stderr.flush()


# ---------------------------------------------------------------- 资源感知默认 worker(全 ONNX 栈)

def _has_rapid_layout():
    import importlib.util
    return importlib.util.find_spec("rapid_layout") is not None


_ONNX_MODE = _has_rapid_layout() and (os.environ.get("DSH_OCR_BACKEND") or "").strip().lower() != "paddle"
# 全 ONNX 栈每 worker 实测 ~0.4-0.6GB (vs 旧 Paddle ~2.45GB)
_WORKER_MEM_BUDGET = (0.7 if _ONNX_MODE else 2.5) * 1024 ** 3
_WORKERS_HARD_CAP = 6 if _ONNX_MODE else 4


def _total_mem_bytes():
    """物理内存总量;取不到返回 0(调用方回退仅按 CPU/上限钳制)。"""
    try:
        if sys.platform == "win32":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return int(st.ullTotalPhys)
            return 0
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except Exception:
        return 0


def _default_workers():
    """资源感知默认: min(CPU, 4, 内存预算)。与 Node 侧 jobs.js defaultWorkers 同口径。"""
    cpu = os.cpu_count() or 4
    mem = _total_mem_bytes()
    by_mem = max(1, int(mem // _WORKER_MEM_BUDGET)) if mem > 0 else _WORKERS_HARD_CAP
    return max(1, min(cpu, _WORKERS_HARD_CAP, by_mem))


# ---------------------------------------------------------------- 协议内容

def page_anchor_md(no, body):
    """页 markdown: 统一锚点包裹。失败/空白页 body 为占位注释或空串。"""
    a = "%02d" % no
    if body:
        return "<!--PAGE:%s-->\n\n%s\n\n<!--/PAGE:%s-->" % (a, body, a)
    return "<!--PAGE:%s-->\n\n<!--/PAGE:%s-->" % (a, a)


def _failed_page_md(no, err):
    return page_anchor_md(no, "<!-- 第%d页OCR失败: %s -->" % (no, str(err).replace("-->", "")[:120]))


# ---------------------------------------------------------------- worker

_ENGINE = None  # worker 进程内全局,initializer 加载一次,跨任务复用
_PDF_DOC = None
_PDF_SCALE = 2.0


def _init_worker(pdf_path=None, scale=2.0):
    """Pool initializer: 钉住线程数 + 加载模型 + 直接打开只读 PDF(零临时 PNG 磁盘 I/O)。"""
    n = int(os.environ.get("DSH_OCR_THREADS") or 0)
    if n > 0:
        for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
            os.environ.setdefault(k, str(n))
    global _ENGINE, _PDF_DOC, _PDF_SCALE
    t0 = time.time()
    _ENGINE = RoutingOCR()
    if pdf_path:
        _PDF_DOC = pdfium.PdfDocument(pdf_path)
        _PDF_SCALE = float(scale)
    dev = "cuda" if _ENGINE._use_cuda else ("dml" if _ENGINE._use_dml else "cpu")
    backend = "onnx" if _ENGINE._onnx_backend else "paddle"
    _log("worker pid=%d backend=%s dev=%s threads=%s 模型加载完成 (%.1fs)"
         % (os.getpid(), backend, dev, n or "auto", time.time() - t0))


def route_page_stats(engine, img_pil, boxes, already_ocred=False):
    """RoutingOCR.route_page 的镜像实现,逐区域路由并收集 stats。
    已同步修复多栏阅读顺序(order_boxes_by_columns)与零漏字兜底。
    """
    parts = []
    stats = {"tables": 0, "formulas": 0, "textChars": 0}
    if not already_ocred:
        engine.begin_page(img_pil)
    try:
        for b in order_boxes_by_columns(boxes, img_pil.width):
            label = b["label"]
            rx1, ry1, rx2, ry2 = [int(v) for v in b["coordinate"]]
            # 防页眉/页脚误判: 落在正文区(y1 > 12% 页高 或 y2 < 88% 页高)的假 header/footer 按正文保留
            if label == "header" and ry1 > img_pil.height * 0.12:
                label = "text"
            elif label == "footer" and ry2 < img_pil.height * 0.88:
                label = "text"
            pad = adaptive_pad(b, boxes) if label in ROUTE_TEXT_ALL else 5
            x1, y1 = max(0, rx1 - pad), max(0, ry1 - pad)
            x2, y2 = min(img_pil.width, rx2 + pad), min(img_pil.height, ry2 + pad)
            crop = img_pil.crop((x1, y1, x2, y2))
            if label in ROUTE_TEXT_ALL:
                text = engine.ocr_text_region(crop, b["coordinate"], x1, y1)
                if text.strip():
                    stats["textChars"] += len(text.strip())
                    if label in ROUTE_TITLE:
                        htxt = text.strip().replace("\n", " ").strip()
                        parts.append(heading_prefix(label, htxt) + htxt)
                    else:
                        parts.append(text.strip())
            elif label == "table":
                stats["tables"] += 1
                try:
                    wired = None
                    if engine.table_cls is not None:
                        cls_res = engine.table_cls.predict(np.array(crop))[0]
                        scores = cls_res["scores"][0]
                        idx = int(np.argmax(scores))
                        names = cls_res["label_names"]
                        wired = bool(names[idx].startswith("wired")) if names and len(names) > idx else True
                    tmd = engine.table_full(crop, wired, 0, page_offset=(x1, y1))
                    parts.append(tmd)
                    stats["textChars"] += len(tmd)
                except Exception as e:
                    parts.append("[表格识别失败: %s]" % str(e)[:80])
            elif label in FORMULA_LABELS:
                stats["formulas"] += 1
                try:
                    fres = engine.formula_engine().predict(np.array(crop))
                    latex = fres[0]["rec_formula"]
                    parts.append("$$ %s $$" % latex)
                except Exception as e:
                    parts.append("$$[公式未识别]$$")
                    stats["formula_failed"] = stats.get("formula_failed", 0) + 1
                    stats.setdefault("formula_first_error", type(e).__name__ + ": " + str(e)[:120])
            elif label in STAMP_LABELS:
                parts.append("<!-- 印章 -->")
        # 零漏字兜底: 若版面模型漏检了非页眉/页脚/页码区域的文本行,从整页 RapidOCR 补回
        if engine._page_lines is not None and boxes:
            txts, page_bxs = engine._page_lines
            all_coords = [b["coordinate"] for b in boxes]
            missed = []
            for line, bx in zip(txts, page_bxs):
                s = str(line).strip() if line else ""
                if not s:
                    continue
                xs = [float(p[0]) for p in bx]
                ys = [float(p[1]) for p in bx]
                if not xs or not ys:
                    continue
                cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
                if not any(c[0] <= cx <= c[2] and c[1] <= cy <= c[3] for c in all_coords):
                    missed.append((cy, cx, s))
            if missed:
                missed.sort(key=lambda t: (round(t[0] / 8.0), t[1]))
                recovered = "\n".join(t[2] for t in missed)
                parts.append(recovered)
                stats["textChars"] += len(recovered)
        elif engine._page_lines is not None and not boxes:
            # 极端情况: 版面模型未检出任何框但 RapidOCR 有字 → 全量保留,绝不产空页
            txts, page_bxs = engine._page_lines
            items = []
            for line, bx in zip(txts, page_bxs):
                s = str(line).strip() if line else ""
                if not s:
                    continue
                ys = [float(p[1]) for p in bx]
                xs = [float(p[0]) for p in bx]
                items.append((sum(ys) / len(ys), sum(xs) / len(xs), s))
            if items:
                items.sort(key=lambda t: (round(t[0] / 8.0), t[1]))
                recovered = "\n".join(t[2] for t in items)
                parts.append(recovered)
                stats["textChars"] += len(recovered)
    finally:
        engine.end_page()
    return parts, stats


def _ocr_page(no):
    """worker 任务: 页号 → 内存直接渲染 → 自动方向纠偏(90°/180°/270°) → 版面 + 路由 → 单页 md + stats。"""
    t0 = time.time()
    try:
        img = _cap_max_side(_PDF_DOC[no - 1].render(scale=_PDF_SCALE).to_pil().convert("RGB"))
        img, rot_deg = _ENGINE.auto_orient_page(img)
        boxes = dedup_regions(_ENGINE.layout.predict(np.array(img))[0]["boxes"])
        parts, stats = route_page_stats(_ENGINE, img, boxes, already_ocred=True)
        if rot_deg:
            stats["rotated"] = rot_deg
        res = {
            "no": no,
            "md": page_anchor_md(no, "\n\n".join(parts)),
            "stats": stats,
            "duration": round(time.time() - t0, 2),
        }
        rot_tag = (" rot=%d°" % rot_deg) if rot_deg else ""
        _log("page %d 完成%s: tables=%d formulas=%d textChars=%d (%.2fs)"
             % (no, rot_tag, stats["tables"], stats["formulas"], stats["textChars"],
                time.time() - t0))
        return res
    except Exception as e:
        _ENGINE.end_page()
        _log("page %d 失败: %s" % (no, str(e)[:200]))
        return {"no": no, "error": str(e)[:300], "duration": round(time.time() - t0, 2)}


# ---------------------------------------------------------------- state

def _load_state(path, pdf_abs, total, scale, state_key=None):
    """读取并校验 state.json;不匹配/损坏时返回 None(旧状态被忽略)。

    v0.7.2 W3-2: 新增 state_key(插件版本+渲染倍率+文档指纹,由 Node 侧计算)。
    键不同 = 文档内容/参数/插件版本已变 → 绝不复用旧页
    (避免"另存为同名 PDF"或"升级后改算法"仍拿旧结果)。
    key 缺失(旧 state 或 CLI 直调)时退回 pdf/scale/total 校验。
    """
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            st = json.load(f)
        if state_key is not None and st.get("stateKey") != state_key:
            _log("state.json 校验键不匹配(文档/参数/插件版本已变),忽略旧状态")
            return None
        if (st.get("pdf") != pdf_abs or int(st.get("total", -1)) != total
                or float(st.get("scale", -1)) != float(scale)):
            _log("state.json 与当前任务不匹配(pdf/scale/total),忽略旧状态")
            return None
        if not isinstance(st.get("pages"), dict):
            return None
        return st
    except Exception as e:
        _log("state.json 读取失败(%s),忽略旧状态" % str(e)[:120])
        return None


def _save_state(path, st):
    """原子落盘: 临时文件 + os.replace(Windows 原子覆盖)。"""
    st["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------- probe

def _parse_probe_pages(spec, total):
    """"1,5,50" → 排序去重并钳制到 [1,total] 的页号列表;空/非法返回 []。"""
    out = []
    for piece in str(spec).split(","):
        piece = piece.strip()
        if not piece:
            continue
        try:
            n = int(piece)
        except ValueError:
            _log("probe 忽略非法页号: %r" % piece)
            continue
        if 1 <= n <= total:
            out.append(n)
        else:
            _log("probe 忽略越界页号: %d (total=%d)" % (n, total))
    return sorted(set(out))


def _run_probe(pdf_path, pages_spec, scale):
    """复杂度探针: 仅版面分析,不跑区域 OCR。只加载 LayoutDetection 单模型。"""
    try:
        pdf = pdfium.PdfDocument(pdf_path)
        total = len(pdf)
    except Exception as e:
        _emit({"event": "probe", "pages": [], "error": "PDF 打开失败: %s" % str(e)[:300]})
        return 1
    wanted = _parse_probe_pages(pages_spec, total)
    if not wanted:
        _emit({"event": "probe", "pages": [], "error": "无有效抽样页号"})
        return 1
    t0 = time.time()
    try:
        if _ONNX_MODE:
            use_cuda, use_dml = _detect_ort_gpu()
            layout = _RapidLayoutAdapter(threshold=LAYOUT_THRESHOLD, threads=min(8, os.cpu_count() or 4),
                                         use_cuda=use_cuda, use_dml=use_dml)
        else:
            from paddleocr import LayoutDetection
            layout = LayoutDetection(model_name="PP-DocLayout-L", threshold=LAYOUT_THRESHOLD)
    except Exception as e:
        _emit({"event": "probe", "pages": [], "error": "版面模型加载失败: %s" % str(e)[:300]})
        return 1
    _log("探针版面模型加载完成 (%.1fs)" % (time.time() - t0))
    pages_out = []
    for no in wanted:
        pt0 = time.time()
        counts = {"tables": 0, "formulas": 0, "textRegions": 0, "stamps": 0}
        try:
            img = _cap_max_side(pdf[no - 1].render(scale=scale).to_pil().convert("RGB"))
            boxes = dedup_regions(layout.predict(np.array(img))[0]["boxes"])
            for b in boxes:
                label = b["label"]
                if label == "table":
                    counts["tables"] += 1
                elif label in FORMULA_LABELS:
                    counts["formulas"] += 1
                elif label in ROUTE_TEXT_ALL:
                    counts["textRegions"] += 1
                elif label in STAMP_LABELS:
                    counts["stamps"] += 1
            _log("probe page %d: %s (%.2fs)" % (no, counts, time.time() - pt0))
        except Exception as e:
            # 单页探针失败记为全零 + error 字段(附加字段不影响消费端已知键)
            counts["error"] = str(e)[:200]
            _log("probe page %d 失败: %s" % (no, str(e)[:200]))
        pages_out.append({"no": no, **counts})
    _log("探针总耗时 %.1fs (含模型加载)" % (time.time() - t0))
    _emit({"event": "probe", "pages": pages_out})
    return 0


# ---------------------------------------------------------------- 主流程

def _run_ocr(pdf_path, args):
    try:
        pdf = pdfium.PdfDocument(pdf_path)
        total = len(pdf)
    except Exception as e:
        msg = str(e)[:300]
        # v0.7.2 W4-5: 加密 PDF 明确文案(此前与普通打开失败混在一起)
        if "password" in msg.lower() or "encrypt" in msg.lower():
            _emit({"event": "done", "warnings": ["致命错误: PDF 已加密,需要密码(本插件暂不支持加密 PDF): %s" % msg]})
            return 1
        _emit({"event": "done", "warnings": ["致命错误: PDF 打开失败: %s" % msg]})
        return 1

    total_eff = min(total, args.limit_pages) if args.limit_pages and args.limit_pages > 0 else total
    workers = args.workers or _default_workers()
    workers = max(1, int(workers))
    # 若有可用 GPU,限制并发 worker <= 2 防多进程占满显存
    if _ONNX_MODE:
        use_cuda, use_dml = _detect_ort_gpu()
        if (use_cuda or use_dml) and workers > 2:
            workers = 2
    # 未由父进程下发 DSH_OCR_THREADS 时,主进程自动按核数均分(防直调 CLI 时 ORT 线程超订)
    if not os.environ.get("DSH_OCR_THREADS"):
        cpu = os.cpu_count() or 4
        os.environ["DSH_OCR_THREADS"] = str(max(1, cpu // workers))
    _emit({"event": "start", "total": total_eff})

    # -- 断点续跑状态
    state = None
    if args.resume:
        state = _load_state(args.resume, os.path.abspath(pdf_path), total_eff, args.scale,
                            getattr(args, "state_key", None))
        if state is None:
            state = {"pdf": os.path.abspath(pdf_path), "total": total_eff,
                     "scale": args.scale, "stateKey": getattr(args, "state_key", None),
                     "pages": {}, "pageWarnings": {}}
        try:
            _save_state(args.resume, state)
        except Exception as e:
            _log("state.json 初始化写入失败(续跑不可用): %s" % str(e)[:160])
            args.resume = None
    page_status = state["pages"] if state else {}
    page_warnings = state["pageWarnings"] if state else {}
    # v0.7.13: 公式失败汇总 [总数, 首个原因](用可变容器,便于 _handle 内 nonlocal 之外的累加)
    _formula_failed_total = [0, None]

    def done_no(n):
        page_status[str(n)] = "done"
        page_warnings.pop(str(n), None)

    def failed_no(n, msg):
        page_status[str(n)] = "failed"
        page_warnings[str(n)] = msg

    def persist():
        if args.resume and state is not None:
            try:
                _save_state(args.resume, state)
            except Exception as e:
                _log("state.json 写入失败: %s" % str(e)[:160])

    todo = [n for n in range(1, total_eff + 1) if page_status.get(str(n)) != "done"]
    skipped = total_eff - len(todo)
    if skipped:
        _log("resume: 跳过已完成 %d 页,待处理 %d 页" % (skipped, len(todo)))

    # -- 并行 OCR 阶段(worker 内直接内存渲染 PDF,零临时 PNG 写盘,渲染与 OCR 完全并行)
    pdf_abs = os.path.abspath(pdf_path)
    t_ocr = time.time()
    fatal = None
    completed = 0
    _log("启动 %d workers(threads=%s) 并行处理 %d 页..."
         % (workers, os.environ.get("DSH_OCR_THREADS", "auto"), len(todo)))

    def _handle(res):
        nonlocal completed
        no = res["no"]
        st = res.get("stats") or {}
        if st.get("formula_failed"):
            _formula_failed_total[0] += int(st["formula_failed"])
            if not _formula_failed_total[1] and st.get("formula_first_error"):
                _formula_failed_total[1] = st["formula_first_error"]
        if "error" in res:
            msg = "第 %d 页处理失败:%s" % (no, res["error"][:200])
            failed_no(no, msg)
            _emit({"event": "page", "no": no,
                   "md": _failed_page_md(no, res["error"]),
                   "stats": {"tables": 0, "formulas": 0, "textChars": 0},
                   "duration": res.get("duration")})
        else:
            done_no(no)
            _emit({"event": "page", "no": no,
                   "md": res["md"], "stats": res["stats"],
                   "duration": res.get("duration")})
        persist()
        completed += 1

    if todo:
        eff_workers = min(workers, len(todo))
        if eff_workers == 1:
            try:
                _init_worker(pdf_abs, args.scale)
                for res in (_ocr_page(no) for no in todo):
                    _handle(res)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                fatal = "单进程执行异常: %s" % str(e)[:300]
                _log(fatal)
        else:
            try:
                with multiprocessing.Pool(
                    processes=eff_workers,
                    initializer=_init_worker,
                    initargs=(pdf_abs, args.scale),
                ) as pool:
                    for res in pool.imap_unordered(_ocr_page, todo, chunksize=1):
                        _handle(res)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                fatal = "进程池异常: %s" % str(e)[:300]
                _log(fatal)
    _log("OCR 阶段完成: 本轮处理 %d/%d 页 (%.1fs)"
         % (completed, len(todo), time.time() - t_ocr))

    # done.warnings 取自实时状态视图: 当前仍处 failed 的页(历史失败页若本轮
    # 重试成功,其警告已随 done_no 移除,不再出现)
    done_warnings = list(page_warnings.values())
    if fatal:
        done_warnings.append("致命错误: %s (已完成页可 --resume 接续)" % fatal)
    # v0.7.13: 公式识别失败汇总(产物里已改为中性占位,原因在这里说明)
    ff, first_err = _formula_failed_total
    if ff:
        done_warnings.append(
            "[公式] %d 处公式未能识别(产物中以 $$[公式未识别]$$ 占位);首个原因:%s"
            % (ff, first_err or "未知")
        )
    _emit({"event": "done", "warnings": done_warnings})
    persist()
    return 1 if fatal else 0


def main():
    _utf8_stdio()
    ap = argparse.ArgumentParser(
        prog="parallel_ocr.py",
        description="页级并行路由 OCR: NDJSON 流式输出 + 断点续跑 + 复杂度探针")
    ap.add_argument("pdf", help="输入 PDF 路径")
    ap.add_argument("--scale", type=float, default=2.0,
                    help="渲染倍率(1=72dpi,默认 2≈144dpi)")
    ap.add_argument("--workers", type=int, default=0,
                    help="并行 worker 数(默认资源感知 min(CPU,4,内存预算);0=取默认;"
                         "1=进程内顺序执行,不启进程池,兼容受限环境与调试)")
    ap.add_argument("--resume", metavar="STATE_JSON", default=None,
                    help="断点续跑状态文件路径(每页完成即原子落盘)")
    ap.add_argument("--state-key", default=None, metavar="KEY",
                    help="state 复用校验键(插件版本+倍率+文档指纹,由 Node 侧计算);"
                         "键不同则忽略旧状态,缺失则退回 pdf/scale/total 校验")
    ap.add_argument("--limit-pages", type=int, default=0, metavar="N",
                    help="只处理前 N 页(冒烟/抽样用;0=不限)")
    ap.add_argument("--probe", metavar="PAGES", default=None,
                    help='复杂度探针: 仅版面分析,如 --probe "1,33,65" (1 起页号,逗号分隔)')
    args = ap.parse_args()

    if args.probe:
        if args.resume or args.limit_pages:
            _log("--probe 模式忽略 --resume/--limit-pages")
        return _run_probe(args.pdf, args.probe, args.scale)
    return _run_ocr(args.pdf, args)


if __name__ == "__main__":
    multiprocessing.freeze_support()  # 无害;冻结打包场景必需
    sys.exit(main())
