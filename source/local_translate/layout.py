"""Find screenshot text locally and redraw translated regions."""
import base64
from collections import Counter
import difflib
from functools import lru_cache
import io
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
from threading import Lock
import unicodedata

from PIL import Image, ImageDraw, ImageFont

OCR_BRIDGE = Path(__file__).with_name('read_ocr.ps1')
RAPIDOCR_RUNTIME = Path(__file__).resolve().parents[2] / 'work' / 'local-translate' / 'ocr-runtime'
_rapid_ocr = None
_rapid_lock = Lock()
FONT = 'C:/Windows/Fonts/msyh.ttc'
NUMBERS = re.compile(r'\d+(?:[.,]\d+)*')
BULLET = re.compile(r'^(?:[·•●▪◦‣⁃]|\d+[.)]\s|[-*]\s)')
PROSE_WORD = re.compile(r'[^\W\d_]{3}|[\u3400-\u9fff]')
_AUTHOR = r"[A-Z][\w’'–-]+(?: [A-Z][\w’'–-]+){0,2},\s*(?:[A-Z]\.\s*){1,5}"
CITATION_AUTHORS = re.compile(rf'{_AUTHOR}(?:(?:,\s*|&\s*|and\s+){_AUTHOR})*(?:et al\.\s*)?')
CITATION_METADATA = re.compile(
    r'(?<!\d)(?:\d{1,5}(?:\s*\(\d+\))?\s*,\s*\d+[a-z]?'
    r'(?:\s*[-–—−]\s*\d+)?\s*\(\d{4}\)|'
    r'\d{1,2}\s+[A-Z][a-z]{2,8}\s+\d{4}\s+\(doi:\s*\S+\))\.?$')
CITATION_START = re.compile(rf'(?:\d{{1,2}}[.、)．]?\s*)?{CITATION_AUTHORS.pattern}')
REFERENCE_INDEX = re.compile(r'^\[\d{1,4}\]$')
REFERENCE_RECORD = re.compile(
    r'^(?:arXiv\s+(?:preprint\s+)?arXiv:|CoRR,?\s*abs/|doi:)'
    r'|(?:[,.:]\s*|\()(?:(?:19|20)\d{2})\)?\.?$', re.IGNORECASE)
PROSE_ABBREVIATION_END = re.compile(r'(?:\bet al|\be\.g|\bi\.e|\bFig|\bEq|\b[A-Z])\.$')
FUSED_LATIN = re.compile(r'[A-Za-z]{23,}')
UNITS = {
    'a', 'b', 'b/s', 'bit/s', 'bps', 'c', 'db', 'f', 'gb', 'gb/s', 'gbit/s',
    'gbs', 'gbps', 'ghz', 'gib', 'hz', 'kb', 'kb/s', 'kbit/s', 'kbps', 'khz',
    'kib', 'kw', 'ma', 'mb', 'mb/s', 'mbit/s', 'mbps', 'mib', 'mhz', 'mm', 'ms',
    'mv', 'ns', 'px', 'rpm', 's', 'tb', 'tib', 'v', 'w',
}
# Desktop labels are the common case for a small selection, so they are resolved
# without asking the model and without accepting an English echo.
UI_LABELS = {
    'gpu': '显卡', 'fps': '帧率', '1% low': '1%低帧',
    'desktop': '桌面', 'docker desktop': 'Docker 桌面版', 'remote desktop': '远程桌面',
    'recycle bin': '回收站', 'this pc': '此电脑', 'documents': '文档', 'downloads': '下载',
    'pictures': '图片', 'settings': '设置', 'task manager': '任务管理器',
    'file explorer': '文件资源管理器', 'control panel': '控制面板', 'network': '网络',
    'google chrome': '谷歌浏览器', 'microsoft edge': '微软浏览器', 'visual studio code': '代码编辑器',
    'adobe photoshop': 'Photoshop', 'command prompt': '命令提示符', 'powershell': 'PowerShell',
    'notepad': '记事本', 'calculator': '计算器', 'paint': '画图', 'snipping tool': '截图工具',
    'device manager': '设备管理器', 'disk management': '磁盘管理', 'services': '服务',
    'start menu': '开始菜单', 'quick access': '快速访问', 'new folder': '新建文件夹',
    'local disk': '本地磁盘', 'program files': 'Program Files', 'app data': '应用数据',
}


