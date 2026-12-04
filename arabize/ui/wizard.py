"""First-run wizard (requirements 12): checks the PC, picks a performance mode, and downloads the models the user
agrees to — with their size shown first. Every step can be skipped; nothing is downloaded without a click."""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from . import theme
from .pages import ModelBox
from .widgets import Chips, hint

PRESETS = [("light", "خفيف"), ("balanced", "متوازن"), ("high", "أداء عالٍ")]


def suggest_preset(rows: list[dict]) -> str:
    """From the checks: a card with CUDA -> high; 16 GB RAM or more -> balanced; otherwise light."""
    by = {r["id"]: r for r in rows}
    if "CUDA متاح" in by.get("gpu", {}).get("detail", ""):
        return "high"
    try:
        ram = float(by.get("ram", {}).get("detail", "0").split(" GB")[0])
    except ValueError:
        ram = 0.0
    return "balanced" if ram >= 12 else "light"


class FirstRunWizard(QDialog):
    checked = Signal(list)
    recommended = Signal(str, str)

    def __init__(self, ctrl, parent=None):
        super().__init__(parent)
        self.ctrl = ctrl
        self.setWindowTitle("إعداد عرب لعبتك"); self.setObjectName("Wizard")
        self.setLayoutDirection(Qt.RightToLeft)
        self.setMinimumSize(720, 520)
        v = QVBoxLayout(self); v.setContentsMargins(24, 20, 24, 20); v.setSpacing(12)
        self.stack = QStackedWidget(); v.addWidget(self.stack, 1)

        # 1. welcome
        w1 = self._page("مرحباً بك في عرب لعبتك",
                        "يترجم نصوص الألعاب وكلامها إلى العربية على جهازك. الترجمة المحلية مجانية وتعمل بدون إنترنت "
                        "بعد تنزيل نموذج الترجمة مرة واحدة.<br><br>"
                        "• لا يُسجَّل صوت الجهاز ولا يُحفظ، ولا يُرسل الصوت إلى أي خدمة.<br>"
                        "• المحركات السحابية (Microsoft/Google Cloud/Amazon/LibreTranslate) اختيارية وبمفتاحك فقط.<br>"
                        "• الدبلجة الصوتية متوقفة حتى تختارها.")
        self.stack.addWidget(w1)

        # 2. checks
        w2, l2 = self._page_l("فحص جهازك", "يستغرق ثوانٍ.")
        self.check_lbl = QLabel("جارٍ الفحص…"); self.check_lbl.setWordWrap(True); self.check_lbl.setTextFormat(Qt.RichText)
        l2.addWidget(self.check_lbl); l2.addStretch(1)
        self.stack.addWidget(w2)

        # 3. performance
        w3, l3 = self._page_l("وضع الأداء", "يمكن تغييره لاحقاً من «الشاشة والمنطقة».")
        self.preset = Chips(PRESETS); l3.addWidget(self.preset)
        self.preset_note = hint(""); l3.addWidget(self.preset_note)
        l3.addWidget(hint("خفيف: أقل استهلاك، نموذج كلام base. متوازن: نموذج كلام small. "
                          "أداء عالٍ: نموذج كلام Large-v3-Turbo ويُفضَّل كرت NVIDIA."))
        l3.addStretch(1)
        self.stack.addWidget(w3)

        # 4. models
        w4, l4 = self._page_l("النماذج", "نموذج الترجمة مطلوب للترجمة المحلية. نموذج الكلام مطلوب فقط لترجمة كلام اللعبة. "
                                         "يُعرض الحجم قبل التنزيل، ويُستكمل التنزيل إن انقطع.")
        e = ctrl.settings
        self.mt_box = ModelBox(["m2m100-418m", "opus-en-ar"], lambda: e.data["engines"].get("local_model", "m2m100-418m"),
                               lambda m: (e.set("engines.local_model", m), e.set("engines.local_model_chosen", True)))
        l4.addWidget(QLabel("<b>الترجمة</b>")); l4.addWidget(self.mt_box)
        self.asr_box = ModelBox(["whisper-base", "whisper-small", "whisper-large-v3-turbo"], self._asr_default,
                                lambda m: e.set("audio.model", m))
        l4.addWidget(QLabel("<b>تحويل الكلام إلى نص (اختياري)</b>")); l4.addWidget(self.asr_box)
        l4.addStretch(1)
        self.stack.addWidget(w4)

        # 5. done
        self.stack.addWidget(self._page("انتهى الإعداد", "ابدأ الترجمة من صفحة «التشغيل» أو بالاختصار Ctrl+Shift+T. "
                                                       "تجد فحص الجهاز في أي وقت في صفحة «التشخيص والتحديث»."))

        h = QHBoxLayout()
        self.skip = QPushButton("تخطي الإعداد"); self.skip.clicked.connect(self._finish)
        self.back = QPushButton("السابق"); self.back.clicked.connect(lambda: self._go(-1))
        self.next = QPushButton("التالي"); self.next.setObjectName("Primary"); self.next.clicked.connect(lambda: self._go(1))
        h.addWidget(self.skip); h.addStretch(1); h.addWidget(self.back); h.addWidget(self.next)
        v.addLayout(h)
        self.preset.changed.connect(self._preset)
        self.checked.connect(self._checked)
        self.recommended.connect(self._recommended)
        self.rec_note = hint(""); l4.insertWidget(2, self.rec_note)
        self._rows: list[dict] = []
        self._update_buttons()
        threading.Thread(target=self._run_checks, daemon=True, name="first-run-checks").start()
        threading.Thread(target=self._run_rec, daemon=True, name="first-run-recommended").start()

    # ---------- building
    def _page(self, head, body) -> QWidget:
        w, l = self._page_l(head, "")
        lab = QLabel(body); lab.setWordWrap(True); lab.setTextFormat(Qt.RichText)
        l.addWidget(lab); l.addStretch(1)
        return w

    def _page_l(self, head, sub):
        w = QWidget(); l = QVBoxLayout(w); l.setSpacing(10)
        t = QLabel(head); t.setFont(theme.display_font(22)); l.addWidget(t)
        if sub:
            l.addWidget(hint(sub))
        return w, l

    def _asr_default(self) -> str:
        from .. import models
        a = self.ctrl.settings.data.get("audio", {}).get("model")
        return a or models.DEFAULT_ASR.get(self.ctrl.settings.data.get("performance", {}).get("preset", "balanced"))

    # ---------- steps
    def _run_checks(self):
        from .. import diagnostics
        try:
            rows = diagnostics.run_all(self.ctrl.settings, slow=False)
        except Exception as e:
            rows = [{"id": "x", "name": "الفحص", "state": "fail", "detail": str(e)}]
        self.checked.emit(rows)

    def _run_rec(self):
        """The translation model that won the measured comparison published with the models (if it can be read)."""
        from .. import models
        mid, bench = models.recommended_mt()
        if bench:
            b = bench.get(mid, {})
            self.recommended.emit(mid, f"المقترح حسب المقارنة المقاسة: {models.CATALOG[mid]['name']} "
                                       f"(اجتاز {b.get('passed')}/{b.get('of')} من الفحوص، {b.get('median_ms')} ms للسطر)")

    def _recommended(self, mid, text):
        if not self.ctrl.settings.data.get("engines", {}).get("local_model_chosen"):
            self.ctrl.settings.set("engines.local_model", mid)
            self.mt_box.refresh()
        self.rec_note.setText(text)

    def _checked(self, rows):
        self._rows = rows
        icon = {"ok": "✓", "warn": "!", "fail": "✗", "skip": "–"}
        col = {"ok": theme.OK, "warn": theme.WARN, "fail": theme.WARN, "skip": theme.MUTED}
        self.check_lbl.setText("<br>".join(
            f"<span style='color:{col.get(r['state'], theme.MUTED)}'>{icon.get(r['state'], '')}</span> "
            f"<b>{r['name']}</b>: {r['detail']}" for r in rows))
        sug = suggest_preset(rows)
        self.preset.set(self.ctrl.settings.data.get("performance", {}).get("preset") or sug)
        self.preset_note.setText(f"المقترح لجهازك: {dict(PRESETS)[sug]}")

    def _preset(self, k):
        self.ctrl.settings.set("performance.preset", k)
        self.asr_box.refresh()

    def _go(self, d):
        i = self.stack.currentIndex() + d
        if i >= self.stack.count():
            self._finish(); return
        self.stack.setCurrentIndex(max(0, i))
        self._update_buttons()

    def _update_buttons(self):
        i = self.stack.currentIndex()
        self.back.setEnabled(i > 0)
        self.next.setText("إنهاء" if i == self.stack.count() - 1 else "التالي")

    def _finish(self):
        self.ctrl.settings.set("wizard_done", True)
        self.accept()
