from .shared import *

# This file contains small editor-related UI utilities:
# 1. SyntaxHighlighter - colors code tokens inside the text editor.
# 2. AvatarLabel       - draws a circular avatar from a participant name.
# 3. TextStore         - keeps the latest full text for each open/shared file.

class SyntaxHighlighter(QSyntaxHighlighter):
    """
    Lightweight syntax highlighter for the ViewShare editor.

    It applies regex-based highlighting to Python, JavaScript/TypeScript,
    and a generic fallback for other file types. It does not fully parse code;
    it simply colors common tokens such as keywords, strings, numbers, comments,
    functions, and classes.
    """

    # Shared color palette used by all supported languages.
    # The colors match the dark theme used by the ViewShare UI.
    C_KW   = QColor("#ff7b72")  # Keywords, for example if/class/return.
    C_BI   = QColor("#d2a8ff")  # Built-ins, for example print/len/type.
    C_STR  = QColor("#a5d6ff")  # String literals.
    C_NUM  = QColor("#79c0ff")  # Numeric literals.
    C_CMT  = QColor("#8b949e")  # Comments.
    C_FN   = QColor("#d2a8ff")  # Function names.
    C_CLS  = QColor("#ffa657")  # Class names.
    C_DEC  = QColor("#e3b341")  # Decorators, for example @staticmethod.
    C_SELF = QColor("#e6edf3")  # Python self/cls references.

    # Python keywords highlighted when editing .py-like files.
    PY_KW = {"False","None","True","and","as","assert","async","await","break","class",
             "continue","def","del","elif","else","except","final____","for","from","global",
             "if","import","in","is","lambda","nonlocal","not","or","pass","raise","return",
             "try","while","with","yield"}
    # JavaScript / TypeScript keywords highlighted in JS/TS files.
    JS_KW = {"break","case","catch","class","const","continue","debugger","default","delete",
             "do","else","export","extends","final____","for","function","if","import","in",
             "instanceof","let","new","of","return","static","super","switch","this","throw",
             "try","typeof","var","void","while","with","yield","async","await","from",
             "null","undefined","true","false"}
    # Generic programming terms used when the language is unknown.
    GEN_KW = {"int","float","str","bool","list","dict","tuple","set","type","void","string",
              "number","boolean","any","object","public","private","protected","interface",
              "enum","struct","namespace","abstract","override","readonly"}

    def __init__(self, doc: QTextDocument, lang: str = ""):
        """
        Attach the highlighter to a QTextDocument.

        Args:
            doc: The Qt text document to color.
            lang: File extension/language, for example "py", "js", or "ts".
        """
        super().__init__(doc)
        self.lang = lang.lower().lstrip(".")
        # Each rule is a compiled regex paired with the QTextCharFormat to apply.
        self._rules: List[Tuple[re.Pattern, QTextCharFormat]] = []
        self._build()

    def _fmt(self, color, bold=False, italic=False):
        """Create a QTextCharFormat with the requested color and font style."""
        f = QTextCharFormat()
        f.setForeground(color)
        if bold: f.setFontWeight(QFont.Bold)
        if italic: f.setFontItalic(True)
        return f

    def set_lang(self, lang: str):
        """
        Change the active language and rebuild the highlighting rules.

        This is called when the editor switches to another file type.
        """
        self.lang = lang.lower().lstrip(".")
        self._rules.clear(); self._build(); self.rehighlight()

    def _build(self):
        """
        Build regex highlighting rules for the selected language.

        The rules are intentionally simple and fast, which is suitable for a
        collaborative editor where the UI should stay responsive.
        """
        add = self._rules.append
        lang = self.lang
        if lang in ("py", "pyw", "pyi"):
            # Python-specific rules: decorators, function/class names,
            # self/cls, strings, numbers, keywords, builtins, and comments.
            add((re.compile(r"@[\w.]+"),          self._fmt(self.C_DEC)))
            add((re.compile(r"\bdef\s+(\w+)"),     self._fmt(self.C_FN,  bold=True)))
            add((re.compile(r"\bclass\s+(\w+)"),   self._fmt(self.C_CLS, bold=True)))
            add((re.compile(r"\b(self|cls)\b"),    self._fmt(self.C_SELF)))
            add((re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"'), self._fmt(self.C_STR)))
            add((re.compile(r"'[^'\\]*(?:\\.[^'\\]*)*'"), self._fmt(self.C_STR)))
            add((re.compile(r"\b0[xX][0-9a-fA-F]+|\b\d+\.?\d*(?:[eE][+-]?\d+)?"), self._fmt(self.C_NUM)))
            add((re.compile(r"\b(" + "|".join(sorted(self.PY_KW)) + r")\b"), self._fmt(self.C_KW, bold=True)))
            builtins = "print|len|range|type|isinstance|int|float|str|list|dict|tuple|set|bool|open|input|super|object|property|staticmethod|classmethod"
            add((re.compile(r"\b(" + builtins + r")\b"), self._fmt(self.C_BI)))
            add((re.compile(r"#[^\n]*"), self._fmt(self.C_CMT, italic=True)))
        elif lang in ("js","ts","jsx","tsx","mjs"):
            # JavaScript/TypeScript-specific rules.
            add((re.compile(r"`[^`\\]*(?:\\.[^`\\]*)*`"), self._fmt(self.C_STR)))
            add((re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"'), self._fmt(self.C_STR)))
            add((re.compile(r"'[^'\\]*(?:\\.[^'\\]*)*'"), self._fmt(self.C_STR)))
            add((re.compile(r"\b\d+\.?\d*\b"),            self._fmt(self.C_NUM)))
            add((re.compile(r"\b(" + "|".join(sorted(self.JS_KW)) + r")\b"), self._fmt(self.C_KW, bold=True)))
            add((re.compile(r"\bfunction\s+(\w+)"),        self._fmt(self.C_FN,  bold=True)))
            add((re.compile(r"\bclass\s+(\w+)"),           self._fmt(self.C_CLS, bold=True)))
            add((re.compile(r"//[^\n]*"),                  self._fmt(self.C_CMT, italic=True)))
        else:
            # Generic fallback for unsupported extensions.
            add((re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"'), self._fmt(self.C_STR)))
            add((re.compile(r"'[^']?'"),                  self._fmt(self.C_STR)))
            add((re.compile(r"\b\d+\.?\d*\b"),            self._fmt(self.C_NUM)))
            add((re.compile(r"\b(" + "|".join(sorted(self.GEN_KW)) + r")\b"), self._fmt(self.C_KW, bold=True)))
            add((re.compile(r"//[^\n]*"),                  self._fmt(self.C_CMT, italic=True)))
            add((re.compile(r"/\*.*?\*/", re.DOTALL),     self._fmt(self.C_CMT, italic=True)))

    def highlightBlock(self, text: str):
        """
        Qt calls this for each visible text block/line.

        Every regex rule is applied to the current line. If a regex has a
        capture group, only that captured part is colored, for example only
        the function name in "def function_name(...)".
        """
        for pat, fmt in self._rules:
            for m in pat.finditer(text):
                s = m.start()
                if m.lastindex:
                    sub = m.group(1)
                    try: s = text.index(sub, s)
                    except ValueError: continue
                    self.setFormat(s, len(sub), fmt)
                else:
                    self.setFormat(s, m.end()-s, fmt)
        # Python triple-quoted strings can span multiple blocks, so they need
        # extra state handling beyond one-line regex matching.
        if self.lang in ("py","pyw","pyi"):
            self._multiline(text, '"""', 1)
            self._multiline(text, "'''", 2)

    def _multiline(self, text, delim, state):
        """
        Highlight Python multiline strings.

        Qt stores a numeric state per block. If the previous block was inside
        a multiline string, this block continues that formatting until the
        closing delimiter is found.
        """
        fmt = self._fmt(self.C_STR)
        if self.previousBlockState() == state:
            end = text.find(delim)
            if end == -1:
                self.setCurrentBlockState(state)
                self.setFormat(0, len(text), fmt)
                return
            self.setFormat(0, end+len(delim), fmt)
            i = end+len(delim)
        else:
            i = 0
        while True:
            s = text.find(delim, i)
            if s == -1: break
            e = text.find(delim, s+len(delim))
            if e == -1:
                self.setCurrentBlockState(state)
                self.setFormat(s, len(text)-s, fmt)
                return
            self.setFormat(s, e+len(delim)-s, fmt)
            i = e+len(delim)




# ═══════════════════════════════════════════════════════════
#  AVATAR LABEL
# ═══════════════════════════════════════════════════════════

class AvatarLabel(QLabel):
    """
    Circular avatar widget used beside participant names.

    The avatar color is generated from the name, so each participant gets a
    consistent visual identity across the interface.
    """

    def __init__(self, name: str, size: int = 36, parent=None):
        super().__init__(parent)
        self._sz = size
        self.setFixedSize(size, size)
        self.set_name(name)

    def set_name(self, name: str):
        """
        Render the avatar image for the given display name.

        The image includes a circular gradient background and initials based
        on the first one or two words of the participant's name.
        """
        self._name = name
        # Draw onto a transparent pixmap that becomes the final avatar image.
        pix = QPixmap(self._sz, self._sz); pix.fill(Qt.transparent)
        p = QPainter(pix); p.setRenderHint(QPainter.Antialiasing)
        # avatar_color() comes from shared.py and returns a stable RGB color
        # based on the participant name.
        r,g,b = avatar_color(name)
        path = QPainterPath(); path.addEllipse(1,1,self._sz-2,self._sz-2)
        grd = QLinearGradient(0,0,self._sz,self._sz)
        grd.setColorAt(0, QColor(r,g,b,220))
        grd.setColorAt(1, QColor(min(r+40,255),min(g+40,255),min(b+70,255),220))
        p.fillPath(path, QBrush(grd))
        # Use up to two initials, for example "Olga Lifshitz" -> "OL".
        initials = "".join(w[0].upper() for w in name.split()[:2]) or "?"
        p.setFont(QFont("Segoe UI", max(9,self._sz//3), QFont.Bold))
        p.setPen(QColor(255,255,255,230))
        p.drawText(pix.rect(), Qt.AlignCenter, initials)
        p.end(); self.setPixmap(pix)


# ═══════════════════════════════════════════════════════════
#  TEXT STORE  (simple authoritative text per file)
#
#  Design: no OT, no ops, no transforms.
#  Each peer holds the full text. On edit, after a 150ms debounce,
#  broadcast the full text. Receiver line-diffs and patches only
#  the changed lines. Always converges. Always correct.
#
#  The "who changed what" gutter annotation is tracked per-line
#  locally and cleared on Save.
# ═══════════════════════════════════════════════════════════

class TextStore:
    """
    Stores the latest authoritative full text for each open/shared file.

    The key is the relative file path inside the workspace, and the value is
    the latest known text. Other components, such as the AI agent, can register
    _on_change to know when cached workspace context should be invalidated.
    """

    def __init__(self):
        # Maps relative file path -> full text content.
        self._texts: Dict[str, str] = {}
        # Optional callback(rel, text). The AI agent uses this to invalidate
        # or pre-warm its workspace-context cache after file changes.
        self._on_change = None

    def get(self, rel: str) -> str:
        """Return the stored text for a file, or an empty string if unknown."""
        return self._texts.get(rel, "")

    def set(self, rel: str, text: str):
        """
        Update the stored text after a local edit.

        The optional callback is protected with try/except so a failing observer
        cannot crash the editor while the user is typing.
        """
        self._texts[rel] = text
        if self._on_change:
            try:
                self._on_change(rel, text)
            except Exception:
                pass

    def reset(self, rel: str, text: str):
        """
        Replace stored text with a full file received from another source.

        This is used when a file is loaded, seeded, or resynchronized from a
        peer/server rather than edited locally.
        """
        self._texts[rel] = text
        if self._on_change:
            try:
                self._on_change(rel, text)
            except Exception:
                pass