def normalized(text):
    return unicodedata.normalize('NFKC', text).strip()


def ui_label(text):
    """Match a desktop or application label, tolerating OCR spacing and one typo."""
    plain = ' '.join(normalized(text).casefold().split())
    if plain in UI_LABELS:
        return UI_LABELS[plain]
    compact = plain.replace(' ', '').strip('.…·、-')
    if len(compact) < 4:
        return None
    best = difflib.get_close_matches(compact, [key.replace(' ', '') for key in UI_LABELS],
                                     n=1, cutoff=.86)
    if not best:
        return None
    for key, value in UI_LABELS.items():
        if key.replace(' ', '') == best[0]:
            return value
    return None


def translatable(text):
    text = normalized(text)
    letters = [char for char in text if char.isalpha()]
    if letters and sum('\u3400' <= char <= '\u9fff' for char in letters) / len(letters) > .25:
        return False
    # Short all-caps abbreviations are labels such as PS or ID, not sentences.
    if len(text) <= 2 and text.isalpha() and text.isupper():
        return False
    if NUMBERS.search(text):
        units = re.findall(r'[a-z]+(?:/[a-z]+)?', text.casefold())
        if units and all(unit in UNITS for unit in units):
            return False
    return any(ch.isalpha() and not '\u3400' <= ch <= '\u9fff' for ch in text)


def read_ocr(image, include_all=False):
    """Use an in-memory pipe. The app never writes the user's screenshot to disk."""
    bitmap = image.convert('RGB')
    ratio = min(1.75, 2500 / max(bitmap.size))
    if ratio != 1:
        bitmap = bitmap.resize(tuple(max(1, round(v * ratio)) for v in bitmap.size), Image.Resampling.LANCZOS)
    data = io.BytesIO()
    bitmap.save(data, 'PNG')
    command = base64.b64encode(OCR_BRIDGE.read_text(encoding='utf-8-sig').encode('utf-16-le')).decode('ascii')
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', command],
        input=base64.b64encode(data.getvalue()), capture_output=True, timeout=12,
        creationflags=subprocess.CREATE_NO_WINDOW, check=True,
    )
    blocks = []
    for line in json.loads(result.stdout.decode('utf-8-sig')):
        words = sorted(line['words'], key=lambda word: word['x'])
        if not words:
            continue
        gap = max(9, median(word['height'] for word in words) * 1.15)
        groups = [[]]
        for word in words:
            if groups[-1] and word['x'] > groups[-1][-1]['x'] + groups[-1][-1]['width'] + gap:
                groups.append([])
            groups[-1].append(word)
        for group in groups:
            parts = []
            for word in group:
                token = word['text']
                if parts and token.isdigit() and parts[-1].isdigit() and word['x'] - previous_end <= 3 * ratio:
                    parts[-1] += token
                else:
                    parts.append(token)
                previous_end = word['x'] + word['width']
            text = ' '.join(parts)
            if not include_all and not translatable(text):
                continue
            x = min(word['x'] for word in group)
            y = min(word['y'] for word in group)
            right = max(word['x'] + word['width'] for word in group)
            bottom = max(word['y'] + word['height'] for word in group)
            blocks.append({'source': text, 'box': [round(v / ratio) for v in (x, y, right, bottom)]})
    blocks.sort(key=lambda block: (block['box'][1], block['box'][0]))
    return blocks if include_all else blocks[:80]


def recover_rapid_gaps(image, rows):
    import numpy as np

    recovered = []
    probes = 0
    for previous, following in zip(rows, rows[1:]):
        left, top, right, bottom = previous['box']
        next_left, next_top, next_right, next_bottom = following['box']
        line_height = median((bottom - top, next_bottom - next_top))
        gap = next_top - bottom
        if (min(len(previous['source']), len(following['source'])) < 38
                or abs(left - next_left) > line_height
                or min(right - left, next_right - next_left) < line_height * 9
                or not line_height * 1.25 <= gap <= line_height * 2.8):
            continue
        x0 = max(0, min(left, next_left) - 5)
        x1 = min(image.width, max(right, next_right) + round(3 * line_height))
        strip = image.crop((x0, bottom, x1, next_top))
        luminance = np.asarray(strip.convert('L'))
        if np.mean(np.ptp(luminance, axis=0) >= 48) < .15:
            continue
        probes += 1
        for block in read_rapid_ocr(strip, recover_gaps=False):
            bx, by, br, bb = block['box']
            if len(block['source']) >= 22 and abs(x0 + bx - left) <= line_height * 1.2:
                recovered.append({**block, 'box': [x0 + bx, bottom + by, x0 + br, bottom + bb]})
        if probes >= 3:
            break
    return sorted(rows + recovered, key=lambda block: (block['box'][1], block['box'][0]))


