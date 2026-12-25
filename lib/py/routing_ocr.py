# -*- coding: utf-8 -*-
"""
dsh-md-convert — 模块化 OCR 路由流水线(替换旧 PP-StructureV3 整体管线)

流程(全部本地 CPU,轻量模型优先,性价比优先):
  1. pypdfium2 渲染 PDF 每页(scale 可调,最长边限 1600px)
  2. PP-DocLayout-L 版面分析(阈值 0.3)→ 区域(标签 + 坐标)
  3. 按区域路由:
     - 文字(title/text/abstract/content/reference/...) → RapidOCR
       (自适应 padding + 越界钳制 + 按原区域过滤文本行; 标题层级由版面标签决定)
     - 表格 → TableClassification(有线/无线) + SLANet 结构 + RT-DETR 单元格
       定位 + 整表 RapidOCR 行按中点填格 → 管道表格
       (单列表格 = 文本框 → 递归内部版面分析, 标题由版面模型定)
     - 公式 → FormulaRecognition(PP-FormulaNet_plus-S) → $$ LaTeX $$
     - 印章 → 注释标记
  4. 每页拼装 Markdown, 输出 JSON {ok, md, warnings} 到 stdout

依赖(一次性安装,CPU 即可):
  pip install paddlepaddle paddleocr "paddlex[ocr]" pypdfium2 rapidocr onnxruntime

模型(安装时联网预下载到 ~/.paddlex/official_models/, 之后完全离线):
  PP-DocLayout-L / PP-LCNet_x1_0_table_cls / SLANeXt_wired / SLANet_plus /
  RT-DETR-L_wired_table_cell_det / RT-DETR-L_wireless_table_cell_det /
  PP-FormulaNet_plus-S
  RapidOCR 模型随包自带(PP-OCRv6 ONNX), 零下载。
  运行 `dsh-md-convert deps` 预下载; 缓存齐全后零网络(离线模式)。
"""
import json
import os
import sys
import time

os.environ.setdefault("FLAGS_use_mkldnn", "0")
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "true")
os.environ.setdefault("PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT", "false")

import numpy as np
import pypdfium2 as pdfium

# 渲染/输入图片最大边长(像素): 实测 1280px 与 1600px 在扫描件字数完全一致且提速 ~15%;
# 可经 DSH_OCR_MAX_SIDE=1600 覆盖(极小字号场景)。
MAX_SIDE = int(os.environ.get("DSH_OCR_MAX_SIDE") or 1280)
LAYOUT_THRESHOLD = 0.3

# 路由表: 版面标签 → 路由 (兼容 PP-DocLayoutV2 25 类与 PP-DocLayout-L)
ROUTE_TITLE = {"paragraph_title", "doc_title", "table_title", "chart_title", "figure_title"}  # 标题 → ##
ROUTE_TEXT = {
    "text", "abstract", "content", "reference", "reference_content",
    "footnote", "aside_text", "algorithm", "vertical_text", "vision_footnote",
}  # 正文段落
ROUTE_TEXT_ALL = ROUTE_TITLE | ROUTE_TEXT
FORMULA_LABELS = {"formula", "formula_title", "display_formula", "inline_formula"}
STAMP_LABELS = {"seal", "stamp"}


def _detect_ort_threads():
    """读取每 worker 线程配额(DSH_OCR_THREADS / MDC_OCR_THREADS)。0=未指定。"""
    for key in ("DSH_OCR_THREADS", "MDC_OCR_THREADS"):
        val = os.environ.get(key)
        if val:
            try:
                n = int(val)
                if n > 0:
                    return n
            except ValueError:
                pass
    return 0


def _detect_ort_gpu():
    """安全探测 ONNX Runtime GPU 可用性(兼容外接显卡坞热插拔:未连接自动退回 CPU,绝不报错)。

    返回 (use_cuda: bool, use_dml: bool)。可通过 DSH_OCR_DEVICE=cpu|cuda|dml|auto 覆写。
    """
    pref = (os.environ.get("DSH_OCR_DEVICE") or "auto").strip().lower()
    if pref == "cpu":
        return False, False
    try:
        import onnxruntime as ort
        providers = ort.get_available_providers()
    except Exception:
        return False, False
    if pref in ("auto", "cuda") and "CUDAExecutionProvider" in providers:
        # 实测显卡坞是否真在线(避免装了 onnxruntime-gpu 但拔掉显卡坞时初始化异常)
        try:
            import subprocess
            r = subprocess.run(["nvidia-smi", "-L"], capture_output=True, timeout=3)
            if r.returncode == 0 and b"GPU" in r.stdout:
                return True, False
        except Exception:
            pass
    if pref in ("auto", "dml") and "DmlExecutionProvider" in providers:
        return False, True
    return False, False


def _ort_engine_cfg(threads=0, use_cuda=False, use_dml=False):
    cfg = {}
    if threads > 0:
        cfg["intra_op_num_threads"] = threads
        cfg["inter_op_num_threads"] = 1
    if use_cuda:
        cfg["use_cuda"] = True
    elif use_dml:
        cfg["use_dml"] = True
    return cfg


class _RapidLayoutAdapter:
    """将 rapid_layout.RapidLayout 适配为与 paddleocr.LayoutDetection 一致的 predict() 接口。"""

    def __init__(self, threshold=LAYOUT_THRESHOLD, threads=0, use_cuda=False, use_dml=False):
        from rapid_layout import RapidLayout, RapidLayoutInput, ModelType
        model_name = (os.environ.get("DSH_OCR_LAYOUT_MODEL") or "pp_doc_layoutv2").strip().lower()
        model_map = {
            "pp_doc_layoutv2": ModelType.PP_DOC_LAYOUTV2,
            "pp_doc_layoutv3": ModelType.PP_DOC_LAYOUTV3,
            "doclayout_docstructbench": ModelType.DOCLAYOUT_DOCSTRUCTBENCH,
        }
        mt = model_map.get(model_name, ModelType.PP_DOC_LAYOUTV2)
        eng_cfg = _ort_engine_cfg(threads, use_cuda, use_dml)
        try:
            self._eng = RapidLayout(cfg=RapidLayoutInput(
                model_type=mt, conf_thresh=threshold, engine_cfg=eng_cfg,
            ))
        except Exception:
            if use_cuda or use_dml:
                # 显卡坞拔出/驱动异常时无感降级 CPU
                self._eng = RapidLayout(cfg=RapidLayoutInput(
                    model_type=mt, conf_thresh=threshold, engine_cfg=_ort_engine_cfg(threads),
                ))
            else:
                raise

    def predict(self, img_arr):
        res = self._eng(img_arr)
        boxes_out = []
        raw_boxes = getattr(res, "boxes", None)
        names = getattr(res, "class_names", None) or []
        scores = getattr(res, "scores", None)
        if raw_boxes is not None and len(raw_boxes) > 0:
            for i, b in enumerate(raw_boxes):
                lbl = str(names[i]) if i < len(names) else "text"
                sc = float(scores[i]) if scores is not None and i < len(scores) else 1.0
                boxes_out.append({
                    "label": lbl,
                    "score": sc,
                    "coordinate": [float(b[0]), float(b[1]), float(b[2]), float(b[3])],
                })
        return [{"boxes": boxes_out}]


