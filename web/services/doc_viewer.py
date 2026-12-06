import html
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Optional, Tuple

_STRIP_CONTAINER_TAGS = {"script", "iframe", "object", "applet"}
_STRIP_VOID_TAGS = {"embed", "base", "meta", "link"}
_HTML_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_URL_ATTRS = {"href", "src", "action", "formaction", "xlink:href", "poster", "data"}


class _SafeHTMLSanitizer(HTMLParser):
    """Lightweight HTML sanitizer stripping scripts, iframes, objects, embeds, event handlers, and dangerous URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._out: List[str] = []
        self._skip_depth: int = 0

    def _is_dangerous_url(self, value: str) -> bool:
        decoded = html.unescape(value or "")
        compact = re.sub(r"[\x00-\x20]+", "", decoded).lower()
        return (
            compact.startswith("javascript:")
            or compact.startswith("vbscript:")
            or compact.startswith("data:text/html")
        )

    def _format_attrs(self, attrs: List[Tuple[str, Optional[str]]]) -> str:
        parts: List[str] = []
        for raw_name, raw_val in attrs:
            if not raw_name:
                continue
            name = raw_name.lower().strip()
            # Strip inline event handlers (onclick, onerror, onload, ...) and iframe srcdoc
            if name.startswith("on") or name == "srcdoc":
                continue
            val = "" if raw_val is None else raw_val
            if name in _URL_ATTRS and self._is_dangerous_url(val):
                continue
            escaped_val = html.escape(html.unescape(val), quote=True)
            parts.append(f' {name}="{escaped_val}"')
        return "".join(parts)

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _STRIP_CONTAINER_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0 or t in _STRIP_VOID_TAGS:
            return
        self._out.append(f"<{t}{self._format_attrs(attrs)}>")

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if self._skip_depth > 0 or t in _STRIP_CONTAINER_TAGS or t in _STRIP_VOID_TAGS:
            return
        self._out.append(f"<{t}{self._format_attrs(attrs)}>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _STRIP_CONTAINER_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or t in _STRIP_VOID_TAGS or t in _HTML_VOID_TAGS:
            return
        self._out.append(f"</{t}>")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._out.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._skip_depth == 0:
            self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._skip_depth == 0:
            self._out.append(f"&#{name};")

    def get_html(self) -> str:
        return "".join(self._out)


def sanitize_html(raw_html: str) -> str:
    """
    Sanitizes HTML output from mammoth / LibreOffice soffice to prevent XSS:
    - Strips <script>, <iframe>, <object>, <embed> elements (and contents of container tags)
    - Strips inline on*=... event handler attributes
    - Strips javascript:, vbscript:, and data:text/html URLs
    """
    if not raw_html:
        return ""
    parser = _SafeHTMLSanitizer()
    parser.feed(raw_html)
    parser.close()
    return parser.get_html()


def docx_to_html(file_path: Path) -> str:
    """
    Parses a DOCX file and returns structured HTML with full Hebrew RTL formatting,
    headings, paragraphs, lists, bold, italic, underline, and tables.
    Works with standard library zipfile and xml.etree without external dependencies.
    """
    # If mammoth is available, try it first
    try:
        import mammoth
        with open(file_path, "rb") as docx_file:
            result = mammoth.convert_to_html(docx_file)
            if result.value and len(result.value.strip()) > 0:
                safe_html = sanitize_html(result.value)
                return f"<div class='doc-body-inner'>{safe_html}</div>"
    except Exception:
        pass

    W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

    def get_tag(elem) -> str:
        tag = elem.tag
        if tag.startswith(f"{{{W_NS}}}"):
            return tag[len(f"{{{W_NS}}}"):]
        return tag.split("}")[-1] if "}" in tag else tag

    def parse_run(r_elem) -> str:
        is_bold = False
        is_italic = False
        is_underline = False

        r_pr = r_elem.find(f"{{{W_NS}}}rPr")
        if r_pr is not None:
            for child in r_pr:
                ctag = get_tag(child)
                cval = child.attrib.get(f"{{{W_NS}}}val", "1").lower()
                if cval not in ("0", "false"):
                    if ctag == "b":
                        is_bold = True
                    elif ctag == "i":
                        is_italic = True
                    elif ctag == "u":
                        is_underline = True

        run_text = []
        for child in r_elem:
            ctag = get_tag(child)
            if ctag == "t":
                t = child.text or ""
                escaped = html.escape(t)
                run_text.append(escaped)
            elif ctag == "br":
                run_text.append("<br>")
            elif ctag == "tab":
                run_text.append("&emsp;")

        res = "".join(run_text)
        if not res:
            return ""
        if is_bold:
            res = f"<strong>{res}</strong>"
        if is_italic:
            res = f"<em>{res}</em>"
        if is_underline:
            res = f"<u>{res}</u>"
        return res

    def parse_p(p_elem) -> str:
        align = "right"
        is_heading = False
        heading_lvl = 1
        is_bullet = False

        p_pr = p_elem.find(f"{{{W_NS}}}pPr")
        if p_pr is not None:
            jc = p_pr.find(f"{{{W_NS}}}jc")
            if jc is not None:
                val = jc.attrib.get(f"{{{W_NS}}}val", "").lower()
                if val in ("center", "centre"):
                    align = "center"
                elif val in ("left", "start"):
                    align = "left"
                elif val in ("right", "end"):
                    align = "right"
                elif val == "both":
                    align = "justify"

            p_style = p_pr.find(f"{{{W_NS}}}pStyle")
            if p_style is not None:
                sval = p_style.attrib.get(f"{{{W_NS}}}val", "").lower()
                if "heading1" in sval or "title" in sval:
                    is_heading = True
                    heading_lvl = 1
                elif "heading2" in sval:
                    is_heading = True
                    heading_lvl = 2
                elif "heading3" in sval:
                    is_heading = True
                    heading_lvl = 3
                elif any(c in sval for c in ["heading", "כותרת"]):
                    is_heading = True
                    heading_lvl = 2

            num_pr = p_pr.find(f"{{{W_NS}}}numPr")
            if num_pr is not None:
                is_bullet = True

        runs_html = []
        for child in p_elem:
            if get_tag(child) == "r":
                runs_html.append(parse_run(child))

        line = "".join(runs_html).strip()
        if not line:
            return "<p class='doc-empty-p'>&nbsp;</p>"

        style_attr = f"style='text-align: {align};'"
        if is_heading:
            return f"<h{heading_lvl} class='doc-heading' {style_attr}>{line}</h{heading_lvl}>"
        elif is_bullet:
            return f"<div class='doc-list-item' {style_attr}><span class='doc-bullet'>•</span> {line}</div>"
        else:
            return f"<p class='doc-p' {style_attr}>{line}</p>"

    def parse_tbl(tbl_elem) -> str:
        rows = []
        for tr in tbl_elem.findall(f"{{{W_NS}}}tr"):
            cells = []
            for tc in tr.findall(f"{{{W_NS}}}tc"):
                cell_parts = []
                for p in tc.findall(f"{{{W_NS}}}p"):
                    p_res = parse_p(p)
                    if p_res:
                        cell_parts.append(p_res)
                cells.append(f"<td class='doc-td'>{''.join(cell_parts) or '&nbsp;'}</td>")
            if cells:
                rows.append(f"<tr class='doc-tr'>{''.join(cells)}</tr>")
        if not rows:
            return ""
        return f"<table class='doc-table'><tbody>{''.join(rows)}</tbody></table>"

    try:
        if not zipfile.is_zipfile(file_path):
            return "<p style='color: #ef4444;'>הקובץ אינו קובץ DOCX תקין או שנפגם.</p>"

        with zipfile.ZipFile(file_path, "r") as docx_zip:
            if "word/document.xml" not in docx_zip.namelist():
                return "<p style='color: #ef4444;'>לא נמצא תוכן מסמך בקובץ הוורד.</p>"

            xml_data = docx_zip.read("word/document.xml")
            root = ET.fromstring(xml_data)
            body = root.find(f"{{{W_NS}}}body")
            if body is None:
                return "<p>(מסמך ריק)</p>"

            output = []
            for child in body:
                ctag = get_tag(child)
                if ctag == "p":
                    p_res = parse_p(child)
                    if p_res:
                        output.append(p_res)
                elif ctag == "tbl":
                    tbl_res = parse_tbl(child)
                    if tbl_res:
                        output.append(tbl_res)

            return f"<div class='doc-body-inner'>{''.join(output)}</div>" if output else "<p>(מסמך ריק מתוכן)</p>"
    except Exception as e:
        return f"<p style='color: #ef4444;'>שגיאה בקריאת מסמך DOCX: {html.escape(str(e))}</p>"


def extract_text_from_doc(file_path: Path) -> str:
    """Extracts readable Hebrew and Unicode text from legacy .doc and RTF files."""
    # Try soffice (LibreOffice) headless conversion if installed on server
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = ["soffice", "--headless", "--convert-to", "html:XHTML Writer File", "--outdir", tmpdir, str(file_path)]
            subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
            out_files = list(Path(tmpdir).glob("*.html"))
            if out_files and out_files[0].stat().st_size > 0:
                html_txt = out_files[0].read_text(encoding="utf-8", errors="ignore")
                body_match = re.search(r"<body[^>]*>(.*?)</body>", html_txt, re.DOTALL | re.IGNORECASE)
                if body_match and len(body_match.group(1).strip()) > 0:
                    safe_html = sanitize_html(body_match.group(1))
                    return f"<div class='doc-body-inner'>{safe_html}</div>"
    except Exception:
        pass

    try:
        data = file_path.read_bytes()
        extracted_lines = []

        # Try UTF-16LE decoding (standard for Microsoft Word binary strings)
        try:
            u16 = data.decode("utf-16le", errors="ignore")
            lines = [line.strip() for line in re.split(r"[\r\n\x00-\x08\x0b\x0c\x0e-\x1f]+", u16) if len(line.strip()) >= 3]
            hebrew_lines = [line for line in lines if any("\u0590" <= c <= "\u05FF" for c in line)]
            if len(hebrew_lines) >= 3:
                extracted_lines = hebrew_lines
        except Exception:
            pass

        if not extracted_lines:
            # Try Windows-1255 decoding
            try:
                cp = data.decode("cp1255", errors="ignore")
                lines = [line.strip() for line in re.split(r"[\r\n\x00-\x08\x0b\x0c\x0e-\x1f]+", cp) if len(line.strip()) >= 3]
                hebrew_lines = [line for line in lines if any("\u0590" <= c <= "\u05FF" for c in line)]
                if len(hebrew_lines) >= 3:
                    extracted_lines = hebrew_lines
            except Exception:
                pass

        if extracted_lines:
            out = ["<div class='doc-legacy-notice'><small>📄 תצוגת טקסט מחולצת מקובץ Word ישן (.doc)</small></div>"]
            for line in extracted_lines:
                out.append(f"<p class='doc-p'>{html.escape(line)}</p>")
            return f"<div class='doc-body-inner'>{''.join(out)}</div>"
        return "<p class='doc-notice'>קובץ Word בתבנית ישנה (.doc). מומלץ להמיר ל-DOCX לתצוגה מעוצבת מלאה.</p>"
    except Exception as e:
        return f"<p style='color: #ef4444;'>לא ניתן לפענח מסמך: {html.escape(str(e))}</p>"


def text_to_html(file_path: Path) -> str:
    for enc in ["utf-8-sig", "utf-8", "cp1255", "windows-1255", "iso-8859-8"]:
        try:
            txt = file_path.read_text(encoding=enc)
            lines = txt.splitlines()
            out = [f"<p class='doc-p'>{html.escape(line) if line.strip() else '&nbsp;'}</p>" for line in lines]
            return f"<div class='doc-body-inner'>{''.join(out)}</div>"
        except Exception:
            continue
    return "<p style='color: #ef4444;'>לא ניתן לקרוא את קובץ הטקסט.</p>"


def build_protected_doc_page(filename: str, body_html: str) -> str:
    """Builds the read-only, watermarked HTML document viewer page."""
    escaped_name = html.escape(filename)
    return f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escaped_name} | קריאת מסמך באוויר</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Assistant:wght@300;400;500;600;700;800&display=swap">
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 0;
      background: #f1f5f9;
      color: #0f172a;
      font-family: 'Assistant', sans-serif;
      direction: rtl;
      -webkit-touch-callout: none;
      -webkit-user-select: none;
      user-select: none;
    }}
    .top-bar {{
      position: sticky;
      top: 0;
      z-index: 1000;
      background: #0f172a;
      color: #f8fafc;
      padding: 14px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
    }}
    .doc-title {{
      font-size: 18px;
      font-weight: 700;
      display: flex;
      align-items: center;
      gap: 10px;
    }}
    .badge {{
      background: #2563eb;
      color: #fff;
      font-size: 12px;
      padding: 3px 8px;
      border-radius: 6px;
      font-weight: 600;
    }}
    .security-notice {{
      font-size: 13px;
      color: #94a3b8;
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .doc-container {{
      max-width: 860px;
      margin: 32px auto 80px auto;
      background: #ffffff;
      padding: 48px 60px;
      border-radius: 14px;
      box-shadow: 0 4px 25px rgba(0, 0, 0, 0.07);
      border: 1px solid #e2e8f0;
      position: relative;
      min-height: 85vh;
      font-size: 18px;
      line-height: 1.85;
    }}
    .doc-container h1, .doc-container h2, .doc-container h3 {{
      color: #0f172a;
      font-weight: 800;
      margin-top: 1.4em;
      margin-bottom: 0.5em;
    }}
    .doc-container h1 {{ font-size: 26px; border-bottom: 2px solid #e2e8f0; padding-bottom: 8px; }}
    .doc-container h2 {{ font-size: 22px; }}
    .doc-container h3 {{ font-size: 19px; }}
    .doc-container p {{
      margin: 0 0 1.1em 0;
      text-align: justify;
    }}
    .doc-container table {{
      width: 100%;
      border-collapse: collapse;
      margin: 1.5em 0;
    }}
    .doc-container td, .doc-container th {{
      border: 1px solid #e2e8f0;
      padding: 10px 14px;
    }}
    .doc-container img {{
      max-width: 100%;
      height: auto;
      pointer-events: none;
      -webkit-user-drag: none;
    }}
    .watermark {{
      position: fixed;
      top: 50%;
      left: 50%;
      transform: translate(-50%, -50%) rotate(-30deg);
      font-size: 42px;
      font-weight: 800;
      color: rgba(15, 23, 42, 0.04);
      pointer-events: none;
      white-space: nowrap;
      z-index: 500;
    }}
    @media print {{
      body * {{ display: none !important; }}
      body::before {{
        content: "הדפסת מסמכי הישיבה חסומה להגנה על זכויות יוצרים." !important;
        display: block !important;
        font-size: 24pt !important;
        text-align: center !important;
        margin-top: 200px !important;
      }}
    }}
  </style>
</head>
<body oncontextmenu="return false;">
  <div class="top-bar">
    <div class="doc-title">
      <span>📄</span>
      <span>{escaped_name}</span>
      <span class="badge">צפייה באוויר בלבד</span>
    </div>
    <div class="security-notice">
      <span>🔒</span>
      <span>קריאה בלבד • הורדה והעתקה חסומות</span>
    </div>
  </div>

  <div class="watermark">
    מו"ר הרב צבי קוסטינר שליט"א • ישיבת מדברה כעדן • לצפייה בלבד
  </div>

  <main class="doc-container">
    {body_html}
  </main>

  <script>
    document.addEventListener('contextmenu', e => e.preventDefault());
    document.addEventListener('copy', e => e.preventDefault());
    document.addEventListener('cut', e => e.preventDefault());
    document.addEventListener('keydown', e => {{
      if (e.key === 'F12' || e.keyCode === 123) {{
        e.preventDefault();
        e.stopPropagation();
        return;
      }}
      if ((e.ctrlKey || e.metaKey) && e.shiftKey) {{
        const k = e.key.toLowerCase();
        if (['i', 'j', 'c', 'k'].includes(k)) {{
          e.preventDefault();
          e.stopPropagation();
          return;
        }}
      }}
      if (e.ctrlKey || e.metaKey) {{
        const k = e.key.toLowerCase();
        if (['s', 'p', 'c', 'u', 'a', 'x'].includes(k)) {{
          e.preventDefault();
        }}
      }}
    }});
  </script>
</body>
</html>"""
