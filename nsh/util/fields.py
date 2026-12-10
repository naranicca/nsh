"""A one-line text field with a cursor, for the dialogs that lay out several
inputs on one screen (bulk rename, network connect). ``fragments`` renders it
exactly ``width`` cells wide, scrolled so the cursor stays visible, measuring in
terminal cells so CJK text lines up."""
from .width import char_width, cut_to_width, pad_to_width, text_width


class TextField:
    """One line of editable text with a cursor (cell-width aware rendering)."""

    def __init__(self, text="", allowed=None, placeholder="", mask=""):
        self.allowed = allowed
        self.mask = mask  # a character to show instead of the text (passwords)
        self.placeholder = placeholder
        self.text = text
        self.pos = len(text)

    def set(self, text):
        self.text = text
        self.pos = len(text)

    def insert(self, text):
        text = "".join(c for c in text if c.isprintable())
        if self.allowed is not None:
            text = "".join(c for c in text if c in self.allowed)
        if not text:
            return False
        self.text = self.text[:self.pos] + text + self.text[self.pos:]
        self.pos += len(text)
        return True

    def backspace(self):
        if self.pos == 0:
            return False
        self.text = self.text[:self.pos - 1] + self.text[self.pos:]
        self.pos -= 1
        return True

    def delete(self):
        if self.pos >= len(self.text):
            return False
        self.text = self.text[:self.pos] + self.text[self.pos + 1:]
        return True

    def kill_before(self):
        if self.pos == 0:
            return False
        self.text = self.text[self.pos:]
        self.pos = 0
        return True

    def move(self, delta):
        self.pos = max(0, min(len(self.text), self.pos + delta))

    def fragments(self, width, focused):
        style = "class:dialog.input"
        if not focused:
            if not self.text and self.placeholder:
                return [("class:dialog.input.placeholder",
                         pad_to_width(self.placeholder, width))]
            shown = self.mask * len(self.text) if self.mask else self.text
            return [(style, pad_to_width(shown, width))]
        text, pos = self.text, self.pos
        if self.mask:
            text = self.mask * len(text)
        at = text[pos] if pos < len(text) else " "
        cw = char_width(at) or 1
        start = 0  # scroll so the cursor cell stays visible
        while start < pos and text_width(text[start:pos]) + cw > width:
            start += 1
        before = text[start:pos]
        before_w = text_width(before)
        after = cut_to_width(text[pos + 1:], max(0, width - before_w - cw))
        pad = " " * max(0, width - before_w - cw - text_width(after))
        return [(style, before), (style + " reverse", at), (style, after + pad)]
