# -*- coding: utf-8 -*-
"""
PAHK PDF 後處理工具 v1.1
平安銀行（香港）開戶文件掃描項目 — Kofax Express 匯出後處理

功能
  1. 繁簡 OCR：每頁分別用 Tesseract 繁體、簡體模型辨識，選信心分數較高者作隱藏文字層
  2. 繁簡互搜：用 OpenCC 把每行文字轉成另一種寫法，加作第二層隱藏文字
  3. 自動封面：讀取與 PDF 同名的 Kofax 索引檔（XML / TXT / CSV），生成封面放在第一頁

用法
  python pahk_tool.py once       處理輸入資料夾內現有檔案一次
  python pahk_tool.py watch      持續監控輸入資料夾，有新檔案就處理
  python pahk_tool.py selftest   用內附樣本自我測試
  可加 --config <路徑> 指定設定檔（預設為工具資料夾內的 config.ini）
"""
import argparse, configparser, re, csv, datetime, io, os, shutil, subprocess, sys, tempfile, time, traceback
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(APP_DIR)
if os.name == 'nt':                       # 讓 Python 找到隨附 runtime 的 DLL（MuPDF 等）
    for _d in ('runtime', os.path.join('runtime', 'Library', 'bin')):
        _p = os.path.join(ROOT_DIR, _d)
        if os.path.isdir(_p):
            os.add_dll_directory(_p)

import pymupdf as fitz
import opencc

VERSION = '1.1'
T2S, S2T = opencc.OpenCC('t2s'), opencc.OpenCC('s2t')


# ====================================================================== 設定
def load_config(path):
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str                       # 保留欄位名大小寫
    with open(path, encoding='utf-8-sig') as f:
        cp.read_file(f)
    return cp


def cfg_bool(cp, sec, key, default):
    return cp.getboolean(sec, key, fallback=default)


# ====================================================================== Tesseract
def find_tesseract():
    exe = os.path.join(ROOT_DIR, 'runtime', 'Library', 'bin', 'tesseract.exe')
    data = os.path.join(ROOT_DIR, 'runtime', 'share', 'tessdata')
    if os.name == 'nt' and os.path.exists(exe):
        return exe, data
    return shutil.which('tesseract') or 'tesseract', None


TESS_EXE, TESSDATA = find_tesseract()


def tesseract_tsv(png, model, dpi):
    env = dict(os.environ, OMP_THREAD_LIMIT='1')
    if TESSDATA:
        env['TESSDATA_PREFIX'] = TESSDATA
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    r = subprocess.run([TESS_EXE, png, 'stdout', '-l', model, '--dpi', str(dpi), 'tsv'],
                       capture_output=True, env=env, creationflags=flags)
    if r.returncode != 0:
        raise RuntimeError(f'Tesseract 失敗（{model}）：{r.stderr.decode("utf-8", "replace")[:300]}')
    words = []
    for line in r.stdout.decode('utf-8', 'replace').splitlines()[1:]:
        c = line.split('\t')
        if len(c) < 12 or not c[11].strip():
            continue
        conf = float(c[10])
        if conf < 0:
            continue
        words.append({'key': (int(c[2]), int(c[3]), int(c[4])),   # block, par, line
                      'x': int(c[6]), 'y': int(c[7]), 'w': int(c[8]), 'h': int(c[9]),
                      'conf': conf, 'text': c[11].strip()})
    return words


def _need_space(a, b):
    return a and b and a[-1].isascii() and a[-1].isalnum() and b[0].isascii() and b[0].isalnum()


def words_to_lines(words):
    lines, order = {}, []
    for w in words:
        if w['key'] not in lines:
            lines[w['key']] = []
            order.append(w['key'])
        lines[w['key']].append(w)
    out = []
    for k in order:
        ws = sorted(lines[k], key=lambda w: w['x'])
        text = ''
        for w in ws:
            text += (' ' if _need_space(text, w['text']) else '') + w['text']
        x0 = min(w['x'] for w in ws); y0 = min(w['y'] for w in ws)
        x1 = max(w['x'] + w['w'] for w in ws); y1 = max(w['y'] + w['h'] for w in ws)
        out.append((text, (x0, y0, x1, y1)))
    return out