def _cluster_coords(vals, tol=10.0):
    """将相近的网格线坐标聚类为中心值列表(升序)。"""
    if not vals:
        return []
    sv = sorted(vals)
    clusters = [[sv[0]]]
    for v in sv[1:]:
        if v - clusters[-1][-1] <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def extract_wired_table_opencv(crop_arr, txts, bxs):
    """OpenCV 有线表格快路径(~15-25ms): 形态学格线 → 连通域单元格 → 覆盖率守卫 → Markdown 网格。

    准确性守卫:
      - 仅当检测到 >=2 行且 >=2 列, 且裁图内 OCR 文本行至少 85% 落入单元格时才采纳;
      - 否则返回 None,由调用方无缝回退到 RapidTable(SLANet_plus) 神经网络识别,绝不静默丢字;
      - 若检出单列表格(文本框),返回 "__TEXTBOX__" 交给递归版面分析。
    """
    try:
        import cv2
    except Exception:
        return None
    H, W = crop_arr.shape[:2]
    if H < 40 or W < 40:
        return None

    gray = cv2.cvtColor(crop_arr, cv2.COLOR_RGB2GRAY)
    bw = cv2.adaptiveThreshold(~gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 15, -2)

    h_len = max(15, W // 35)
    v_len = max(15, H // 35)
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_len, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_len))
    h_lines = cv2.dilate(cv2.erode(bw, h_kernel), h_kernel)
    v_lines = cv2.dilate(cv2.erode(bw, v_kernel), v_kernel)
    # 轻微水平/垂直闭运算,桥接扫描件细线上的 2-3px 断口(防止相邻行单元格穿透合并)
    h_lines = cv2.morphologyEx(h_lines, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 1)))
    v_lines = cv2.morphologyEx(v_lines, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 7)))

    # 轻微膨胀桥接交叉点
    grid = cv2.add(h_lines, v_lines)
    grid = cv2.dilate(grid, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)), iterations=1)

    # 必须有竖线(至少 2 列)且有横线或跨页竖向分栏线
    if int(np.count_nonzero(v_lines)) < H * 1.5:
        return None
    if int(np.count_nonzero(h_lines)) < W * 0.4 and int(np.count_nonzero(v_lines)) < H * 2.5:
        return None

    # 表格外框
    ys_nz, xs_nz = np.where(grid > 0)
    if len(xs_nz) == 0:
        return None
    gx1, gx2 = int(xs_nz.min()), int(xs_nz.max())
    gy1, gy2 = int(ys_nz.min()), int(ys_nz.max())
    if (gx2 - gx1) < W * 0.45 or (gy2 - gy1) < H * 0.45:
        return None

    # 封闭外框四边(跨页切断的表格常缺顶边或底边,封口后连通域能把跨页单行多列表也精准切格)
    sub_grid = grid[gy1:gy2 + 1, gx1:gx2 + 1].copy()
    sub_grid[0:2, :] = 255
    sub_grid[-2:, :] = 255
    sub_grid[:, 0:2] = 255
    sub_grid[:, -2:] = 255

    # 反转网格求封闭白色连通域 = 真实单元格(天然免疫单元格内文字/噪点,支持合并单元格)
    sub_inv = cv2.bitwise_not(sub_grid)
    num_labels, _labels, stats, _centroids = cv2.connectedComponentsWithStats(sub_inv, connectivity=4)
    gw, gh = gx2 - gx1 + 1, gy2 - gy1 + 1
    cells = []
    for i in range(1, num_labels):
        cx0 = int(stats[i, cv2.CC_STAT_LEFT])
        cy0 = int(stats[i, cv2.CC_STAT_TOP])
        cw = int(stats[i, cv2.CC_STAT_WIDTH])
        ch = int(stats[i, cv2.CC_STAT_HEIGHT])
        if cw < 16 or ch < 12:
            continue
        if cw > gw * 0.96 and ch > gh * 0.96:
            continue
        cells.append((gx1 + cx0, gy1 + cy0, gx1 + cx0 + cw, gy1 + cy0 + ch))

    if len(cells) < 2:
        return None

    # 聚类行/列边界(紧凑横表行高约 20px,行容差取 6px 防误并相邻行)
    row_tops = _cluster_coords([c[1] for c in cells], tol=6.0)
    # 过滤仅出现在极少数行(如单行内嵌复选框/子框)的伪列边界,避免 3 列表被误拆成 4 列
    raw_col_lefts = _cluster_coords([c[0] for c in cells], tol=10.0)
    if len(row_tops) >= 4 and len(raw_col_lefts) >= 3:
        min_col_hits = max(2, int(len(row_tops) * 0.25))
        col_lefts = [
            cx for cx in raw_col_lefts
            if sum(1 for c in cells if abs(c[0] - cx) <= 12.0) >= min_col_hits
        ]
        if len(col_lefts) < 2:
            col_lefts = raw_col_lefts
    else:
        col_lefts = raw_col_lefts
    nrows, ncols = len(row_tops), len(col_lefts)
    if ncols == 1:
        return "__TEXTBOX__"
    # 允许 1 行×多列(跨页超长单行表格,如占满整页的评分标准续表)
    if nrows < 1 or ncols < 2:
        return None

    # 收集落在裁图内的 OCR 行并检查覆盖率
    in_lines = []
    for line, box in zip(txts, bxs):
        s = str(line).strip() if line else ""
        if not s:
            continue
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        if not xs or not ys:
            continue
        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
        if 0 <= cx <= W and 0 <= cy <= H:
            in_lines.append((cx, cy, s))

    cell_texts = [[] for _ in cells]
    matched = 0
    pad = 4.0
    for cx, cy, s in in_lines:
        hit = False
        for i, (x1, y1, x2, y2) in enumerate(cells):
            if (x1 - pad) <= cx <= (x2 + pad) and (y1 - pad) <= cy <= (y2 + pad):
                cell_texts[i].append((cy, cx, s))
                matched += 1
                hit = True
                break
        if not hit:
            pass

    # 覆盖率守卫: OCR 行 >= 3 且命中率 < 85% → 拒收 OpenCV, 回退神经网络
    if len(in_lines) >= 3 and (matched / float(len(in_lines))) < 0.85:
        return None

    # 装配到 nrows × ncols 网格
    import re as _re
    grid_rows = [[""] * ncols for _ in range(nrows)]
    for i, (x1, y1, x2, y2) in enumerate(cells):
        ri = min(range(nrows), key=lambda k: abs(row_tops[k] - y1))
        ci = min(range(ncols), key=lambda k: abs(col_lefts[k] - x1))
        items = sorted(cell_texts[i], key=lambda t: (round(t[0] / 8.0), t[1]))
        txt = " ".join(t[2] for t in items).replace("|", "\\|").strip()
        # 窄单元格内大数字折行拼接还原(如 `13000 0` → `130000`, `10000 0` → `100000`)
        if _re.match(r"^\d{3,}\s+\d{1,2}$", txt):
            txt = _re.sub(r"\s+", "", txt)
        if grid_rows[ri][ci] and txt:
            grid_rows[ri][ci] += " " + txt
        elif txt:
            grid_rows[ri][ci] = txt

    # 去掉全空行(1 行×多列续表保留,补分隔行以合法 Markdown 表格形态参与跨页合并)
    grid_rows = [r for r in grid_rows if any(c.strip() for c in r)]
    if not grid_rows:
        return None
    lines = ["| " + " | ".join(r) + " |" for r in grid_rows]
    sep = "| " + " | ".join(["---"] * ncols) + " |"
    return "\n".join([lines[0], sep] + lines[1:])