def repair_rapid_spacing(bitmap, rows, recognize):
    height, width = bitmap.shape[:2]
    probes = 0
    for row in rows:
        source = row['source']
        if len(source) < 38 or not FUSED_LATIN.search(source):
            continue
        x, y, right, bottom = row['box']
        crop = bitmap[max(0, y - 2):min(height, bottom + 2),
                      max(0, x - 3):min(width, right + 3)].copy()
        proposed = recognize(crop)
        probes += 1
        if proposed is not None:
            candidate = proposed.strip()
            if source.endswith('.') and candidate.endswith('.*'):
                candidate = candidate[:-1]
            original_letters = ''.join(normalized(source).casefold().split())
            candidate_letters = ''.join(normalized(candidate).casefold().split())
            if candidate_letters == original_letters and len(candidate.split()) >= len(source.split()) + 2:
                row['source'] = candidate
        if probes >= 5:
            break


def read_rapid_ocr(image, recover_gaps=True):
    """Read article rows with the locally staged OCR runtime, including numbers and labels."""
    global _rapid_ocr
    import numpy as np

    bitmap = np.asarray(image.convert('RGB'))[:, :, ::-1].copy()
    with _rapid_lock:
        if _rapid_ocr is None:
            runtime = str(RAPIDOCR_RUNTIME)
            sys.path.insert(0, runtime)
            try:
                from rapidocr_onnxruntime import RapidOCR

                _rapid_ocr = RapidOCR(det_limit_type='max', det_limit_side_len=960, rec_batch_num=4,
                                      intra_op_num_threads=4, inter_op_num_threads=1, use_cls=False)
            finally:
                sys.path.remove(runtime)
        rows, _ = _rapid_ocr(bitmap)

    blocks = []
    for points, source, _ in rows or []:
        xs, ys = zip(*points)
        box = [max(0, round(min(xs))), max(0, round(min(ys))),
               min(image.width, round(max(xs))), min(image.height, round(max(ys)))]
        if source.strip() and box[0] < box[2] and box[1] < box[3]:
            blocks.append({'source': source.strip(), 'box': box})
    def recognize(strip):
        with _rapid_lock:
            recognized, _ = _rapid_ocr(strip, use_det=False, use_cls=False)
        return recognized[0][0] if recognized else None
    repair_rapid_spacing(bitmap, blocks, recognize)
    blocks.sort(key=lambda block: (block['box'][1], block['box'][0]))
    return recover_rapid_gaps(image, blocks) if recover_gaps and len(blocks) >= 3 else blocks


def warm_ocr():
    """Load and prime the detection models before the first capture, not during it."""
    probe = Image.new('RGB', (960, 640), 'white')
    ImageDraw.Draw(probe).text((40, 40), 'Warm up the OCR pipeline 12345',
                               font=_font(28), fill='black')
    try:
        read_rapid_ocr(probe)
    except (ImportError, OSError, RuntimeError, ValueError):
        pass


def _overlaps(box, other):
    x, y, right, bottom = box
    return x < other[2] and right > other[0] and y < other[3] and bottom > other[1]


def _trim_overlap(box, other):
    """Keep the largest free rectangle when two OCR boxes overlap."""
    x, y, right, bottom = box
    candidates = ([x, y, other[0], bottom], [other[2], y, right, bottom],
                  [x, y, right, other[1]], [x, other[3], right, bottom])
    return max((b for b in candidates if b[0] < b[2] and b[1] < b[3]),
               key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), default=None)


