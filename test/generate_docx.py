# -*- coding: utf-8 -*-
"""
完整版文档生成器 - 从skill.md生成skill.docx
100%动态转换 - 支持所有Markdown特性
"""
import re
import difflib
import urllib.parse
from pathlib import Path
from datetime import datetime
from docx import Document
from docx.shared import Pt, RGBColor, Inches, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
from docx.opc.constants import RELATIONSHIP_TYPE as RT


class MarkdownToDocxConverter:
    """Markdown → DOCX 转换器：负责样式预置、导航区置顶、书签锚点与表格渲染"""

    def __init__(self):
        """初始化转换器：新建文档、预置样式、准备书签映射"""
        self.doc = Document()
        self._setup_styles()
        self.heading_bookmarks = {}  # 标题书签映射：真实书签名 -> 段落对象
        self._bookmark_seq = 0       # 书签 w:id 自增序号，保证起止标记成对且全文档唯一
        self._bookmark_usage = {}    # 基础书签名使用计数，用于同名标题去重
        self.h2_entries = []         # H2 章节：(书签名, 归一化文本, 范式编号集合)
        self.nav_links = []          # 导航表链接：(超链接元素, 章节文本, 行号)
        self._in_nav_render = False  # 是否正在渲染导航区，导航区自身标题不计入章节表
        self.nav_table_cell = None   # 导航表格单元格引用，供后处理使用
        self._rel_cache = {}         # 外部链接地址 -> rId，避免同一目标重复建关系

    @staticmethod
    def _clean_text(text):
        """清洗文本：剔除 Word 不接受的非法控制字符"""
        if not isinstance(text, str):
            text = str(text)
        text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]', '', text)
        return text

    def _setup_styles(self):
        """预置正文与各级标题样式（中文字体、字号、颜色、行距）"""
        style = self.doc.styles['Normal']
        font = style.font
        font.name = 'Microsoft YaHei'
        font.size = Pt(11)
        style.paragraph_format.space_after = Pt(6)
        style.paragraph_format.line_spacing = 1.5

        for i in range(0, 7):
            if i == 0:
                heading_style = self.doc.styles['Title']
            else:
                heading_style = self.doc.styles[f'Heading {i}']
            
            font = heading_style.font
            font.name = 'Microsoft YaHei'
            font.bold = True
            if i == 0:
                font.size = Pt(24)
                font.color.rgb = RGBColor(0, 51, 102)
            elif i == 1:
                font.size = Pt(18)
                font.color.rgb = RGBColor(0, 76, 153)
            elif i == 2:
                font.size = Pt(16)
                font.color.rgb = RGBColor(0, 102, 153)
            elif i == 3:
                font.size = Pt(14)
                font.color.rgb = RGBColor(51, 102, 153)
            else:
                font.size = Pt(12)
                font.color.rgb = RGBColor(51, 51, 51)


    def _normalize_fences(self, lines):
        """规整 markdown 代码围栏，统一为作者的书写习惯：
        - 带语言的 ```lang 总是开启一个新块（若上一块未关闭则先补一个关闭围栏）
        - 不带语言的 ``` 总是关闭最近一个未关闭的块
        - 未关闭的块在遇到标题或文件末尾时自动补上关闭围栏
        """
        result = []
        is_open = False

        for line in lines:
            if line.startswith('```'):
                lang = line[3:].strip()
                if lang:
                    if is_open:
                        result.append('```')
                    result.append(line)
                    is_open = True
                else:
                    if is_open:
                        result.append(line)
                        is_open = False
            elif is_open and re.match(r'^#{1,6}\s', line):
                result.append('```')
                is_open = False
                result.append(line)
            else:
                result.append(line)

        if is_open:
            result.append('```')

        return result

    def convert(self, md_path: str, output_path: str = 'skill.docx'):
        """把 markdown 源文件完整转换为 docx 文档"""
        md_content = Path(md_path).read_text(encoding='utf-8')
        raw_lines = md_content.split('\n')
        lines = self._normalize_fences(raw_lines)

        # 把导航区块从正文中抽出来，保证它固定渲染在第 1 页，
        # 不受它在 markdown 源文件里所处位置的限制。
        nav_block, lines = self._extract_nav_block(lines)

        # 第一遍不再预建书签映射：书签名在渲染标题时按出现顺序去重生成，
        # 导航链接先写入基础锚点，最后统一校正为真实存在的章节书签。
        # 第二遍：按行生成文档正文内容
        nav_placed = False
        i = 0
        while i < len(lines):
            line = lines[i]
            
            if line.startswith('#'):
                level = len(line) - len(line.lstrip('#'))
                i = self._handle_heading(lines, i)
                if nav_block and not nav_placed and level == 1:
                    self._render_nav_block(nav_block)
                    nav_placed = True
            elif line.startswith('```'):
                i = self._handle_code_block(lines, i)
            elif line.startswith('>'):
                i = self._handle_blockquote(lines, i)
            elif line.startswith('|') and '|' in line[1:]:
                i = self._handle_table(lines, i)
            elif line.strip() == '---':
                self._add_horizontal_rule()
                i += 1
            elif re.match(r'^\s*[-*+]\s', line):
                i = self._handle_list(lines, i, ordered=False)
            elif re.match(r'^\s*\d+\.\s', line):
                i = self._handle_list(lines, i, ordered=True)
            elif line.strip():
                self._add_paragraph(line)
                i += 1
            else:
                i += 1
        
        if nav_block and not nav_placed:
            self._render_nav_block(nav_block)

        # 收尾 1：导航表链接逐一校正为真实 H2 章节书签，保证每一行都能点开对应章节
        nav_fixed = self._fix_nav_links()

        # 收尾 2：其余超链接锚点必须指向真实书签，否则点击无效
        fixed, broken = self._fix_hyperlink_anchors()
        if broken:
            print(f'⚠️ 有 {broken} 个示意性锚点无对应章节，已降级为普通文本；其余 {nav_fixed + fixed} 个链接已校正')
        else:
            print(f'🔗 导航链接校正 {nav_fixed} 个，其余锚点校正 {fixed} 个，全部可点击')

        self.doc.save(output_path)
        print(f'✅ 成功生成 {output_path}')
        return output_path

    def _extract_nav_block(self, lines):
        """识别导航区块（标题 + 引言 + 表格）并把它从正文中剪切出来。

        返回 (nav_block, remaining_lines)；当不存在导航表
        （表头同时含「章节」与「位置/说明」）时 nav_block 为 None。
        """
        for idx, line in enumerate(lines):
            if not (line.startswith('|') and '|' in line[1:]):
                continue
            cells = [cell.strip() for cell in line.split('|')[1:-1]]
            has_chapter = any('章节' in cell for cell in cells)
            has_location_or_desc = any(('位置' in cell or '说明' in cell) for cell in cells)
            if not (has_chapter and has_location_or_desc):
                continue

            start = idx
            j = idx - 1
            while j >= 0:
                stripped = lines[j].strip()
                if stripped == '' or stripped == '---' or stripped.startswith('>'):
                    j -= 1
                    continue
                break
            if j >= 0 and re.match(r'^#{1,3}\s', lines[j]):
                start = j

            end = idx
            while end < len(lines) and lines[end].startswith('|'):
                end += 1
            while end < len(lines) and lines[end].strip() in ('', '---'):
                end += 1

            block = lines[start:end]
            remaining = lines[:start] + lines[end:]
            return block, remaining
        return None, lines

    def _render_nav_block(self, block):
        """把导航区块渲染到第 1 页顶部，随后强制分页"""
        self._in_nav_render = True
        i = 0
        while i < len(block):
            line = block[i]
            if line.startswith('#'):
                i = self._handle_heading(block, i)
            elif line.startswith('>'):
                i = self._handle_blockquote(block, i)
            elif line.startswith('|') and '|' in line[1:]:
                i = self._handle_table(block, i)
            else:
                i += 1
        self._in_nav_render = False
        self.doc.add_page_break()

    def _handle_heading(self, lines, start_idx):
        """处理 markdown 标题行：写入标题样式，并为 H2/H3 挂上书签

        标题里出现 `[文字](目标)` 或 `**加粗**` 时不能把原文直接写进去，
        否则 Word 里既留着 Markdown 标记、链接也点不动；
        这里改为按行内标记渲染，书签与章节匹配统一用剥掉标记后的纯文本。
        """
        line = lines[start_idx]
        level = len(line) - len(line.lstrip('#'))
        text = line.lstrip('#').strip()
        plain = self._plain_markdown(text)

        if level <= 6:
            style_level = level if level > 0 else 0
            if text == plain:
                para = self.doc.add_heading(text, level=style_level)
            else:
                para = self.doc.add_heading('', level=style_level)
                self._add_formatted_text(para, text, heading_level=style_level)
            # 只有 H2/H3 标题参与导航，为其添加书签锚点
            if level >= 2 and level <= 3:
                bookmark_id = self._register_bookmark(plain, para)
                # H2 作为章节入口登记，供导航表链接校正使用
                if level == 2 and not self._in_nav_render:
                    self.h2_entries.append(
                        (bookmark_id, self._norm_key(plain), self._codes_in(plain))
                    )
        else:
            para = self.doc.add_paragraph()
            run = para.add_run(plain)
            run.bold = True
            run.font.size = Pt(11)

        return start_idx + 1

    @staticmethod
    def _plain_markdown(text):
        """剥掉行内 Markdown 标记，得到纯文本（链接只留文字，去加粗/斜体/代码符号）"""
        result = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', str(text or ''))
        result = result.replace('**', '').replace('`', '')
        result = re.sub(r'\*([^*]+)\*', r'\1', result)
        return result.strip()

    def _handle_code_block(self, lines, start_idx):
        """处理代码块：整块渲染为等宽字体 + 浅灰底纹，保留原始换行"""
        first_line = lines[start_idx]
        language = first_line[3:].strip() if len(first_line) > 3 else ''
        
        code_lines = []
        start_idx += 1
        while start_idx < len(lines) and not lines[start_idx].startswith('```'):
            code_lines.append(lines[start_idx])
            start_idx += 1
        
        code_text = '\n'.join(code_lines)
        code_text = self._clean_text(code_text)
        
        para = self.doc.add_paragraph()
        para.paragraph_format.left_indent = Cm(1)
        para.paragraph_format.space_before = Pt(6)
        para.paragraph_format.space_after = Pt(6)
        
        run = para.add_run(code_text)
        run.font.name = 'Consolas'
        run.font.size = Pt(9)
        run.font.color.rgb = RGBColor(0, 0, 128)
        
        run._element.rPr.rFonts.set(qn('w:eastAsia'), 'Consolas')
        
        shading = OxmlElement('w:shd')
        shading.set(qn('w:fill'), 'F5F5F5')
        para._element.get_or_add_pPr().append(shading)
        
        return start_idx + 1

    def _handle_blockquote(self, lines, start_idx):
        """处理引用块：连续以 > 开头的行合并为一个左缩进段落"""
        quote_lines = []
        while start_idx < len(lines) and lines[start_idx].startswith('>'):
            quote_text = lines[start_idx].lstrip('>').strip()
            quote_lines.append(quote_text)
            start_idx += 1
        
        para = self.doc.add_paragraph()
        para.paragraph_format.left_indent = Cm(1)
        
        full_text = '\n'.join(quote_lines)
        self._add_formatted_text(para, full_text)
        
        return start_idx

    def _handle_table(self, lines, start_idx):
        """处理表格：跳过 --- 分隔行，导航表额外补一列可点击的跳转链接"""
        table_lines = []
        while start_idx < len(lines) and lines[start_idx].startswith('|'):
            table_lines.append(lines[start_idx])
            start_idx += 1
        
        if len(table_lines) >= 2:
            rows = []
            for line in table_lines:
                cells = [cell.strip() for cell in line.split('|')[1:-1]]
                if not all(cell.replace('-', '').strip() == '' for cell in cells):
                    rows.append(cells)
            
            if rows:
                num_cols = max(len(row) for row in rows) if rows else 3
                
                # 判断是否为导航表（在所有表头单元格里检索关键词）
                has_chapter = any('章节' in cell for cell in rows[0])
                has_location_or_desc = any('位置' in cell or '说明' in cell for cell in rows[0])
                is_nav_table = has_chapter and has_location_or_desc

                # 导航表在 docx 中追加第三列「位置（点击跳转）」
                docx_num_cols = num_cols + 1 if is_nav_table and num_cols == 2 else num_cols
                table = self.doc.add_table(rows=1, cols=docx_num_cols)
                table.style = 'Table Grid'
                table.alignment = WD_TABLE_ALIGNMENT.CENTER
                
                header_cells = table.rows[0].cells
                for i, cell_text in enumerate(rows[0][:num_cols]):
                    header_cells[i].text = self._clean_text(cell_text)
                    for paragraph in header_cells[i].paragraphs:
                        for run in paragraph.runs:
                            run.bold = True
                
                # 为导航表补写第三列表头
                if is_nav_table and num_cols == 2:
                    header_cells[2].text = '位置（点击跳转）'
                    for paragraph in header_cells[2].paragraphs:
                        for run in paragraph.runs:
                            run.bold = True

                # 逐行填充数据，导航表在最后一列写入可点击链接
                nav_row_no = 0
                for row_data in rows[1:]:
                    row = table.add_row().cells
                    for i, cell_text in enumerate(row_data[:num_cols]):
                        self._add_formatted_text(row[i].paragraphs[0], self._clean_text(cell_text))

                    # 导航表：第三列按章节名生成内部跳转链接
                    if is_nav_table and num_cols == 2:
                        nav_row_no += 1
                        chapter_name = row_data[0].strip() if len(row_data) > 0 else ''
                        self._add_clickable_link(row[2], '点击跳转', chapter_name, nav_row_no)

        return start_idx

    def _add_clickable_link(self, cell, text, chapter_name=None, row_index=0):
        """在单元格内写入内部超链接；锚点先写基础值，收尾时统一校正为真实章节书签"""
        cell.text = ''
        para = cell.paragraphs[0]

        # 先尝试解析markdown链接格式
        link_match = re.match(r'\[([^\]]+)\]\(([^)]+)\)', text)

        if link_match:
            display_text = link_match.group(1)
            raw_anchor = link_match.group(2).lstrip('#')
            bookmark_id = self._generate_bookmark_id(raw_anchor)
        elif chapter_name:
            # 如果是纯文本，直接用章节名生成链接
            display_text = text
            bookmark_id = self._generate_bookmark_id(chapter_name)
        else:
            # 最后fallback：直接显示文本
            run = para.add_run(text)
            run.font.size = Pt(10)
            return

        # 生成超链接
        hyperlink = OxmlElement('w:hyperlink')
        hyperlink.set(qn('w:anchor'), bookmark_id)

        run = OxmlElement('w:r')
        rPr = OxmlElement('w:rPr')

        color = OxmlElement('w:color')
        color.set(qn('w:val'), '0066CC')
        rPr.append(color)

        u = OxmlElement('w:u')
        u.set(qn('w:val'), 'single')
        rPr.append(u)

        b = OxmlElement('w:b')
        rPr.append(b)

        run.append(rPr)

        t_elem = OxmlElement('w:t')
        t_elem.set(qn('xml:space'), 'preserve')
        t_elem.text = f'🔗 {display_text}'
        run.append(t_elem)

        hyperlink.append(run)
        para._p.append(hyperlink)

        # 登记待校正：导航表渲染时章节标题尚未生成书签，必须最后统一对齐
        self.nav_links.append((hyperlink, chapter_name or display_text, row_index))


    def _generate_bookmark_id(self, title_text):
        """由标题文本生成书签名（模拟 GitHub 锚点规则：小写、去标点、空格转连字符）"""
        anchor = title_text.lower()
        anchor = re.sub(r'[^\w\s\-]', '', anchor)
        anchor = anchor.replace(' ', '-')
        anchor = re.sub(r'-+', '-', anchor)
        return anchor.strip('-')

    def _register_bookmark(self, title_text, para):
        """生成全文档唯一的书签名并挂到段落上，返回最终书签名

        同名标题（如每个范式都有「范式描述」「核心实现」）按出现顺序追加序号，
        首个保持原名以便锚点直接命中，后续分别为 `名称-2`、`名称-3`。
        """
        base = self._generate_bookmark_id(title_text)
        if not base:
            base = 'section'
        count = self._bookmark_usage.get(base, 0) + 1
        self._bookmark_usage[base] = count
        bookmark_id = base if count == 1 else f'{base}-{count}'
        self._add_bookmark_to_paragraph(para, bookmark_id)
        self.heading_bookmarks[bookmark_id] = para
        return bookmark_id

    @staticmethod
    def _norm_key(text):
        """锚点归一化：小写后只保留字母、数字与汉字，抹平 emoji、标点、空格差异"""
        return re.sub(r'[^0-9a-z\u4e00-\u9fff]', '', str(text).lower())

    @staticmethod
    def _codes_in(text):
        """抽取文本里的范式编号（如 PY-CORE-003），用于同名章节的精确定位"""
        return set(re.findall(r'PY-CORE-[0-9]{3,}', str(text).upper()))

    def _resolve_anchor(self, anchor, bookmarks=None):
        """把任意锚点解析成文档内真实存在的书签名，逐级放宽匹配条件

        解析顺序：精确命中 → 归一化相等 → 范式编号命中 → 最长包含 → 相似度阈值。
        全部失败时原样返回，交由 _fix_hyperlink_anchors 收尾统一校验。
        """
        if not anchor:
            return anchor
        known = list(bookmarks) if bookmarks else list(self.heading_bookmarks)
        if anchor in known:
            return anchor
        key = self._norm_key(anchor)
        if not key:
            return anchor
        for name in known:
            if self._norm_key(name) == key:
                return name
        codes = self._codes_in(anchor)
        if codes:
            for name in known:
                if codes & self._codes_in(name):
                    return name
        best_name, best_len = None, 0
        for name in known:
            name_key = self._norm_key(name)
            if not name_key:
                continue
            if name_key in key:
                common = len(name_key)
            elif key in name_key:
                common = len(key)
            else:
                common = 0
            if common > best_len:
                best_name, best_len = name, common
        if best_name and best_len >= 6:
            return best_name
        best_ratio, best_name = 0.0, None
        for name in known:
            ratio = difflib.SequenceMatcher(None, key, self._norm_key(name)).ratio()
            if ratio > best_ratio:
                best_ratio, best_name = ratio, name
        if best_name and best_ratio >= 0.62:
            return best_name
        return anchor

    def _fix_nav_links(self):
        """把导航表每一行的锚点对齐到真实存在的 H2 章节书签，返回校正条数

        章节名里的 emoji、括号、编号写法常与标题不完全一致，这里逐级放宽：
        精确相等 → 范式编号相同 → 互相包含 → 相似度阈值 → 按导航行序兜底。
        """
        if not self.h2_entries:
            return 0
        fixed = 0
        for link, chapter_text, row_index in self.nav_links:
            target = self._pick_chapter(chapter_text, row_index)
            if target and link.get(qn('w:anchor')) != target:
                link.set(qn('w:anchor'), target)
                fixed += 1
            elif not target:
                continue
        return fixed

    def _pick_chapter(self, chapter_text, row_index):
        """在 H2 章节里挑出与导航条目最匹配的一个，返回其书签名"""
        key = self._norm_key(chapter_text)
        codes = self._codes_in(chapter_text)
        for bookmark_id, name_key, name_codes in self.h2_entries:
            if key and name_key == key:
                return bookmark_id
        if codes:
            for bookmark_id, _, name_codes in self.h2_entries:
                if codes & name_codes:
                    return bookmark_id
        best_id, best_len = None, 0
        for bookmark_id, name_key, _ in self.h2_entries:
            if not name_key:
                continue
            if name_key in key:
                common = len(name_key)
            elif key in name_key:
                common = len(key)
            else:
                common = 0
            if common > best_len:
                best_id, best_len = bookmark_id, common
        if best_id and best_len >= 6:
            return best_id
        best_ratio, best_id = 0.0, None
        for bookmark_id, name_key, _ in self.h2_entries:
            ratio = difflib.SequenceMatcher(None, key, name_key).ratio()
            if ratio > best_ratio:
                best_ratio, best_id = ratio, bookmark_id
        if best_id and best_ratio >= 0.62:
            return best_id
        if 1 <= row_index <= len(self.h2_entries):
            return self.h2_entries[row_index - 1][0]
        return None

    def _collect_bookmarks(self):
        """收集正文里所有真实书签名（跳过 Word 内部以下划线开头的保留名）"""
        names = []
        for element in self.doc.element.body.iter(qn('w:bookmarkStart')):
            name = element.get(qn('w:name')) or ''
            if name and not name.startswith('_') and name not in names:
                names.append(name)
        return names

    def _fix_hyperlink_anchors(self):
        """收尾校验：把指向不存在书签的超链接重写为真实锚点，保证每个链接都可点击

        返回 (修复数, 仍失效数)；仍失效数必须为 0 才算通过。
        """
        bookmarks = self._collect_bookmarks()
        bookmark_set = set(bookmarks)
        fixed = 0
        broken = 0
        for link in list(self.doc.element.body.iter(qn('w:hyperlink'))):
            anchor = link.get(qn('w:anchor'))
            if not anchor or anchor in bookmark_set:
                continue
            resolved = self._resolve_anchor(anchor, bookmarks)
            if resolved in bookmark_set:
                link.set(qn('w:anchor'), resolved)
                fixed += 1
            else:
                # 无法落到任何真实章节（如文档里演示语法的 #锚点），退化为普通文本，避免留下点不动的假链接
                self._degrade_hyperlink(link)
                broken += 1
        return fixed, broken

    @staticmethod
    def _degrade_hyperlink(link):
        """把无法解析的超链接降级为普通文本 run，保持原有位置与文字"""
        parent = link.getparent()
        index = parent.index(link)
        for child in list(link):
            if child.tag == qn('w:r'):
                rPr = child.find(qn('w:rPr'))
                if rPr is not None:
                    for tag in ('w:color', 'w:u'):
                        for elem in rPr.findall(qn(tag)):
                            rPr.remove(elem)
            parent.insert(index, child)
            index += 1
        parent.remove(link)

    def _add_bookmark_to_paragraph(self, para, bookmark_name):
        """给段落挂上 Word 书签（bookmarkStart + bookmarkEnd）

        起止标记共用同一个自增 w:id（Word 靠它配对），起始标记必须插在 pPr 之后，
        否则违反 OOXML 顺序要求，会导致文档被判定为需要修复、书签点击失效。
        """
        self._bookmark_seq += 1
        bookmark_id = str(self._bookmark_seq)

        bookmark_start = OxmlElement('w:bookmarkStart')
        bookmark_start.set(qn('w:id'), bookmark_id)
        bookmark_start.set(qn('w:name'), bookmark_name)

        bookmark_end = OxmlElement('w:bookmarkEnd')
        bookmark_end.set(qn('w:id'), bookmark_id)

        pPr = para._p.pPr
        if pPr is not None:
            pPr.addnext(bookmark_start)
        else:
            para._p.insert(0, bookmark_start)
        para._p.append(bookmark_end)

    def _handle_list(self, lines, start_idx, ordered=False):
        """处理列表：无序列表加圆点前缀，有序列表保留原始编号"""
        while start_idx < len(lines):
            line = lines[start_idx]
            
            if ordered:
                match = re.match(r'^\s*\d+\.\s+(.*)', line)
            else:
                match = re.match(r'^\s*[-*+]\s+(.*)', line)
            
            if match:
                item_text = match.group(1).strip()
                
                para = self.doc.add_paragraph()
                if ordered:
                    pass
                else:
                    run = para.add_run("• ")
                    run.bold = True
                
                if item_text:
                    self._add_formatted_text(para, self._clean_text(item_text))
                
                start_idx += 1
            else:
                break
        
        return start_idx

    def _add_paragraph(self, text):
        """写入普通段落，交由格式化方法解析行内标记"""
        para = self.doc.add_paragraph()
        self._add_formatted_text(para, self._clean_text(text))

    def _add_formatted_text(self, paragraph, text, bold=False, italic=False, heading_level=0):
        """解析行内标记：加粗 **、斜体 *、反引号代码、markdown 链接

        `**加粗**` 内部经常套着链接（如版本标题 `**…新增 [config/brand_rules.txt](…)…**`），
        这里对加粗/斜体内容递归解析，保证嵌套的链接同样落成可点击超链接；
        `heading_level` 非 0 时表示正在渲染标题，代码片段只换字体、不改字号与颜色。
        链接尾部误写成全角「）」时先归一成半角，避免整条链接退化成纯文本。
        """
        text = re.sub(r'\]\(([^)）]*)\）', lambda m: '](' + m.group(1) + ')', text)
        pattern = r'(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`|\[[^\]]+\]\([^)]+\))'
        parts = re.split(pattern, text)

        for part in parts:
            if not part:
                continue

            if part.startswith('**') and part.endswith('**') and len(part) > 4:
                self._add_formatted_text(paragraph, part[2:-2], bold=True,
                                         italic=italic, heading_level=heading_level)
            elif part.startswith('*') and part.endswith('*') and len(part) > 2:
                self._add_formatted_text(paragraph, part[1:-1], bold=bold,
                                         italic=True, heading_level=heading_level)
            elif part.startswith('`') and part.endswith('`') and len(part) > 2:
                run = paragraph.add_run(part[1:-1])
                run.font.name = 'Consolas'
                run._element.rPr.rFonts.set(qn('w:eastAsia'), 'Consolas')
                if heading_level:
                    # 标题内代码只换字体，字号与颜色跟随标题样式
                    if bold:
                        run.bold = True
                else:
                    run.font.size = Pt(10)
                    run.font.color.rgb = RGBColor(128, 0, 0)
                if italic:
                    run.italic = True
            elif part.startswith('[') and '](' in part:
                # markdown 链接一律落成真正的超链接元素，保证 Word 内可点击
                link_match = re.match(r'\[([^\]]+)\]\(([^)]+)\)', part)
                if link_match:
                    self._add_hyperlink(paragraph, link_match.group(1),
                                        link_match.group(2), bold=bold)
                else:
                    paragraph.add_run(self._clean_text(part))
            else:
                run = paragraph.add_run(self._clean_text(part))
                if bold:
                    run.bold = True
                if italic:
                    run.italic = True

    def _add_hyperlink(self, paragraph, text, url, bold=False):
        """写入可点击超链接：文档内锚点走 w:anchor，其余走外部关系"""
        target = url.strip()
        anchor = ''
        if target.startswith('#'):
            anchor = target[1:]
        elif target.lower().startswith('skill.md#'):
            fragment = target.split('#', 1)[1]
            anchor = '' if re.match(r'^L\d+', fragment) else fragment
            target = 'skill.md' if anchor == '' else target
        if anchor:
            anchor = urllib.parse.unquote(anchor)
            if re.match(r'^L\d+', anchor):
                anchor = ''
        if not anchor:
            # 同一文档的行号锚点（如 skill.md#L480）无法在 Word 内定位，退化为打开源文件
            target = re.sub(r'#L\d+.*$', '', target) or target
            if target.lower().startswith('skill.md'):
                target = 'skill.md'
            rel_id = self._rel_cache.get(target)
            if not rel_id:
                try:
                    rel_id = self.doc.part.relate_to(target, RT.HYPERLINK, is_external=True)
                    self._rel_cache[target] = rel_id
                except (ValueError, KeyError):
                    paragraph.add_run(self._clean_text(text))
                    return
        hyperlink = OxmlElement('w:hyperlink')
        if anchor:
            hyperlink.set(qn('w:anchor'), anchor)
        else:
            hyperlink.set(qn('r:id'), rel_id)
        hyperlink.append(self._hyperlink_run(text, bold))
        paragraph._p.append(hyperlink)

    @staticmethod
    def _hyperlink_run(text, bold=False):
        """构造超链接内的文本 run，统一蓝色下划线样式"""
        run = OxmlElement('w:r')
        rPr = OxmlElement('w:rPr')
        if bold:
            rPr.append(OxmlElement('w:b'))
        color = OxmlElement('w:color')
        color.set(qn('w:val'), '0563C1')
        rPr.append(color)
        underline = OxmlElement('w:u')
        underline.set(qn('w:val'), 'single')
        rPr.append(underline)
        run.append(rPr)
        t = OxmlElement('w:t')
        t.text = text
        t.set(qn('xml:space'), 'preserve')
        run.append(t)
        return run

    def _add_horizontal_rule(self):
        """写入一条分隔线（段落底边框实现）"""
        para = self.doc.add_paragraph()
        para.paragraph_format.space_before = Pt(12)
        para.paragraph_format.space_after = Pt(12)
        
        pBdr = OxmlElement('w:pBdr')
        bottom = OxmlElement('w:bottom')
        bottom.set(qn('w:val'), 'single')
        bottom.set(qn('w:sz'), '6')
        bottom.set(qn('w:space'), '1')
        bottom.set(qn('w:color'), 'auto')
        pBdr.append(bottom)
        para._element.get_or_add_pPr().append(pBdr)


def main():
    """入口函数：读取项目根目录的 skill.md，生成同目录下的 skill.docx"""
    base_dir = Path(__file__).resolve().parent.parent
    md_path = str(base_dir / 'skill.md')
    docx_path = str(base_dir / 'skill.docx')

    print('📖 正在解析 skill.md...')
    
    converter = MarkdownToDocxConverter()
    
    print('📝 正在生成 skill.docx (完整版)...')
    output_file = converter.convert(md_path, docx_path)
    
    file_size = Path(output_file).stat().st_size
    print(f'✅ 完成! 文件大小: {file_size / 1024:.1f} KB')


if __name__ == '__main__':
    main()