def _html_table_to_md(html_str):
    """将 SLANet_plus 输出的 HTML <table> 解析为标准 Markdown 管道表格(支持 colspan/rowspan)。"""
    from html.parser import HTMLParser

    class _P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows = []
            self._cur_row = None
            self._in_cell = False
            self._cell_txt = []
            self._colspan = 1
            self._rowspan = 1

        def handle_starttag(self, tag, attrs):
            t = tag.lower()
            if t == "tr":
                self._cur_row = []
            elif t in ("td", "th") and self._cur_row is not None:
                self._in_cell = True
                self._cell_txt = []
                d = dict(attrs)
                try:
                    self._colspan = max(1, int(d.get("colspan", 1)))
                except Exception:
                    self._colspan = 1
                try:
                    self._rowspan = max(1, int(d.get("rowspan", 1)))
                except Exception:
                    self._rowspan = 1

        def handle_data(self, data):
            if self._in_cell:
                self._cell_txt.append(data)

        def handle_endtag(self, tag):
            t = tag.lower()
            if t in ("td", "th") and self._in_cell:
                txt = " ".join("".join(self._cell_txt).split()).replace("|", "\\|")
                self._cur_row.append((txt, self._colspan, self._rowspan))
                self._in_cell = False
            elif t == "tr" and self._cur_row is not None:
                if self._cur_row:
                    self.rows.append(self._cur_row)
                self._cur_row = None

    p = _P()
    p.feed(html_str or "")
    if not p.rows:
        return ""
    # 展开 rowspan / colspan
    grid = []
    spans = {}  # (r, c) -> text
    max_cols = 0
    for r_idx, raw_row in enumerate(p.rows):
        row = []
        c_idx = 0
        for txt, cspan, rspan in raw_row:
            while (r_idx, c_idx) in spans:
                row.append(spans.pop((r_idx, c_idx)))
                c_idx += 1
            for dc in range(cspan):
                val = txt if dc == 0 else ""
                row.append(val)
                for dr in range(1, rspan):
                    spans[(r_idx + dr, c_idx + dc)] = ""
            c_idx += cspan
        while (r_idx, c_idx) in spans:
            row.append(spans.pop((r_idx, c_idx)))
            c_idx += 1
        max_cols = max(max_cols, len(row))
        grid.append(row)
    if max_cols <= 1:
        return "__TEXTBOX__"
    lines = ["| " + " | ".join(r + [""] * (max_cols - len(r))) + " |" for r in grid]
    sep = "| " + " | ".join(["---"] * max_cols) + " |"
    return "\n".join([lines[0], sep] + lines[1:])


def _cap_max_side(pil):
    w, h = pil.size
    longest = max(w, h)
    if longest <= MAX_SIDE:
        return pil
    ratio = MAX_SIDE / float(longest)
    from PIL import Image
    return pil.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.LANCZOS)


def _area(c):
    return max(0.0, (c[2] - c[0]) * (c[3] - c[1]))