def _continues_paragraph(line, members, paragraph_box):
    previous = members[-1]
    x, y, right, bottom = line['box']
    px, py, pright, pbottom = previous['box']
    height, previous_height = bottom - y, pbottom - py
    typical = (height + previous_height) / 2
    citation_tail = CITATION_METADATA.fullmatch(line['source']) and CITATION_START.match(members[0]['source'])
    length = sum(len(member['source']) + 1 for member in members) + len(line['source'])
    if not citation_tail:
        if length > 2000:
            return False
        if (length > 850 and previous['source'].endswith(('.', '!', '?'))
                and not PROSE_ABBREVIATION_END.search(previous['source'])):
            current = ' '.join(member['source'] for member in members)
            if current.count('(') <= current.count(')'):
                return False
    return (len(previous['source']) >= 32 and (PROSE_WORD.search(line['source']) or citation_tail)
            and not BULLET.match(line['source'])
            and not CITATION_START.match(line['source'])
            and max(height, previous_height) <= min(height, previous_height) * 1.45
            and 0 <= y - pbottom <= typical * .72
            and abs(x - px) <= typical * 1.25 and abs(x - paragraph_box[0]) <= typical * 1.25
            and pright - px >= max(typical * 10, (paragraph_box[2] - paragraph_box[0]) * .65)
            and min(right, pright) - max(x, px) >= (right - x) * .65)


def numbered_references(rows):
    indexes = [(index, row) for index, row in enumerate(rows)
               if REFERENCE_INDEX.fullmatch(normalized(row['source']))]
    if not indexes:
        return rows, []
    reference_rows = set()
    titles = {}
    for position, (marker_index, marker) in enumerate(indexes):
        left, top, right, bottom = marker['box']
        height = bottom - top
        next_top = indexes[position + 1][1]['box'][1] if position + 1 < len(indexes) else bottom + 6 * height
        entry = [(index, row) for index, row in enumerate(rows)
                 if row['box'][0] >= right + max(3, height * .15)
                 and top - height * .25 <= row['box'][1] < next_top - height * .2]
        if len(entry) < 3:
            continue
        record = next((offset for offset, (_, row) in enumerate(entry[2:], start=2)
                       if REFERENCE_RECORD.search(normalized(row['source']))), None)
        if record is None:
            continue
        authors = next((offset for offset, (_, row) in enumerate(entry[:record - 1])
                        if re.search(r'[^\W\d_]{2,}\.$', row['source'])), None)
        if authors is None:
            continue
        title_rows = entry[authors + 1:record]
        title_left = min(row['box'][0] for _, row in title_rows)
        if any(abs(row['box'][0] - title_left) > height or abs(row['box'][0] - entry[0][1]['box'][0]) > height
               for _, row in entry[:record + 1]):
            continue
        title_indexes = {index for index, _ in title_rows}
        reference_rows.update(index for index, _ in entry if index not in title_indexes)
        reference_rows.add(marker_index)
        boxes = [row['box'] for _, row in title_rows]
        titles[title_rows[0][0]] = (title_indexes, {
            'source': ' '.join(row['source'] for _, row in title_rows),
            'box': [title_left, boxes[0][1], max(box[2] for box in boxes), boxes[-1][3]],
            'line_count': len(boxes), 'line_height': median(box[3] - box[1] for box in boxes),
            'reference_title': True,
        })
    if not titles:
        return rows, []
    column = median(title['box'][0] for _, title in titles.values())
    for position, (marker_index, marker) in enumerate(indexes):
        if marker_index not in reference_rows and abs(marker['box'][0] - indexes[0][1]['box'][0]) <= 8:
            end = indexes[position + 1][0] if position + 1 < len(indexes) else len(rows)
            height = marker['box'][3] - marker['box'][1]
            reference_rows.add(marker_index)
            reference_rows.update(index for index in range(marker_index + 1, end)
                                  if abs(rows[index]['box'][0] - column) <= height
                                  and rows[index]['box'][1] < marker['box'][3] + 6 * height)
    title_rows = set().union(*(members for members, _ in titles.values()))
    fixed = [{**row, 'reference_fixed': True} for index, row in enumerate(rows) if index in reference_rows]
    fixed.extend(title for _, title in titles.values())
    separated = reference_rows | title_rows
    return [row for index, row in enumerate(rows) if index not in separated], fixed