# ====================================================================== 字型
def load_font(candidates):
    for p in candidates:
        p = p.strip()
        if p and os.path.exists(p):
            try:
                return fitz.Font(fontfile=p), p
            except Exception:
                pass
    return fitz.Font('cjk'), 'PyMuPDF 內置 CJK 字型'


# ====================================================================== 隱藏文字
def put_invisible(page, fontname, font, text, rect):
    """把一行文字以隱藏方式（render_mode=3）放在 rect 位置，橫向拉伸至與 rect 同寬"""
    if not text or rect.width <= 1 or rect.height <= 1:
        return
    fs = rect.height
    tl = font.text_length(text, fontsize=fs)
    if tl <= 0:
        return
    sx = rect.width / tl
    base = fitz.Point(rect.x0, rect.y1 - rect.height * 0.12)
    page.insert_text(base, text, fontname=fontname, fontsize=fs, render_mode=3,
                     morph=(base, fitz.Matrix(sx, 1)))


def variants(text):
    """回傳與原文不同的繁、簡寫法"""
    out = []
    for conv in (T2S, S2T):
        alt = conv.convert(text)
        if alt != text and alt not in out:
            out.append(alt)
    return out


# ====================================================================== 索引檔
def _read_text(path):
    raw = open(path, 'rb').read()
    for bom, enc in ((b'\xff\xfe', 'utf-16'), (b'\xfe\xff', 'utf-16'), (b'\xef\xbb\xbf', 'utf-8-sig')):
        if raw.startswith(bom):
            return raw.decode(enc)
    for enc in ('utf-8', 'big5hkscs', 'gb18030'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode('utf-8', 'replace')


def find_index(base, exts):
    for e in exts:
        p = base + e
        if os.path.exists(p):
            return p
    return None


def read_index(path, field_names):
    """回傳 [(欄位名, 值)]"""
    txt = _read_text(path)
    if path.lower().endswith('.xml'):
        root = ET.fromstring(re.sub(r'^\s*<\?xml[^>]*\?>', '', txt))
        pairs = []
        for e in root.iter():
            if e is root or len(e):
                continue
            name = e.get('name') or e.get('Name') or e.tag      # 兼容 <Field name="x">值</Field>
            val = (e.text or e.get('value') or e.get('Value') or '').strip()
            pairs.append((name, val))
        return pairs
    rows = [r for r in csv.reader(io.StringIO(txt)) if any(c.strip() for c in r)]
    if not rows:
        return []
    if len(rows) >= 2:                     # 首行為欄位名
        return list(zip([c.strip() for c in rows[0]], [c.strip() for c in rows[1]]))
    vals = [c.strip() for c in rows[0]]    # 只有一行數值：用設定檔的欄位名
    names = field_names + [f'欄位{i + 1}' for i in range(len(field_names), len(vals))]
    return list(zip(names, vals))


# ====================================================================== 封面
def make_cover(doc, cp, fields, n_pages, src_name, font, fontname):
    w, h = fitz.paper_size('a4')
    page = doc.new_page(pno=0, width=w, height=h)
    page.insert_font(fontname=fontname, fontbuffer=font.buffer)
    sec = 'cover'
    page.insert_text((60, 90), cp.get(sec, 'line1', fallback=''), fontname=fontname, fontsize=14)
    page.insert_text((60, 132), cp.get(sec, 'title', fallback='電子檔案封面'), fontname=fontname, fontsize=26)

    labels = dict(cp.items('cover_fields')) if cp.has_section('cover_fields') else {}
    if labels:                                     # 只顯示設定的欄位，按設定次序
        lookup = dict(fields)
        rows = [(lab or k, lookup.get(k, '')) for k, lab in labels.items()]
    else:
        rows = list(fields)
    rows.append((cp.get(sec, 'pages_label', fallback='頁數'), str(n_pages)))
    if cfg_bool(cp, sec, 'show_file_name', True):
        rows.append(('檔案名稱', src_name))
    if cfg_bool(cp, sec, 'show_date', True):
        rows.append((cp.get(sec, 'date_label', fallback='處理日期'), datetime.date.today().isoformat()))

    y, lw = 180, float(cp.get(sec, 'label_width', fallback='170'))
    grey = (0.55, 0.55, 0.55)
    for k, v in rows:
        r = fitz.Rect(60, y, 535, y + 32)
        page.draw_rect(r, color=grey, width=0.5)
        page.draw_line((60 + lw, y), (60 + lw, y + 32), color=grey, width=0.5)
        page.insert_textbox(fitz.Rect(70, y + 8, 55 + lw, y + 30), k, fontname=fontname, fontsize=12)
        page.insert_textbox(fitz.Rect(70 + lw, y + 8, 530, y + 30), v, fontname=fontname, fontsize=12)
        y += 32
    foot = cp.get(sec, 'footer', fallback='')
    if foot:
        page.insert_text((60, h - 50), foot, fontname=fontname, fontsize=9, color=(0.4, 0.4, 0.4))


# ====================================================================== 單一檔案
def process_file(src, out_path, cp, index_path, tmp):
    t0 = time.time()
    dpi = cp.getint('ocr', 'dpi', fallback=300)
    models = [m.strip() for m in cp.get('ocr', 'models', fallback='chi_tra,chi_sim').split(',') if m.strip()]
    do_ocr = cfg_bool(cp, 'ocr', 'enabled', True)
    font, font_src = load_font(cp.get('fonts', 'text_layer', fallback='').split(';'))
    cfont, cfont_src = load_font(cp.get('fonts', 'cover', fallback='').split(';'))

    doc = fitz.open(src)
    if not doc.is_pdf:                                    # TIFF 等影像 → PDF
        doc = fitz.open('pdf', doc.convert_to_pdf())
    n = doc.page_count
    page_models = []

    # 第一步：逐頁輸出影像；第二步：多頁同時 OCR（每頁跑繁、簡兩個模型）
    ocr_res = {}
    if do_ocr:
        pngs, scales = [], []
        for pno in range(n):
            page = doc[pno]
            page.clean_contents()
            # 移除既有文字層（例如 Kofax 已做的 OCR），只保留影像
            if page.get_text('text').strip() and cfg_bool(cp, 'ocr', 'replace_existing_text', True):
                page.add_redact_annot(page.rect)
                page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                                      graphics=fitz.PDF_REDACT_LINE_ART_NONE)
            pix = page.get_pixmap(dpi=dpi)
            png = os.path.join(tmp, f'p{pno}.png')
            pix.save(png)
            pngs.append(png)
            scales.append((page.rect.width / pix.width, page.rect.height / pix.height))
            del pix
        workers = cp.getint('ocr', 'workers', fallback=0) or max(1, (os.cpu_count() or 2) // 2)
        jobs = [(pno, m) for pno in range(n) for m in models]
        with ThreadPoolExecutor(max(1, workers * len(models))) as ex:
            outs = list(ex.map(lambda j: tesseract_tsv(pngs[j[0]], j[1], dpi), jobs))
        for (pno, m), ws in zip(jobs, outs):
            ocr_res.setdefault(pno, {})[m] = ws

    for pno in range(n):
        page = doc[pno]
        if do_ocr:
            res = ocr_res[pno]
            score = {m: (sum(w['conf'] for w in ws) / len(ws) if ws else 0) for m, ws in res.items()}
            best = max(score, key=score.get)
            page_models.append(f'{best}:{score[best]:.0f}')
            sx, sy = scales[pno]
            page.insert_font(fontname='ocr', fontbuffer=font.buffer)
            for text, (x0, y0, x1, y1) in words_to_lines(res[best]):
                r = fitz.Rect(x0 * sx, y0 * sy, x1 * sx, y1 * sy)
                put_invisible(page, 'ocr', font, text, r)
                for alt in variants(text):
                    put_invisible(page, 'ocr', font, alt, r)
        else:                                             # 保留原有文字層，只加繁簡轉換層
            page.insert_font(fontname='ocr', fontbuffer=font.buffer)
            for b in page.get_text('dict')['blocks']:
                for line in b.get('lines', []):
                    text = ''.join(s['text'] for s in line['spans']).strip()
                    for alt in variants(text):
                        put_invisible(page, 'ocr', font, alt, fitz.Rect(line['bbox']))
            page_models.append('kept')

    n_fields = 0
    if cfg_bool(cp, 'cover', 'enabled', True):
        names = [k for k in (dict(cp.items('cover_fields')) if cp.has_section('cover_fields') else {})]
        fields = read_index(index_path, names) if index_path else []
        n_fields = len(fields)
        make_cover(doc, cp, fields, n, os.path.basename(out_path), cfont, 'cov')

    doc.subset_fonts()
    tmp_out = out_path + '.part'
    doc.save(tmp_out, garbage=3, deflate=True)
    doc.close()
    os.replace(tmp_out, out_path)
    return {'pages': n, 'index_fields': n_fields, 'models': ' '.join(page_models),
            'seconds': round(time.time() - t0, 1)}


# ====================================================================== 批次
LOG_FIELDS = ['time', 'file', 'status', 'pages', 'index_fields', 'models', 'seconds', 'message']


def write_log(cp, row):
    d = cp.get('folders', 'log')
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f'process_log_{datetime.date.today():%Y%m%d}.csv')
    new = not os.path.exists(p)
    with open(p, 'a', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction='ignore')
        if new:
            w.writeheader()
        w.writerow(row)