def cells_to_grid(cells, texts, nrows, ncols):
    """单元格几何 → 行×列网格(v0.7.2 W-表格列序)。

    **为什么不能用"按检测顺序每 ncols 个切一段"**(旧主路径的做法):
    cell 检测器只按 (y1, x1) 大致排序,而同一视觉行的 cell 顶边 y1 常相差 0.1~0.2px
    —— 排序会把这些 cell 打乱,再按 ncols 盲目切片就逐行错位。
    实测(采购文件 97p 扫描件 p4,线条表):48 个 cell 恰好 = 16 行 × 3 列,于是走主路径,
    16 行里 **11 行的条款号跑到了第 2/3 列**(如 `服务要求 | 1.3.2 | …`、`3.2.4 | 金额 | 最高限价`)。
    同一文件里**正确的几何装配法本来就在**(旧的 count 不符回退分支),只是主路径没用它。

    行边界 **不猜容差**:结构模型已判定有 nrows 行,就取 cy(垂直中心)序列中**最大的
    nrows-1 个间隙**当行边界 —— 零参数,且不受单元格高度差异影响
    (曾用"0.5×中位单元格高"当容差:被 h=229 的高单元格放大到 ~50px,把相距 34px 的两行误并)。

    合并单元格/漏检导致某行 cell 数偏少时,按**列槽中心**就近落格(留空而不顶替)。
    """
    items = []
    for b, txt in zip(cells, texts):
        c = b["coordinate"] if isinstance(b, dict) else b
        items.append({"cx": (float(c[0]) + float(c[2])) / 2.0,
                      "cy": (float(c[1]) + float(c[3])) / 2.0,
                      "txt": txt if txt is not None else ""})
    if not items:
        return []

    items.sort(key=lambda it: it["cy"])
    if nrows >= 2 and len(items) >= nrows:
        gaps = [(items[k + 1]["cy"] - items[k]["cy"], k) for k in range(len(items) - 1)]
        cuts = sorted(k for _g, k in sorted(gaps, reverse=True)[:nrows - 1])
        rows, start = [], 0
        for cut in cuts:
            rows.append(items[start:cut + 1])
            start = cut + 1
        rows.append(items[start:])
    else:
        rows = [items]
    for r in rows:
        r.sort(key=lambda it: it["cx"])

    width = max(len(r) for r in rows)
    if width <= 1:
        return [[it["txt"]] for r in rows for it in r]

    # 列槽中心:仅用"cell 数 == width"的满行估计(避免被少格行拉偏)
    full = [r for r in rows if len(r) == width]
    grid = []
    if not full:
        return [[it["txt"] for it in r] for r in rows]
    slot_cx = []
    for ci in range(width):
        xs = sorted(r[ci]["cx"] for r in full)
        slot_cx.append(xs[len(xs) // 2])
    for r in rows:
        if len(r) == width:
            grid.append([it["txt"] for it in r])
            continue
        row = [""] * width
        for it in r:  # 就近落槽;冲突则顺延到下一个空槽
            j = min(range(width), key=lambda k: abs(slot_cx[k] - it["cx"]))
            while j < width and row[j]:
                j += 1
            if j < width:
                row[j] = it["txt"]
        grid.append(row)
    return grid


def _fully_inside(inner, outer):
    return inner[0] >= outer[0] and inner[1] >= outer[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


def overlap_ratio(a, b):
    """重叠度 = 交集 / 较小框面积"""
    ax1, ay1, ax2, ay2 = [float(v) for v in a]
    bx1, by1, bx2, by2 = [float(v) for v in b]
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    return inter / max(1e-6, min(_area(a), _area(b)))


def dedup_regions(boxes, ratio=0.6, contain_ratio=0.8):
    """重叠区域去重: ① 包含关系保留大框(内容全) ② 近似重叠保留 score 高者"""
    result = []
    for b in boxes:
        contained = False
        for o in boxes:
            if o is b:
                continue
            bc, oc = b["coordinate"], o["coordinate"]
            if _area(bc) < _area(oc) and _fully_inside(bc, oc) and _area(bc) / _area(oc) < contain_ratio:
                contained = True
                break
        if not contained:
            result.append(b)
    kept = []
    for b in sorted(result, key=lambda x: x["score"], reverse=True):
        if not any(overlap_ratio(b["coordinate"], k["coordinate"]) > ratio for k in kept):
            kept.append(b)
    return kept


def adaptive_pad(region, all_boxes):
    """文字区域自适应 padding + 越界钳制(给 RapidOCR 检测器足够上下文, 不越过邻区)"""
    x1, y1, x2, y2 = [float(v) for v in region["coordinate"]]
    short = min(x2 - x1, y2 - y1)
    pad = max(16, int(short * 2))
    gap_cap = pad
    for o in all_boxes:
        if o is region:
            continue
        ox1, oy1, ox2, oy2 = [float(v) for v in o["coordinate"]]
        overlap_x = x1 < ox2 and ox1 < x2
        overlap_y = y1 < oy2 and oy1 < y2
        if overlap_x and overlap_y:
            gap = 0
        elif overlap_x:
            gap = max(0, min(abs(y1 - oy2), abs(oy1 - y2)))
        elif overlap_y:
            gap = max(0, min(abs(x1 - ox2), abs(ox1 - x2)))
        else:
            gap = max(0, min(abs(y1 - oy2), abs(oy1 - y2), abs(x1 - ox2), abs(ox1 - x2)))
        if 0 < gap < gap_cap:
            gap_cap = gap
    return max(0, min(pad, int(gap_cap)))


def heading_prefix(label, text):
    """按版面标签与中文编号层级生成 Markdown 标题前缀(章 H2 → 节/条/一、/1./附件 H3 → (一)/1.1 H4)。"""
    import re as _re
    s = (text or "").strip()
    if label == "doc_title" or _re.match(r"^第[一二三四五六七八九十百\d]+章", s):
        return "## "
    if _re.match(r"^(?:[（(][一二三四五六七八九十\d]+[）)]|\d+\.\d+)", s):
        return "#### "
    if _re.match(r"^(?:[一二三四五六七八九十百]+、|第[一二三四五六七八九十百\d]+[节条]|附件\s*[:：]?\s*\d+|\d+[、.．]\s*\S)", s):
        return "### "
    return "## "


class RoutingOCR:
    """路由 OCR 引擎(全 ONNX Runtime 优先 + OpenCV 有线表快路径 + 懒加载 + 自动 GPU/CPU 适配)"""

    def __init__(self):
        from rapidocr import RapidOCR

        self._threads = _detect_ort_threads()
        self._use_cuda, self._use_dml = _detect_ort_gpu()
        self._onnx_backend = False

        # 版面分析: 优先 rapid_layout (ONNX PP-DocLayoutV2, CPU ~1s / 内存 ~250MB / 零 Paddle)
        # 仅在未安装 rapid_layout 或显式 DSH_OCR_BACKEND=paddle 时回退 PaddleX
        force_paddle = (os.environ.get("DSH_OCR_BACKEND") or "").strip().lower() == "paddle"
        if not force_paddle:
            try:
                self.layout = _RapidLayoutAdapter(
                    threshold=LAYOUT_THRESHOLD,
                    threads=self._threads,
                    use_cuda=self._use_cuda,
                    use_dml=self._use_dml,
                )
                self._onnx_backend = True
            except ImportError:
                self._onnx_backend = False

        self.TableStructureRecognition = None
        self.TableCellsDetection = None
        self.FormulaRecognition = None
        self.table_cls = None
        if not self._onnx_backend:
            from paddleocr import (
                LayoutDetection,
                TableClassification,
                TableStructureRecognition,
                TableCellsDetection,
                FormulaRecognition,
            )
            self.TableStructureRecognition = TableStructureRecognition
            self.TableCellsDetection = TableCellsDetection
            self.FormulaRecognition = FormulaRecognition
            kw = {"cpu_threads": self._threads} if self._threads > 0 else {}
            try:
                self.layout = LayoutDetection(model_name="PP-DocLayout-L", threshold=LAYOUT_THRESHOLD, **kw)
            except TypeError:
                self.layout = LayoutDetection(model_name="PP-DocLayout-L", threshold=LAYOUT_THRESHOLD)
            try:
                self.table_cls = TableClassification(model_name="PP-LCNet_x1_0_table_cls", **kw)
            except TypeError:
                self.table_cls = TableClassification(model_name="PP-LCNet_x1_0_table_cls")

        self.structs = {}    # wired/wireless → TableStructureRecognition (仅 Paddle 回退用)
        self.celldets = {}   # wired/wireless → TableCellsDetection (仅 Paddle 回退用)
        self._rapid_table = None  # 懒加载 RapidTable(SLANet_plus ONNX)
        self.formula = None       # 懒加载公式引擎
        self._page_scores = None

        # RapidOCR 显式下发 ORT 线程配额 + GPU 自动加速(显卡坞拔出/缺 cuDNN 时无感降级 CPU)
        use_cls = os.environ.get("DSH_OCR_USE_CLS") == "1"
        rapid_params = {"Global.use_cls": use_cls}
        if self._threads > 0:
            rapid_params["EngineConfig.onnxruntime.intra_op_num_threads"] = self._threads
            rapid_params["EngineConfig.onnxruntime.inter_op_num_threads"] = 1
        if self._use_cuda:
            rapid_params["EngineConfig.onnxruntime.use_cuda"] = True
        elif self._use_dml:
            rapid_params["EngineConfig.onnxruntime.use_dml"] = True
        try:
            self.rapid = RapidOCR(params=rapid_params)
        except Exception:
            if self._use_cuda or self._use_dml:
                rapid_params.pop("EngineConfig.onnxruntime.use_cuda", None)
                rapid_params.pop("EngineConfig.onnxruntime.use_dml", None)
                self._use_cuda = False
                self._use_dml = False
                self.rapid = RapidOCR(params=rapid_params)
            else:
                raise

        # 整页一次 OCR 上下文(None=逐区域模式)
        self._page_lines = None
        self._per_region = os.environ.get("DSH_OCR_PER_REGION") == "1"
        self._formula_errors = 0
        self._formula_first_error = None

    def begin_page(self, img_pil):
        """整页一次 RapidOCR,供本页所有区域/单元格复用。"""
        self._page_lines = None
        self._page_scores = None
        if self._per_region:
            return
        res = self.rapid(np.array(img_pil))
        txts = getattr(res, "txts", None)
        boxes = getattr(res, "boxes", None)
        scores = getattr(res, "scores", None)
        self._page_lines = (list(txts) if txts is not None else [],
                            list(boxes) if boxes is not None else [])
        self._page_scores = list(scores) if scores is not None else [1.0] * len(self._page_lines[0])

    def _ocr_stats(self):
        """统计当前 _page_lines 的横/竖框数量与平均置信度(零额外计算)。"""
        if not self._page_lines:
            return 0, 0, 0.0, 0
        txts, boxes = self._page_lines
        scores = self._page_scores or []
        horiz = vert = chars = 0
        for t, b in zip(txts, boxes):
            s = str(t).strip() if t else ""
            if not s:
                continue
            chars += len(s)
            xs = [float(p[0]) for p in b]
            ys = [float(p[1]) for p in b]
            w = max(xs) - min(xs)
            h = max(ys) - min(ys)
            if h > w * 1.4:
                vert += 1
            elif w > h * 1.4:
                horiz += 1
        avg_sc = (sum(float(x) for x in scores) / len(scores)) if scores else 0.0
        return horiz, vert, avg_sc, chars

    def auto_orient_page(self, img_pil):
        """自动检测并纠偏 90°/270°/180° 旋转扫描页(正常正向页零额外开销)。

        原理: 先做一次整页 RapidOCR(begin_page),按检测框宽高比判断:
          - 正常正向页(horiz >= vert 且 avg_score >= 0.85): 直接复用结果, 0ms 额外耗时;
          - 横排旋转页(vert > horiz 且 vert >= 3): 先试 rotate(270)(常见顺时针横表),
            置信度 >= 0.95 且 horiz > vert 即秒采纳;否则再比 rotate(90) 取优;
          - 倒置页(horiz >= 3 且 avg_score < 0.85): 试 rotate(180),置信度提升 > 0.08 才采纳。
        返回 (纠偏后的 img_pil, 旋转角度 0|90|180|270);同时 self._page_lines 已就绪可直接复用。
        """
        self.begin_page(img_pil)
        if self._per_region or self._page_lines is None:
            return img_pil, 0
        horiz, vert, avg_sc, chars = self._ocr_stats()

        # 1) 横排旋转页(90°/270°): 竖框数明显多于横框数
        if vert >= 3 and vert > horiz:
            best_img, best_deg = img_pil, 0
            best_lines, best_scores = self._page_lines, self._page_scores
            best_rank = avg_sc * max(1, chars) * (0.5 if vert > horiz else 1.0)
            for deg in (270, 90):
                cand = img_pil.rotate(deg, expand=True)
                self.begin_page(cand)
                ch, cv, csc, cch = self._ocr_stats()
                rank = csc * max(1, cch) * (1.2 if ch > cv else 0.5)
                if ch > cv and rank > best_rank:
                    best_img, best_deg = cand, deg
                    best_lines, best_scores = self._page_lines, self._page_scores
                    best_rank = rank
                    # 快速通道: 270° 已经极高置信度且全为横框 → 无需再测 90°
                    if deg == 270 and csc >= 0.95 and ch >= max(3, cv * 2):
                        break
            self._page_lines, self._page_scores = best_lines, best_scores
            return best_img, best_deg

        # 2) 倒置页(180°): 仅在低置信度时才试探
        if horiz >= 3 and avg_sc < 0.85:
            orig_lines, orig_scores = self._page_lines, self._page_scores
            cand = img_pil.rotate(180, expand=True)
            self.begin_page(cand)
            _ch, _cv, csc, _cch = self._ocr_stats()
            if csc > avg_sc + 0.08:
                return cand, 180
            self._page_lines, self._page_scores = orig_lines, orig_scores

        return img_pil, 0

    def end_page(self):
        """清掉整页 OCR 上下文(keep 引用会白占内存)"""
        self._page_lines = None
        self._page_scores = None

    def rapid_table_engine(self):
        """懒加载 RapidTable(SLANet_plus ONNX, use_ocr=False 不重复加载 RapidOCR)。"""
        if self._rapid_table is None:
            from rapid_table import RapidTable, RapidTableInput, ModelType
            eng_cfg = _ort_engine_cfg(self._threads, self._use_cuda, self._use_dml)
            try:
                self._rapid_table = RapidTable(RapidTableInput(
                    model_type=ModelType.SLANETPLUS,
                    use_ocr=False,
                    engine_cfg=eng_cfg,
                ))
            except Exception:
                if self._use_cuda or self._use_dml:
                    self._rapid_table = RapidTable(RapidTableInput(
                        model_type=ModelType.SLANETPLUS,
                        use_ocr=False,
                        engine_cfg=_ort_engine_cfg(self._threads),
                    ))
                else:
                    raise
        return self._rapid_table

    def formula_engine(self):
        """公式模型按需加载(v0.7.2 W3-5),首次使用时构建并在本实例内复用。"""
        if self.formula is None:
            if self.FormulaRecognition is None:
                from paddleocr import FormulaRecognition
                self.FormulaRecognition = FormulaRecognition
            self.formula = self.FormulaRecognition(model_name="PP-FormulaNet_plus-S")
        return self.formula

    def formula_diagnostics(self):
        """公式识别失败的可观测信息(v0.7.13):次数 + 首个原因。

        存在的理由:公式识别可能因缺依赖(实测缺 `ftfy`)而**整条失效**,
        而用户从产物里只能看到占位符,需要一个通道说明"为什么"。
        """
        return {
            "formula_failed": getattr(self, "_formula_errors", 0),
            "formula_first_error": getattr(self, "_formula_first_error", None),
        }

    # ---------- 路由 ----------
    def ocr_text_region(self, crop, region_box, offset_x, offset_y):
        """文字区域: RapidOCR + 按原始区域过滤文本行
        offset_x/offset_y 为裁图左上角在页面坐标系中的偏移

        v0.7.3:若已 begin_page() 做完整页 OCR,则**直接复用整页行**(行坐标本就是页面坐标,
        故偏移取 0),不再对裁图重复检测。
        """
        if self._page_lines is not None:
            txts, boxes = self._page_lines
            ox = oy = 0.0
        else:
            res = self.rapid(np.array(crop))
            txts = getattr(res, "txts", None)
            boxes = getattr(res, "boxes", None)
            if txts is None:
                txts = []
            if boxes is None:
                boxes = []
            ox, oy = offset_x, offset_y
        rx1, ry1, rx2, ry2 = [float(v) for v in region_box]
        kept = []
        for line, box in zip(txts, boxes):
            if not line or not str(line).strip():
                continue
            xs = [float(p[0]) + ox for p in box]
            ys = [float(p[1]) + oy for p in box]
            if not xs or not ys:
                continue
            cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)  # 换算回页面坐标
            if rx1 <= cx <= rx2 and ry1 <= cy <= ry2:
                kept.append((min(xs), max(xs), min(ys), max(ys), cx, cy, str(line).strip()))
        if not kept:
            return ""
        # 区域内局部双栏检测(如页尾无框左右两栏联系方式):
        # 在区域中部 35%~65% 找一条竖直分割线,若左右各有 >=3 行且纵向重叠 >=50%,
        # 且无行(除顶部单行标题外)横跨分割线 → 先输出顶部通栏行,再左栏、再右栏。
        rw = max(1.0, rx2 - rx1)
        if len(kept) >= 6 and rw >= 300:
            best_cut = None
            best_score = 0
            for pct in range(38, 63, 2):
                cut = rx1 + rw * (pct / 100.0)
                cross = [it for it in kept if it[0] < cut - 6 and it[1] > cut + 6]
                if len(cross) > 1:
                    continue
                left = [it for it in kept if it[4] <= cut and it not in cross]
                right = [it for it in kept if it[4] > cut and it not in cross]
                if len(left) >= 3 and len(right) >= 3:
                    ly0, ly1 = min(it[2] for it in left), max(it[3] for it in left)
                    ry0, ry1 = min(it[2] for it in right), max(it[3] for it in right)
                    ov = max(0.0, min(ly1, ry1) - max(ly0, ry0))
                    denom = max(1.0, min(ly1 - ly0, ry1 - ry0))
                    if ov / denom >= 0.5:
                        sc = min(len(left), len(right)) * (ov / denom)
                        if sc > best_score:
                            best_score = sc
                            best_cut = cut
            if best_cut is not None:
                top_y = min(it[2] for it in kept if it[4] > best_cut)
                top = [it for it in kept if it[3] <= top_y + 4 and it[4] <= best_cut]
                # 顶部独立短标题(如 "7. 联系方式")放最前
                top_set = set(id(it) for it in top)
                left = [it for it in kept if id(it) not in top_set and it[4] <= best_cut]
                right = [it for it in kept if id(it) not in top_set and it[4] > best_cut]
                def _fmt_col(col):
                    col = sorted(col, key=lambda it: (round(it[5] / 10.0), it[0]))
                    return "\n".join(it[6] for it in col)
                out_parts = []
                if top:
                    out_parts.append(_fmt_col(top))
                out_parts.append(_fmt_col(left))
                out_parts.append(_fmt_col(right))
                return "\n\n".join(p for p in out_parts if p)
        return "\n".join(it[6] for it in kept)

    def _crop_ocr_lines(self, crop_arr, page_offset=None):
        """获取表格裁图坐标系下的 (txts, bxs, scores),优先复用整页 OCR 结果。"""
        if self._page_lines is not None and page_offset is not None:
            txts, page_bxs = self._page_lines
            scores = self._page_scores if self._page_scores is not None else [1.0] * len(txts)
            off_x, off_y = page_offset
            H, W = crop_arr.shape[:2]
            out_t, out_b, out_s = [], [], []
            for t, b, sc in zip(txts, page_bxs, scores):
                if not t or not str(t).strip():
                    continue
                shifted = [[float(p[0]) - off_x, float(p[1]) - off_y] for p in b]
                cx = sum(p[0] for p in shifted) / len(shifted)
                cy = sum(p[1] for p in shifted) / len(shifted)
                if -4 <= cx <= W + 4 and -4 <= cy <= H + 4:
                    out_t.append(str(t).strip())
                    out_b.append(shifted)
                    out_s.append(float(sc) if sc is not None else 1.0)
            return out_t, out_b, out_s
        res = self.rapid(crop_arr)
        txts = getattr(res, "txts", None)
        bxs = getattr(res, "boxes", None)
        scores = getattr(res, "scores", None)
        t_list = [str(t).strip() for t in (txts if txts is not None else [])]
        b_list = list(bxs) if bxs is not None else []
        s_list = [float(s) for s in scores] if scores is not None else [1.0] * len(t_list)
        return t_list, b_list, s_list

    def table_full(self, crop, wired=None, depth=0, page_offset=None):
        """表格识别双级快慢路径:
          1. OpenCV 有线表快路径(~15-25ms, 85% OCR 覆盖率守卫) → 零错位管道表
          2. RapidTable(SLANet_plus ONNX, ~80-190ms) → 无线表/复杂合并表兜底
          3. PaddleX(SLANeXt + RT-DETR) → 仅当未安装 rapid_table 时兜底
          4. 零丢字兜底: 所有表格引擎异常时输出裁图内 OCR 原文行
        """
        crop_arr = np.array(crop)
        txts, bxs, scores = self._crop_ocr_lines(crop_arr, page_offset=page_offset)

        # Tier 1: OpenCV 有线表快路径(带 85% OCR 覆盖率守卫)
        cv_md = extract_wired_table_opencv(crop_arr, txts, bxs)
        if cv_md == "__TEXTBOX__":
            return self.textbox_to_md(crop, depth)
        if cv_md:
            return cv_md

        # Tier 2: RapidTable (SLANet_plus ONNX, 复用整页 OCR 行,零重复检测)
        if self._onnx_backend or self.TableStructureRecognition is None:
            try:
                rt = self.rapid_table_engine()
                from rapid_table.utils.process_ocr import format_ocr_results
                crop_bgr = crop_arr[:, :, ::-1].copy()
                pred_structures, cell_bboxes = rt.table_structure([crop_bgr])
                if txts and bxs:
                    dt_boxes, rec_res = format_ocr_results(
                        (np.array(bxs, dtype=np.float32), tuple(txts), tuple(scores)),
                        crop_bgr.shape[0],
                        crop_bgr.shape[1],
                    )
                    pred_htmls = rt.table_matcher(pred_structures, cell_bboxes, [dt_boxes], [rec_res])
                    html = pred_htmls[0] if pred_htmls else ""
                    md = _html_table_to_md(html)
                    if md == "__TEXTBOX__":
                        return self.textbox_to_md(crop, depth)
                    if md:
                        return md
            except Exception:
                pass
            # 零丢字兜底: 不丢表格内的已识别文本
            if txts:
                return "\n".join(txts)
            return "[表格:未检出单元格]"

        # Tier 3: 旧 PaddleX 兜底(仅 DSH_OCR_BACKEND=paddle 或缺 rapid_table 时)
        if wired is None:
            wired = True
        key = "wired" if wired else "wireless"
        if key not in self.structs:
            self.structs[key] = self.TableStructureRecognition(
                model_name="SLANeXt_wired" if wired else "SLANet_plus")
        if key not in self.celldets:
            self.celldets[key] = self.TableCellsDetection(
                model_name="RT-DETR-L_wired_table_cell_det" if wired else "RT-DETR-L_wireless_table_cell_det")
        st = self.structs[key].predict(crop_arr)[0]
        nrows = 0
        row_widths = []
        for tok in st["structure"]:
            t = tok.strip()
            if t == "<tr>":
                nrows += 1
                row_widths.append(0)
            elif t == "<td></td>":
                if row_widths:
                    row_widths[-1] += 1
        ncols = max(row_widths) if row_widths else 0
        if nrows == 0 or ncols == 0:
            return "\n".join(txts) if txts else "[表格:SLANet 结构异常]"
        if ncols == 1:
            return self.textbox_to_md(crop, depth)
        cells = sorted(self.celldets[key].predict(crop_arr)[0]["boxes"],
                       key=lambda b: (b["coordinate"][1], b["coordinate"][0]))
        if not cells:
            return "\n".join(txts) if txts else "[表格:未检出单元格]"
        cell_xy = [(b["coordinate"][0], b["coordinate"][1], b["coordinate"][2], b["coordinate"][3]) for b in cells]
        cell_texts = [[] for _ in cells]
        for line, box in zip(txts, bxs):
            if not line or not str(line).strip():
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            if not xs or not ys:
                continue
            cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
            for i, (x1, y1, x2, y2) in enumerate(cell_xy):
                if x1 <= cx <= x2 and y1 <= cy <= y2:
                    cell_texts[i].append(str(line).strip())
                    break
        texts = [" ".join(t) for t in cell_texts]
        grid = cells_to_grid(cells, texts, nrows, ncols)
        if not grid:
            return "\n".join(txts) if txts else "[表格:未检出单元格]"
        width = max(len(r) for r in grid)
        lines = ["| " + " | ".join(list(r) + [""] * (width - len(r))) + " |" for r in grid]
        sep = "| " + " | ".join(["---"] * width) + " |"
        return "\n".join([lines[0], sep] + lines[1:])

    
    def textbox_to_md(self, crop, depth=0):
        """单列表格(文本框) → 递归内部版面分析; 深度上限 3 防死循环"""
        sub = self.layout.predict(np.array(crop))
        sub_boxes = dedup_regions(sub[0]["boxes"])
        if depth >= 3 or not sub_boxes:
            res = self.rapid(np.array(crop))
            txts = getattr(res, "txts", None)
            if txts is None:
                txts = []
            return "\n".join(str(t).strip() for t in txts if str(t).strip())
        # v0.7.3:递归用的是裁图坐标系,与整页行不同系 → 临时关闭整页上下文(否则区域过滤会错位)
        saved, self._page_lines = self._page_lines, None
        try:
            return "\n\n".join(self.route_page(crop, sub_boxes, depth + 1))
        finally:
            self._page_lines = saved

    def route_page(self, img_pil, boxes, depth=0):
        """对一张图像按版面区域路由 → md 片段列表

        v0.7.3:depth==0(整页)时先做一次整页 OCR 供所有区域复用;递归(单列表格内部)
        属于裁图坐标系,与整页行不同系,故临时关闭上下文退回逐区域模式(递归范围小)。
        """
        own_page = False
        if depth == 0 and self._page_lines is None and not self._per_region:
            self.begin_page(img_pil)
            own_page = True
        parts = []
        # v0.7.15(W2-8):多栏按栏阅读,不再逐行穿插。order_boxes_by_columns 在
        # 非多栏时原样返回 (y, x) 排序,**单栏页行为完全不变**。
        for b in order_boxes_by_columns(boxes, img_pil.width):
            label = b["label"]
            rx1, ry1, rx2, ry2 = [int(v) for v in b["coordinate"]]
            pad = adaptive_pad(b, boxes) if label in ROUTE_TEXT_ALL else 5
            x1, y1, x2, y2 = max(0, rx1 - pad), max(0, ry1 - pad), min(img_pil.width, rx2 + pad), min(img_pil.height, ry2 + pad)
            crop = img_pil.crop((x1, y1, x2, y2))
            if label in ROUTE_TEXT_ALL:
                text = self.ocr_text_region(crop, b["coordinate"], x1, y1)
                if label in ROUTE_TITLE:
                    if text.strip():
                        htxt = text.strip().replace("\n", " ").strip()
                        parts.append(heading_prefix(label, htxt) + htxt)
                elif text.strip():
                    parts.append(text.strip())
            elif label == "table":
                try:
                    wired = None
                    if self.table_cls is not None:
                        cls_res = self.table_cls.predict(np.array(crop))[0]
                        scores = cls_res["scores"][0]
                        idx = int(np.argmax(scores))
                        names = cls_res["label_names"]
                        wired = bool(names[idx].startswith("wired")) if names and len(names) > idx else True
                    parts.append(self.table_full(crop, wired, depth, page_offset=(x1, y1)))
                except Exception as e:
                    parts.append("[表格识别失败: %s]" % str(e)[:80])
            elif label in FORMULA_LABELS:
                try:
                    fres = self.formula_engine().predict(np.array(crop))
                    latex = fres[0]["rec_formula"]
                    parts.append("$$ %s $$" % latex)
                except Exception as e:
                    parts.append("$$[公式未识别]$$")
                    self._formula_errors += 1
                    self._formula_first_error = self._formula_first_error or (type(e).__name__ + ": " + str(e)[:120])
            elif label in STAMP_LABELS:
                parts.append("<!-- 印章 -->")
        # 零漏字兜底(depth==0): 若版面模型漏检了某些非页眉/页脚/页码区域的文本行,
        # 从整页 RapidOCR 中按 y 序补回,绝不因版面漏检静默丢失关键信息。
        if depth == 0 and self._page_lines is not None and boxes:
            txts, page_bxs = self._page_lines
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
                parts.append("\n".join(t[2] for t in missed))
        if own_page:
            self.end_page()
        return parts


def _utf8_stdio():
    """Windows 管道默认 GBK,JSON 输出强制 UTF-8。

    v0.7.2:本文件此前**缺**这一步(extract_text / parallel_ocr / render_pages 都有)——
    CLI 在 GBK 控制台下打印中文 JSON 会 UnicodeEncodeError 崩溃,
    而被父进程以 UTF-8 读取时又会得到乱码。
    """
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main():
    _utf8_stdio()
    src = sys.argv[1]
    scale = 2.0
    args = sys.argv[2:]
    i = 0
    while i < len(args):
        if args[i] == "--scale" and i + 1 < len(args):
            scale = float(args[i + 1])
            i += 2
        else:
            i += 1

    warnings = []
    try:
        engine = RoutingOCR()
    except Exception as e:
        print(json.dumps({"ok": False, "error": "OCR 引擎初始化失败: %s" % str(e)[:300]}, ensure_ascii=False))
        return 1

    try:
        pdf = pdfium.PdfDocument(src)
        total = len(pdf)
        pages_md = []
        for pno in range(total):
            try:
                img = _cap_max_side(pdf[pno].render(scale=scale).to_pil().convert("RGB"))
                boxes = dedup_regions(engine.layout.predict(np.array(img))[0]["boxes"])
                parts = ["<!-- page %d -->" % (pno + 1)] + engine.route_page(img, boxes)
                pages_md.append("\n\n".join(parts))
            except Exception as e:
                warnings.append("第 %d 页处理失败:%s" % (pno + 1, str(e)[:200]))
        payload = {"ok": True, "md": "\n\n".join(pages_md)}
        if warnings:
            payload["warnings"] = warnings
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)[:300]}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())