def group_paragraphs(blocks):
    """Join consecutive prose rows while keeping bullets and neighboring columns separate."""
    lines = []
    for line in sorted(blocks, key=lambda block: (block['box'][1], block['box'][0])):
        box = line['box']
        for other in lines:
            if _overlaps(box, other['box']):
                box = _trim_overlap(box, other['box'])
                if box is None:
                    break
        if box is not None:
            lines.append({**line, 'box': box})
    lines.sort(key=lambda line: (line['box'][1], line['box'][0]))
    lines, references = numbered_references(lines)

    groups = []
    for index, line in enumerate(lines):
        x, y, right, bottom = line['box']
        for group_index in range(len(groups) - 1, -1, -1):
            box, members = groups[group_index]
            if not _continues_paragraph(line, members, box):
                continue
            merged = [min(box[0], x), box[1], max(box[2], right), bottom]
            if (any(_overlaps(merged, other['box']) for other in lines[index + 1:])
                    or any(_overlaps(merged, other_box) for i, (other_box, _) in enumerate(groups)
                           if i != group_index)):
                continue
            members.append(line)
            groups[group_index] = (merged, members)
            break
        else:
            groups.append(([x, y, right, bottom], [line]))

    paragraphs = []
    for box, members in groups:
        if len(members) == 1:
            paragraphs.append(members[0])
            continue
        paragraphs.append({
            'source': ' '.join(line['source'] for line in members),
            'box': box,
            'line_count': len(members),
            'line_height': median(line['box'][3] - line['box'][1] for line in members),
        })
    return sorted(paragraphs + references, key=lambda block: (block['box'][1], block['box'][0]))


def merge_stacked(blocks):
    """Join an icon name that OCR split over two lines of the same icon."""
    merged = []
    for line in sorted(blocks, key=lambda block: (block['box'][1], block['box'][0])):
        x, y, right, bottom = line['box']
        for index in range(len(merged) - 1, -1, -1):
            previous = merged[index]
            px, py, pright, pbottom = previous['box']
            height, previous_height = bottom - y, pbottom - py
            same_icon = (not any(item.get('reference_fixed') or item.get('reference_title')
                                 for item in (previous, line))
                         and 0 <= y - pbottom <= 6
                         and abs((x + right) / 2 - (px + pright) / 2) <= 8
                         and max(height, previous_height) <= min(height, previous_height) * 1.5
                         and len(previous['source']) <= 24 and len(line['source']) <= 24
                         # A truncated name ends in an ellipsis and cannot continue below.
                         and '...' not in previous['source'] and '…' not in previous['source']
                         and '...' not in line['source'] and '…' not in line['source'])
            if not same_icon:
                continue
            body = f"{previous['source']} {line['source']}"
            if len(body) > 40:
                continue
            merged[index] = {'source': body,
                             'box': [min(px, x), py, max(pright, right), bottom],
                             'line_count': 2, 'line_height': median([previous_height, height]),
                             'stacked': True}
            break
        else:
            merged.append(line)
    return merged


def drop_redundant(replacements):
    """A wrapped icon name can produce two blocks; paint it only once."""
    keep = []
    for block in replacements:
        text = normalized(block['text'])
        x, y, _, bottom = block['box']
        duplicate = False
        for other in replacements:
            if other is block:
                continue
            ox, oy, _, obottom = other['box']
            stacked = abs(ox - x) <= 12 and (0 <= oy - bottom <= 8 or 0 <= y - obottom <= 8)
            beside = normalized(other['text'])
            # Keep the first painted line when both lines carry the same meaning.
            taller = len(text) > len(beside) or (text == beside and oy < y)
            if stacked and taller and (beside in text or text == beside):
                duplicate = True
                break
        if not duplicate:
            keep.append(block)
    return keep


def digits(text):
    """Compare measurements without punishing thousand separators or unit wording.

    '27,519-550' and '27卷，519-550页' hold the same digits, and a translation is
    allowed to spell the unit out. Counting the digit characters keeps the check
    strict: a missing or invented figure still fails.
    """
    return ''.join(NUMBERS.findall(normalized(text)))


def validated_replacements(blocks, proposed):
    """Never let the model supply coordinates, move a region or change its numbers."""
    replacements = []
    if not isinstance(proposed, dict):
        return replacements
    for index, block in enumerate(blocks, start=1):
        text = proposed.get(str(index))
        source = normalized(block['source'])
        limit = max(180, min(1200, 2 * len(source))) if block.get('line_count', 1) > 1 else 180
        if not isinstance(text, str) or not text.strip() or len(text) > limit:
            continue
        text = ' '.join(text.split())
        words = len(re.findall(r'\b[A-Za-z]{2,}\b', source))
        if (block.get('line_count', 1) > 1 or block.get('prose')) and words >= 12:
            if len(''.join(text.split())) < words * .8:
                continue
        same_numbers = digits(source) == digits(text)
        if not same_numbers and block.get('checked_numbers'):
            same_numbers = Counter(NUMBERS.findall(source)) == Counter(NUMBERS.findall(normalized(text)))
        if (not re.search(r'[\u3400-\u9fff]', text)
                or ''.join(source.split()) == ''.join(normalized(text).split())
                or not same_numbers):
            continue
        replacements.append({**block, 'text': text})
    return replacements