def _move(paths, dest):
    os.makedirs(dest, exist_ok=True)
    for p in paths:
        if p and os.path.exists(p):
            target = os.path.join(dest, os.path.basename(p))
            if os.path.exists(target):
                stem, ext = os.path.splitext(target)
                target = f'{stem}_{datetime.datetime.now():%H%M%S}{ext}'
            shutil.move(p, target)


def candidates(cp, stable_seconds=0):
    inp = cp.get('folders', 'input')
    exts = tuple(e.strip().lower() for e in cp.get('input', 'file_types', fallback='.pdf').split(','))
    idx_exts = [e.strip() for e in cp.get('input', 'index_types', fallback='.xml,.txt,.csv').split(',')]
    now = time.time()
    for f in sorted(os.listdir(inp)):
        p = os.path.join(inp, f)
        if not os.path.isfile(p) or not f.lower().endswith(exts):
            continue
        idx = find_index(os.path.splitext(p)[0], idx_exts)
        if stable_seconds:
            mt = [os.path.getmtime(x) for x in (p, idx) if x]
            if now - max(mt) < stable_seconds:
                continue                                  # 仍在寫入中，下一輪再處理
        yield p, idx


def run_once(cp, stable_seconds=0, on_event=None, stop=None):
    emit = on_event or (lambda kind, row: None)
    out_dir, done_dir, err_dir = (cp.get('folders', k) for k in ('output', 'done', 'error'))
    for d in (out_dir, done_dir, err_dir):
        os.makedirs(d, exist_ok=True)
    need_idx = cfg_bool(cp, 'input', 'require_index', True) and cfg_bool(cp, 'cover', 'enabled', True)
    count = 0
    for src, idx in list(candidates(cp, stable_seconds)):
        if stop is not None and stop.is_set():
            break
        name = os.path.splitext(os.path.basename(src))[0] + '.pdf'
        row = {'time': f'{datetime.datetime.now():%Y-%m-%d %H:%M:%S}', 'file': os.path.basename(src)}
        out_path = os.path.join(out_dir, name)
        try:
            if need_idx and not idx:
                if stable_seconds and time.time() - os.path.getmtime(src) < 600:
                    continue                              # 監控模式：等索引檔最多 10 分鐘
                raise RuntimeError('找不到同名索引檔')
            if os.path.exists(out_path) and not cfg_bool(cp, 'output', 'overwrite', False):
                raise RuntimeError('輸出資料夾已有同名檔案（如要覆蓋，在 config.ini 設 overwrite = yes）')
            print(f'處理中：{os.path.basename(src)} ...', flush=True)
            emit('start', dict(row))
            with tempfile.TemporaryDirectory() as tmp:
                row.update(process_file(src, out_path, cp, idx, tmp))
            row['status'] = 'OK'
            _move([src, idx], os.path.join(done_dir, f'{datetime.date.today():%Y%m%d}'))
            print(f'  完成：{row["pages"]} 頁，{row["seconds"]} 秒，模型 {row["models"]}', flush=True)
        except Exception as e:
            row['status'], row['message'] = 'ERROR', str(e)
            print(f'  錯誤：{e}', flush=True)
            _move([src, idx], err_dir)
            with open(os.path.join(err_dir, os.path.basename(src) + '.error.txt'), 'w', encoding='utf-8') as f:
                f.write(traceback.format_exc())
        write_log(cp, row)
        emit('done', dict(row))
        count += 1
    return count