def column_ids(boxes, page_w, min_band_ratio=0.03):
    """按 x 投影的空白带把块分栏(XY-cut 的简化版:只做竖直切分)。

    返回 (每个块的列号, 有效切分条数)。**刻意保守** —— 误判会把单栏页打散,
    故要求每一列都"像一栏":至少 3 个块且纵向跨度 >= 内容区 40%,
    这一条专门挡住"居中插图"造成的假分栏(图文混排 ≠ 分栏排版)。
    """
    if len(boxes) < 4 or page_w <= 0:
        return [0] * len(boxes), 0
    # 分栏只看**非整宽**块。实测(⑱ 样本 p1):页面存在通栏标题/分隔元素,若把它们算进
    # x 投影,装订线(gutter)会被横跨元素盖住 -> 一个空隙都找不到 -> 永远判成单栏
    # (第一版就是这样,12 页全部判成单栏,修复等于没生效)。
    narrow = [b for b in boxes if (b["coordinate"][2] - b["coordinate"][0]) < 0.6 * page_w]
    if len(narrow) < 4:
        return [0] * len(boxes), 0
    spans = [(b["coordinate"][0], b["coordinate"][2]) for b in narrow]
    top = min(b["coordinate"][1] for b in narrow)
    bot = max(b["coordinate"][3] for b in narrow)
    content_h = max(1.0, bot - top)
    cov = [0] * 1000
    for x0, x1 in spans:
        a = max(0, min(999, int(x0 / page_w * 1000)))
        b = max(0, min(999, int(x1 / page_w * 1000)))
        for i in range(a, b + 1):
            cov[i] = 1
    # 扫描零覆盖连续段。用显式 while,不用"哨兵 + elif"的写法 ——
    # 后者在实测中会漏掉整条装订线(同一份 cov,两种写法结果不同),导致永远判成单栏。
    bands = []
    i = 0
    while i < 1000:
        if cov[i] == 0:
            j = i
            while j + 1 < 1000 and cov[j + 1] == 0:
                j += 1
            bands.append((i, j))
            i = j + 1
        else:
            i += 1
    # **贴边的间隙是页边距,不是分栏线**。实测(⑱ p1):零覆盖间隙有 5 条,其中
    # 6.6% 的那条才是装订线,而 4.7% 的那条是右侧页边距 —— 若不排除,它会被当成
    # "第三条栏",因块数不足触发守卫,导致**整页被判成单栏**(修复等于失效)。
    bands = [g for g in bands if g[0] > 5 and g[1] < 994]
    cuts = [(g[0] + g[1]) / 2.0 / 1000.0 for g in bands if (g[1] - g[0]) / 1000.0 >= min_band_ratio]
    if not cuts:
        return [0] * len(boxes), 0
    bounds = [0.0] + cuts + [1.0]
    # 覆盖图只用非整宽块算,但**列号必须赋给全部块**(含整宽块)——
    # 否则 cols 与 boxes 长度不等,调用方 zip 会错位(第一版的坑)。
    cols = []
    for b in boxes:
        x0, x1 = b["coordinate"][0], b["coordinate"][2]
        cx = (x0 + x1) / 2.0 / page_w
        idx = 0
        for j in range(len(bounds) - 1):
            if bounds[j] <= cx < bounds[j + 1]:
                idx = j
                break
        cols.append(idx)
    # 守卫只看**非整宽块**分成的列:整宽块(通栏标题/页脚)不参与"像不像一栏"的判断
    for c in set(cols):
        ys = [boxes[i]["coordinate"] for i, cc in enumerate(cols)
              if cc == c and (boxes[i]["coordinate"][2] - boxes[i]["coordinate"][0]) < 0.6 * page_w]
        if len(ys) < 3:
            return [0] * len(boxes), 0
        if (max(y[3] for y in ys) - min(y[1] for y in ys)) < 0.4 * content_h:
            return [0] * len(boxes), 0
    return cols, len(cuts)