@lru_cache(maxsize=64)
def _font(size):
    return ImageFont.truetype(FONT, size)


_MEASURE = ImageDraw.Draw(Image.new('RGB', (1, 1)))


def _wrap_text(text, font, width):
    lines = []
    while text:
        start, end = 1, len(text)
        while start <= end:
            middle = (start + end) // 2
            left, _, right, _ = font.getbbox(text[:middle])
            if right - left <= width:
                start = middle + 1
            else:
                end = middle - 1
        if end == 0:
            return []
        if end < len(text):
            # Avoid starting a line with closing punctuation or splitting a Latin term.
            while end > 1 and text[end] in '，。；：！？、）》】」』…,.!?:;':
                end -= 1
            if end > 1 and text[end - 1] in '（《【「『(':
                end -= 1
            last_word = re.search(r'[A-Za-z0-9/-]+$', text[:end])
            if last_word and last_word.start() and re.match(r'[A-Za-z0-9/-]', text[end]):
                end = last_word.start()
        lines.append(text[:end].rstrip())
        text = text[end:].lstrip()
    return lines


def _fit(text, width, height, paragraph, line_height, single_first=False):
    """Largest font that fits the area, or None when even the minimum cannot."""
    # The OCR box is taller than the glyphs, so cap the size below the box height
    # instead of filling it: oversized labels cover the icon above them.
    limit = line_height if paragraph else height * .95
    sizes = range(max(8, min(96, round(limit))), 5, -1)
    if paragraph and single_first:
        # A joined icon name reads better on one line than balanced over two.
        for size in sizes:
            font = _font(size)
            bx, by, br, bb = font.getbbox(text)
            if 0 < br - bx <= width and bb - by <= height:
                return text, font, None, (bx, by, br, bb)
    for size in sizes:
        font = _font(size)
        spacing = None
        body = text
        if paragraph:
            lines = _wrap_text(text, font, width - 1)
            if not lines:
                continue
            body = '\n'.join(lines)
            spacing = round(size * .2)
            bx, by, br, bb = _MEASURE.multiline_textbbox((0, 0), body, font=font, spacing=spacing)
        else:
            bx, by, br, bb = font.getbbox(body)
        if 0 < br - bx <= width and bb - by <= height:
            return body, font, spacing, (bx, by, br, bb)
    return None


def _room(box, boxes, index, width):
    """Free horizontal span on the same line, bounded by neighbouring regions."""
    x, y, right, bottom = box
    left, near = 0, width
    for other_index, other in enumerate(boxes):
        if other_index == index or other[3] <= y or other[1] >= bottom:
            continue
        if other[2] <= x + 2:
            left = max(left, other[2])
        elif other[0] >= right - 2:
            near = min(near, other[0])
    return left, near