def run_watch(cp):
    interval = cp.getint('watch', 'interval_seconds', fallback=30)
    stable = cp.getint('watch', 'stable_seconds', fallback=20)
    print(f'監控中：{cp.get("folders", "input")}（每 {interval} 秒檢查一次，按 Ctrl+C 停止）', flush=True)
    while True:
        try:
            run_once(cp, stable_seconds=stable)
        except Exception as e:
            print(f'監控錯誤：{e}', flush=True)
        time.sleep(interval)


def selftest(cp):
    sample = os.path.join(ROOT_DIR, 'sample')
    if not os.path.isdir(sample) or not os.listdir(sample):
        print(f'自我測試失敗：{sample} 是空的，請放入樣本 PDF 及同名 XML'); return 1
    with tempfile.TemporaryDirectory() as tmp:
        for k, sub in (('input', 'in'), ('output', 'out'), ('done', 'done'), ('error', 'err'), ('log', 'log')):
            os.makedirs(os.path.join(tmp, sub))
            cp.set('folders', k, os.path.join(tmp, sub))
        for f in os.listdir(sample):
            shutil.copy(os.path.join(sample, f), os.path.join(tmp, 'in'))
        run_once(cp)
        outs = [f for f in os.listdir(os.path.join(tmp, 'out')) if f.endswith('.pdf')]
        if not outs:
            print('自我測試失敗：沒有輸出檔案'); return 1
        doc = fitz.open(os.path.join(tmp, 'out', outs[0]))
        ok = True
        for q in cp.get('selftest', 'search_terms', fallback='').split(','):
            q = q.strip()
            if not q:
                continue
            hit = any(p.search_for(q) for p in doc)
            ok &= hit
            print(f'  搜尋「{q}」：{"找到" if hit else "找不到"}')
        print(f'  共 {doc.page_count} 頁（含封面）')
        doc.close()                       # Windows：先關閉檔案，暫存資料夾才可刪除
        print('自我測試通過' if ok else '自我測試失敗')
        return 0 if ok else 1


def main():
    if os.name == 'nt':
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    ap = argparse.ArgumentParser(description=f'PAHK PDF 後處理工具 v{VERSION}')
    ap.add_argument('mode', choices=['once', 'watch', 'selftest'])
    ap.add_argument('--config', default=os.path.join(ROOT_DIR, 'config.ini'))
    a = ap.parse_args()
    cp = load_config(a.config)
    print(f'PAHK PDF 後處理工具 v{VERSION}  Tesseract：{TESS_EXE}', flush=True)
    if a.mode == 'once':
        n = run_once(cp)
        print(f'完成，共處理 {n} 個檔案。記錄：{cp.get("folders", "log")}')
    elif a.mode == 'watch':
        run_watch(cp)
    else:
        sys.exit(selftest(cp))


if __name__ == '__main__':
    main()