def order_boxes_by_columns(boxes, page_w):
    """阅读顺序:多栏按"栏内自上而下、栏间自左向右";单栏保持原有 (y, x) 排序。

    v0.7.15(W2-8):原实现恒按 (y_top, x_left) 排序,多栏页会**逐行穿插**
    (第1栏第1行 -> 第2栏第1行 -> 第1栏第2行 …)。实测 ⑱ 样本 12 页里 9 页是多栏、
    列序穿插 41 次;报纸页出现"子。我国持证种子企业…"这种半句孤悬。

    整宽元素(通栏标题/页脚)单独处理:按 y 归入"内容区之前/之后",
    否则它们会被塞进 0 号列,使页脚跑到最前面。
    """
    if len(boxes) <= 1:
        return list(boxes)

    def plain(xs):
        return sorted(xs, key=lambda x: (x["coordinate"][1], x["coordinate"][0]))

    cols, ncuts = column_ids(boxes, page_w)
    if ncuts == 0:
        return plain(boxes)
    full_w = 0.6 * page_w
    is_full = lambda b: (b["coordinate"][2] - b["coordinate"][0]) >= full_w
    # body 只含**非整宽**块;整宽块(通栏标题/页脚)另行按 y 归位,否则它们会被
    # 塞进某一列,使页脚跑到正文中间甚至最前。
    groups = {}
    for b, c in zip(boxes, cols):
        if is_full(b):
            continue
        groups.setdefault(c, []).append(b)
    body = [b for c in sorted(groups) for b in plain(groups[c])]
    if not body:
        return plain(boxes)
    body_top = min(b["coordinate"][1] for b in body)
    body_bot = max(b["coordinate"][3] for b in body)
    before, after = [], []
    for b in boxes:
        if not is_full(b):
            continue  # 非整宽 -> 已在 body 里
        c = b["coordinate"]
        if c[3] <= body_top:
            before.append(b)
        elif c[1] >= body_bot:
            after.append(b)
        else:
            before.append(b)  # 居中的整宽块(通栏标题)按标题处理,排最前
    return plain(before) + body + plain(after)