def paint(image, replacements, report=None):
    """Paint fitted translations over their OCR regions, widening before giving up."""
    output = image.convert('RGB')
    if report is not None:
        report.update(placed=0, skipped=[])
    if not replacements:
        return output
    import cv2
    import numpy as np

    original = np.array(output)
    width, height = image.size
    boxes = [block['box'] for block in replacements]
    mask = np.zeros((height, width), dtype=np.uint8)
    marks = []
    for index, block in enumerate(replacements):
        x, y, right, bottom = block['box']
        x0, y0 = max(0, x - 1), max(0, y - 1)
        x1, y1 = min(width, right + 1), min(height, bottom + 1)
        if x1 - x0 < 5 or y1 - y0 < 5:
            if report is not None:
                report['skipped'].append({'source': block['source'], 'reason': '选取区域过小'})
            continue
        paragraph = block.get('line_count', 1) > 1
        line_height = block.get('line_height', y1 - y0)
        fit = None
        if block.get('stacked'):
            # A joined icon name usually has blank space beside it; use a little of it
            # before shrinking the text or breaking it over two lines.
            left, near = _room(block['box'], boxes, index, width)
            grow = int((x1 - x0) * .2)
            wide_left, wide_right = max(left, x0 - grow), min(near, x1 + grow)
            if wide_right - wide_left > x1 - x0:
                trial = _fit(block['text'], wide_right - wide_left, y1 - y0, True, line_height, True)
                if trial is not None and trial[1].size >= line_height * .7:
                    fit, x0, x1 = trial, wide_left, wide_right
        if fit is None:
            fit = _fit(block['text'], x1 - x0, y1 - y0, paragraph, line_height)
        if fit is None and not paragraph and not block.get('reference_title'):
            # A one-line label may use the blank space beside it before it is dropped.
            left, near = _room(block['box'], boxes, index, width)
            span = int((x1 - x0) * .9)
            wide_left, wide_right = max(left, x0 - span), min(near, x1 + span)
            if wide_right - wide_left > x1 - x0:
                fit = _fit(block['text'], wide_right - wide_left, y1 - y0, False, 0)
                if fit is not None:
                    x0, x1 = wide_left, wide_right
        if fit is None:
            if report is not None:
                report['skipped'].append({'source': block['source'], 'reason': '放不下译文'})
            continue
        text, font, spacing, (bx, by, br, bb) = fit
        left_aligned = len(block['source']) > 20 or x1 - x0 > 150
        marks.append((x0, y0, x1, y1, text, font, (bx, by, br, bb), left_aligned, spacing))
    if not marks:
        return output
    if report is not None:
        report['placed'] = len(marks)

    # Mask the strokes themselves, not their bounding box: filled rectangles show up
    # on gradients, photos and icon shadows.
    for x0, y0, x1, y1, *_ in marks:
        region = original[y0:y1, x0:x1].astype(float)
        base = np.median(region.reshape(-1, 3), axis=0)
        delta = np.linalg.norm(region - base, axis=2)
        strokes = (delta >= max(16, np.quantile(delta, .8))).astype(np.uint8) * 255
        mask[y0:y1, x0:x1] = np.maximum(mask[y0:y1, x0:x1],
                                       cv2.dilate(strokes, np.ones((3, 3), np.uint8)))

    clean = cv2.inpaint(original, mask, 2, cv2.INPAINT_TELEA)
    for x0, y0, x1, y1, text, font, (bx, by, br, bb), left_aligned, spacing in marks:
        old = original[y0:y1, x0:x1].reshape(-1, 3)
        patch = clean[y0:y1, x0:x1]
        # Sample the background just outside the region: inside it the glyphs still
        # dominate the median and a large block would be flattened to their colour.
        gx0, gy0 = max(0, x0 - 2), max(0, y0 - 2)
        gx1, gy1 = min(width, x1 + 2), min(height, y1 + 2)
        ring = np.concatenate([
            original[gy0:y0, gx0:gx1].reshape(-1, 3), original[y1:gy1, gx0:gx1].reshape(-1, 3),
            original[y0:y1, gx0:x0].reshape(-1, 3), original[y0:y1, x1:gx1].reshape(-1, 3),
        ])
        bg = np.median(ring, axis=0) if ring.size else np.median(patch.reshape(-1, 3), axis=0)
        distance = np.linalg.norm(old.astype(float) - bg, axis=1)
        contrasting = old[distance >= max(20, np.quantile(distance, .88))]
        if contrasting.size:
            color = tuple(int(v) for v in np.median(contrasting, axis=0))
        else:
            color = (235, 243, 248) if bg.mean() < 125 else (22, 35, 45)
        # Flat UI panels should stay flat even where antialiased text was removed.
        if np.max(np.std(patch.reshape(-1, 3), axis=0)) < 8:
            patch = np.broadcast_to(bg.astype(np.uint8), patch.shape)
        tile = Image.fromarray(patch)
        draw = ImageDraw.Draw(tile)
        if spacing is not None:
            draw.multiline_text((1 - bx, -by), text, font=font, fill=color, spacing=spacing)
        else:
            text_left = 1 if left_aligned else (tile.width - (br - bx)) // 2
            draw.text((text_left - bx, (tile.height - (bb - by)) // 2 - by), text, font=font, fill=color)
        output.paste(tile, (x0, y0))
    return output
