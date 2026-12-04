"""Pages added in 2.0: speech & dubbing, models, diagnostics & updates."""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QLabel, QMessageBox, QPushButton, QTableWidget,
                               QTableWidgetItem, QHeaderView, QVBoxLayout)

from ..config import LANGUAGES
from . import icons, theme
from .pages import ModelBox, Page
from .widgets import Chips, ValueSlider, card, hint, row, title

STATE_COLOR = {"ok": theme.OK, "error": theme.WARN, "fail": theme.WARN, "warn": theme.WARN, "off": theme.MUTED,
               "skip": theme.MUTED, "ready": theme.OK, "playing": theme.GOLD2, "generating": theme.GOLD2,
               "dropped": theme.MUTED}
STAGE_NAMES = {"asr": "تحويل الكلام إلى نص", "translate": "الترجمة", "tts": "توليد الصوت العربي (الدبلجة)"}


# ======================================================================= speech & dubbing
class SpeechPage(Page):
    title_text = "الكلام والدبلجة"

    def __init__(self, ctrl):
        super().__init__(ctrl)
        a = ctrl.settings.data.get("audio", {})

        c, l = card(True); l.addWidget(title("ترجمة كلام اللعبة", "chat"))
        l.addWidget(hint("يسمع صوت الجهاز نفسه (بدون ميكروفون)، ويكتب الكلام على جهازك بنموذج Whisper، ثم يترجمه. "
                         "لا يُسجَّل الصوت ولا يُحفظ، ولا يُرسل الصوت إلى أي خدمة. يعمل مستقلاً عن ترجمة نصوص الشاشة: "
                         "إن تعطل أحدهما يستمر الآخر."))
        h = QHBoxLayout()
        self.listen = QPushButton(icons.icon("play", "#1A1204"), "  ابدأ الاستماع"); self.listen.setObjectName("Primary")
        self.listen.clicked.connect(lambda: ctrl.set_audio_on(ctrl.audio is None))
        h.addWidget(self.listen); h.addStretch(1)
        l.addLayout(h)
        self.out = Chips([("subtitles", "ترجمة نصية فقط"), ("dubbing", "دبلجة صوتية فقط"), ("both", "الاثنان معاً")])
        self.out.changed.connect(ctrl.set_speech_output)
        l.addWidget(QLabel("طريقة الإخراج — تتغير فوراً أثناء العمل")); l.addWidget(self.out)
        self.lang = QComboBox()
        for code, name in LANGUAGES:
            if code in ("auto", "en", "fr", "de", "es", "tr", "ru", "ja", "ko", "zh-CN"):
                self.lang.addItem(name, code)
        self.lang.currentIndexChanged.connect(lambda _: self._set("lang", self.lang.currentData(), restart=True))
        l.addWidget(row("لغة الكلام", self.lang, "«تلقائي» يتبع لغة اللعبة المختارة في «المحركات واللغة»"))
        self.dev = QComboBox()
        for k, t in (("auto", "تلقائي — كرت NVIDIA إن وُجد"), ("gpu", "كرت الشاشة فقط"), ("cpu", "المعالج فقط")):
            self.dev.addItem(t, k)
        self.dev.currentIndexChanged.connect(lambda _: self._set("device", self.dev.currentData(), restart=True))
        l.addWidget(row("المعالجة", self.dev))
        self.model_box = ModelBox(["whisper-base", "whisper-small", "whisper-large-v3-turbo"],
                                  lambda: self._asr_model(), lambda m: self._set("model", m, restart=True))
        l.addWidget(self.model_box)
        self.v.addWidget(c)

        cs, ls = card(); ls.addWidget(title("الحالة — كل مرحلة على حدة", "info"))
        self.stage_lbl = {}
        for k, name in STAGE_NAMES.items():
            lab = QLabel(); lab.setWordWrap(True); lab.setTextFormat(Qt.RichText)
            self.stage_lbl[k] = lab
            ls.addWidget(lab)
        self.timing = hint(""); ls.addWidget(self.timing)
        self.v.addWidget(cs)

        cd, ld = card(); ld.addWidget(title("الدبلجة العربية", "chat", "violet"))
        ld.addWidget(hint("متوقفة افتراضياً. عند اختيارها تُقرأ الترجمة بصوت عربي من أصوات ويندوز. "
                          "الصوت مولَّد آلياً وليس صوت ممثلي اللعبة. لا يغيّر البرنامج مستوى صوت اللعبة نفسها."))
        self.voice = QComboBox(); self.voice.currentIndexChanged.connect(self._voice)
        ld.addWidget(row("الصوت", self.voice))
        self.voice_note = hint(""); ld.addWidget(self.voice_note)
        self.outdev = QComboBox(); self.outdev.currentIndexChanged.connect(self._outdev)
        ld.addWidget(row("جهاز إخراج الدبلجة", self.outdev, "مثلاً سماعة الرأس، أو نفس سماعات اللعبة"))
        d = ctrl.settings.data.get("dubbing", {})
        self.vol = ValueSlider(0, 100, 5, "%", d.get("volume", 85)); self.vol.valueChanged.connect(lambda v: self._dub("volume", int(v)))
        self.rate = ValueSlider(0.6, 1.6, 0.05, "×", d.get("rate", 1.0), 2); self.rate.valueChanged.connect(lambda v: self._dub("rate", round(v, 2), True))
        self.delay = ValueSlider(0, 2000, 50, " ms", d.get("delay_ms", 0)); self.delay.valueChanged.connect(lambda v: self._dub("delay_ms", int(v)))
        self.maxage = ValueSlider(2, 15, 0.5, " ث", d.get("max_age_s", 6.0), 1); self.maxage.valueChanged.connect(lambda v: self._dub("max_age_s", float(v)))
        ld.addWidget(row("مستوى صوت الدبلجة", self.vol))
        ld.addWidget(row("سرعة الكلام", self.rate))
        ld.addWidget(row("تأخير الدبلجة", self.delay, "يؤخر بدء المقطع بعد نهاية الجملة الأصلية"))
        ld.addWidget(row("أقصى عمر للمقطع", self.maxage, "المقطع الأقدم من هذا لا يُشغَّل (المشهد تغيّر)، والأحدث له الأولوية"))
        self.try_btn = QPushButton(icons.icon("play", theme.GOLD2), "  جرّب الصوت")
        self.try_btn.clicked.connect(self._try_voice)
        ld.addWidget(self.try_btn, 0, Qt.AlignRight)
        self.v.addWidget(cd)
        self.v.addStretch(1)

        self._voices_loaded = False
        ctrl.speech_stage.connect(lambda *_: self._stages())
        ctrl.speech_changed.connect(lambda _on: self.refresh())
        self.tick = QTimer(self, interval=1000); self.tick.timeout.connect(self._timing)
        self.refresh()

    # ---------- helpers
    def _asr_model(self):
        from ..audio import asr_model
        return asr_model(self.ctrl.settings)

    def _set(self, key, val, restart=False):
        self.ctrl.settings.set(f"audio.{key}", val)
        if restart and self.ctrl.audio is not None:
            self.ctrl.stop_audio(); self.ctrl.start_audio()

    def _dub(self, key, val, recreate=False):
        self.ctrl.settings.set(f"dubbing.{key}", val)
        if recreate and self.ctrl.dubber is not None:
            self.ctrl.restart_dubber()

    def _voice(self, _):
        v = self.voice.currentData()
        if v is not None:
            self._dub("voice", v, True)

    def _outdev(self, _):
        v = self.outdev.currentData()
        if v is not None:
            self._dub("out_device", v, True)

    def _load_devices(self):
        from .. import tts
        d = self.ctrl.settings.data.get("dubbing", {})
        for w in (self.voice, self.outdev):
            w.blockSignals(True); w.clear()
        voices = tts.windows_voices("ar")
        for v in voices:
            self.voice.addItem(f"{v['name']} ({v['lang']})", v["id"])
        if not voices:
            self.voice.addItem("لا يوجد صوت عربي", "")
            self.voice_note.setText(tts.NO_ARABIC_VOICE if tts.sys.platform == "win32"
                                    else "أصوات ويندوز متاحة عند تشغيل البرنامج على ويندوز.")
        else:
            self.voice_note.setText("")
        self.voice.setCurrentIndex(max(0, self.voice.findData(d.get("voice", ""))))
        self.outdev.addItem("مخرج الصوت الافتراضي", "")
        for o in tts.output_devices():
            self.outdev.addItem(o["name"], o["name"])
        self.outdev.setCurrentIndex(max(0, self.outdev.findData(d.get("out_device", ""))))
        for w in (self.voice, self.outdev):
            w.blockSignals(False)
        self.try_btn.setEnabled(bool(voices))
        self._voices_loaded = True

    def refresh(self):
        a = self.ctrl.settings.data.get("audio", {})
        on = self.ctrl.audio is not None
        self.listen.setText("  أوقف الاستماع" if on else "  ابدأ الاستماع")
        self.listen.setIcon(icons.icon("pause" if on else "play", "#1A1204"))
        self.out.set(self.ctrl.speech_output())
        for w, k, dflt in ((self.lang, "lang", "auto"), (self.dev, "device", "auto")):
            w.blockSignals(True); w.setCurrentIndex(max(0, w.findData(a.get(k, dflt)))); w.blockSignals(False)
        self.model_box.refresh()
        if not self._voices_loaded:
            self._load_devices()
        self._stages()
        self.tick.start() if on else self.tick.stop()

    def _stages(self):
        for k, lab in self.stage_lbl.items():
            st, msg = self.ctrl.stages.get(k, ("off", "متوقف"))
            if k == "tts" and self.ctrl.speech_output() == "subtitles" and st == "off":
                msg = "غير مستخدمة (الإخراج نصي فقط) — لا يُحمَّل محرك الصوت"
            c = STATE_COLOR.get(st, theme.MUTED)
            lab.setText(f"<b>{STAGE_NAMES[k]}:</b> <span style='color:{c}'>{msg}</span>")

    def _timing(self):
        a = self.ctrl.audio
        if a is None:
            return
        s = a.stats
        txt = f"آخر جملة: تحويل الكلام {round(s['asr_ms'])} ms — الترجمة {round(s['tr_ms'])} ms"
        d = self.ctrl.dubber
        if d is not None:
            txt += (f" — توليد الصوت {round(d.stats['tts_ms'])} ms — من نهاية الجملة حتى نهاية الدبلجة "
                    f"{round(d.stats['last_total_ms'])} ms — شُغّل {d.stats['played']}، تُجوهل {d.stats['dropped']}")
        self.timing.setText(txt)

    def _try_voice(self):
        from .. import tts
        d = self.ctrl.settings.data.get("dubbing", {})
        self.try_btn.setEnabled(False)

        def run():
            try:
                v = tts.WindowsVoice(d.get("voice", ""), float(d.get("rate", 1.0)))
                pcm, rate = v.synth("مرحباً، هذا صوت الدبلجة العربية في عرب لعبتك.")
                out = tts.SoundOut(d.get("out_device", ""))
                try:
                    out.play(pcm * (int(d.get("volume", 85)) / 100), rate, threading.Event())
                finally:
                    out.close()
                self.ctrl.speech_stage.emit("tts", "ready", f"تجربة الصوت نجحت ({v.name})")
            except Exception as e:
                self.ctrl.speech_stage.emit("tts", "error", f"تجربة الصوت فشلت: {e}")
            finally:
                QTimer.singleShot(0, lambda: self.try_btn.setEnabled(True))
        threading.Thread(target=run, daemon=True, name="voice-test").start()


# ======================================================================= models
class ModelsPage(Page):
    title_text = "النماذج"

    def __init__(self, ctrl):
        super().__init__(ctrl)
        from .. import models
        self.models = models
        c, l = card(True); l.addWidget(title("النماذج على جهازك", "download"))
        l.addWidget(hint("كل نموذج يُنزَّل مرة واحدة بعد موافقتك على حجمه، ويُستكمل التنزيل إن انقطع، ويُتحقق من بصمته "
                         "(SHA-256) قبل استخدامه. بعدها يعمل بدون إنترنت. الحالات: غير منزَّل ← يُنزَّل ← يُتحقق ← جاهز، أو فشل مع السبب."))
        self.rec = hint(""); l.addWidget(self.rec)
        self.v.addWidget(c)
        self.boxes = []
        for task, name in (("mt", "الترجمة"), ("asr", "تحويل الكلام إلى نص")):
            cc, ll = card(); ll.addWidget(title(f"نماذج {name}", "spark"))
            for mid, info in models.CATALOG.items():
                if info["task"] != task:
                    continue
                lab = QLabel(f"<b>{info['name']}</b> — الترخيص {info['license']} — "
                             f"<a href='{info['source']}' style='color:{theme.GOLD2}'>المصدر</a>")
                lab.setOpenExternalLinks(True); lab.setTextFormat(Qt.RichText)
                ll.addWidget(lab)
                box = ModelBox([mid], lambda m=mid: m, lambda _m: None, lambda _m: self._ready())
                box.pick.hide()
                ll.addWidget(box)
                self.boxes.append(box)
            self.v.addWidget(cc)
        self.total = hint(""); self.v.addWidget(self.total)
        self.v.addStretch(1)
        self.refresh()
        threading.Thread(target=self._load_rec, daemon=True).start()

    def _load_rec(self):
        mid, bench = self.models.recommended_mt()
        if bench:
            parts = [f"{k}: اجتاز {v['passed']}/{v['of']}، {v['median_ms']} ms للسطر" for k, v in bench.items()]
            txt = f"الموصى به للترجمة حسب المقارنة المقاسة: <b>{mid}</b> ({' — '.join(parts)})"
        else:
            txt = "نتيجة المقارنة المقاسة بين نموذجي الترجمة تظهر هنا بعد الاتصال بالإنترنت."
        QTimer.singleShot(0, lambda: self.rec.setText(txt))

    def _ready(self):
        self.refresh()
        self.ctrl.restart_if_running()

    def refresh(self):
        for b in self.boxes:
            b.refresh()
        tot = sum(self.models.size_on_disk(m) for m in self.models.CATALOG)
        self.total.setText(f"المساحة المستخدمة للنماذج: {tot / 1e6:.0f} م.ب — في: {self.models.models_dir()}")


# ======================================================================= diagnostics & updates
class DiagnosticsPage(Page):
    title_text = "التشخيص والتحديث"
    checked = Signal(list)
    upd = Signal(dict)

    def __init__(self, ctrl):
        super().__init__(ctrl)
        c, l = card(True); l.addWidget(title("فحص الجهاز والبرنامج", "info"))
        l.addWidget(hint("يفحص النظام والذاكرة وكرت الشاشة والمساحة والإنترنت والنماذج وقراءة الشاشة والصوت والدبلجة والواقع الافتراضي. "
                         "«غير متاح» يعني أن الفحص لا ينطبق على هذا الجهاز، وليس أنه نجح."))
        b = QPushButton(icons.icon("check", "#1A1204"), "  افحص الآن"); b.setObjectName("Primary"); b.clicked.connect(self._run)
        self.run_btn = b
        l.addWidget(b, 0, Qt.AlignRight)
        self.table = QTableWidget(0, 3); self.table.setHorizontalHeaderLabels(["الفحص", "النتيجة", "التفاصيل"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setWordWrap(True)
        self.table.verticalHeader().hide(); self.table.setMinimumHeight(300)
        l.addWidget(self.table)
        self.v.addWidget(c)

        cm, lm = card(); lm.addWidget(title("الذاكرة والنماذج المحمَّلة", "cpu"))
        self.mem = QLabel("—"); self.mem.setWordWrap(True); lm.addWidget(self.mem)
        self.idle = QComboBox()
        for k, t in ((0, "أبداً"), (5, "بعد 5 دقائق"), (10, "بعد 10 دقائق"), (30, "بعد 30 دقيقة")):
            self.idle.addItem(t, k)
        self.idle.currentIndexChanged.connect(
            lambda _: ctrl.settings.set("performance.unload_idle_min", self.idle.currentData()))
        lm.addWidget(row("تفريغ نموذج الترجمة من الذاكرة عند عدم الاستخدام", self.idle))
        ub = QPushButton("فرّغ النماذج الآن"); ub.clicked.connect(self._unload)
        lm.addWidget(ub, 0, Qt.AlignRight)
        self.v.addWidget(cm)

        cc, lc = card(); lc.addWidget(title("البيانات والسجل", "hist"))
        lc.addWidget(hint("السجل لا يحتوي مفاتيح API (تُخفى تلقائياً) ولا صوراً ولا صوتاً."))
        hb = QHBoxLayout()
        for text, fn in (("مسح ذاكرة الترجمة", self._clear_cache), ("مسح السجل", self._clear_logs),
                         ("حذف التنزيلات غير المكتملة", self._clear_dl)):
            bb = QPushButton(text); bb.clicked.connect(fn); hb.addWidget(bb)
        hb.addStretch(1)
        lc.addLayout(hb)
        hb2 = QHBoxLayout()
        cp = QPushButton(icons.icon("save", theme.GOLD2), "  نسخ تقرير التشخيص"); cp.clicked.connect(self._copy)
        op = QPushButton("فتح مجلد السجل"); op.clicked.connect(self._open_logs)
        hb2.addWidget(cp); hb2.addWidget(op); hb2.addStretch(1)
        lc.addLayout(hb2)
        self.data_note = hint(""); lc.addWidget(self.data_note)
        self.v.addWidget(cc)

        cu, lu = card(); lu.addWidget(title("التحديثات", "download"))
        lu.addWidget(hint("التحديث موقَّع رقمياً، ويُتحقق من توقيعه وبصمته قبل التثبيت، ويُفحص الإصدار الجديد بعد تثبيته؛ "
                          "إن فشل الفحص يعود الإصدار السابق تلقائياً. لا يُثبَّت شيء بدون موافقتك."))
        hu = QHBoxLayout()
        self.chk = QPushButton("ابحث عن تحديث"); self.chk.clicked.connect(self._check)
        self.inst = QPushButton(icons.icon("download", "#1A1204"), "  نزّل وثبّت"); self.inst.setObjectName("Primary")
        self.inst.clicked.connect(self._install); self.inst.hide()
        self.back = QPushButton("الرجوع للإصدار السابق"); self.back.clicked.connect(self._rollback)
        hu.addWidget(self.chk); hu.addWidget(self.inst); hu.addWidget(self.back); hu.addStretch(1)
        lu.addLayout(hu)
        self.upd_lbl = QLabel(""); self.upd_lbl.setWordWrap(True); self.upd_lbl.setTextFormat(Qt.RichText)
        self.upd_lbl.setOpenExternalLinks(True)
        lu.addWidget(self.upd_lbl)
        self.v.addWidget(cu)
        self.v.addStretch(1)

        self._info = None
        self.checked.connect(self._show_rows)
        self.upd.connect(self._show_upd)
        self.timer = QTimer(self, interval=2000); self.timer.timeout.connect(self._mem)
        self.refresh()

    def refresh(self):
        self.idle.blockSignals(True)
        self.idle.setCurrentIndex(max(0, self.idle.findData(int(self.ctrl.settings.data.get("performance", {}).get("unload_idle_min", 10)))))
        self.idle.blockSignals(False)
        from .. import updater
        tgt = updater.install_dir()
        self.back.setVisible(bool(tgt and updater.previous_dir(tgt).is_dir()))
        last = updater.last_result()
        if last:
            self.upd_lbl.setText(last.get("message", ""))
        self._mem()
        self.timer.start()

    # ---------- checks
    def _run(self):
        self.run_btn.setEnabled(False)
        self.table.setRowCount(0)

        def go():
            from .. import diagnostics
            try:
                rows = diagnostics.run_all(self.ctrl.settings)
            except Exception as e:
                rows = [{"id": "x", "name": "الفحص", "state": "fail", "detail": str(e)}]
            self.checked.emit(rows)
        threading.Thread(target=go, daemon=True, name="diagnostics").start()

    def _show_rows(self, rows):
        self.run_btn.setEnabled(True)
        self._rows = rows
        names = {"ok": "سليم", "warn": "تنبيه", "fail": "يحتاج إصلاح", "skip": "غير متاح"}
        self.table.setRowCount(len(rows))
        self.table.setMinimumHeight(min(520, 40 + 34 * len(rows)))
        for i, r in enumerate(rows):
            self.table.setItem(i, 0, QTableWidgetItem(r["name"]))
            it = QTableWidgetItem(names.get(r["state"], r["state"]))
            it.setForeground(QColor(STATE_COLOR.get(r["state"], theme.MUTED)))
            self.table.setItem(i, 1, it)
            self.table.setItem(i, 2, QTableWidgetItem(r["detail"]))

    # ---------- memory
    def _mem(self):
        if not self.isVisible():
            return
        from .. import diagnostics
        u = diagnostics.usage()
        parts = [f"ذاكرة البرنامج: {u['ram_mb']} م.ب" if u["ram_mb"] is not None else "ذاكرة البرنامج: غير معروفة"]
        if u["vram_mb"] is not None:
            parts.append(f"ذاكرة كرت الشاشة: {u['vram_mb']} م.ب")
        parts.append("النماذج المحمَّلة: " + ("، ".join(u["models"]) if u["models"] else "لا شيء"))
        if self.ctrl.audio is not None:
            parts.append("الاستماع للصوت يعمل")
        if self.ctrl.dubber is not None:
            parts.append("الدبلجة تعمل")
        self.mem.setText(" — ".join(parts))

    def _unload(self):
        from .. import local_mt
        local_mt.unload()
        self._mem()

    # ---------- data
    def _confirm(self, text) -> bool:
        return QMessageBox.question(self, "تأكيد", text) == QMessageBox.Yes

    def _clear_cache(self):
        if self._confirm("مسح كل الترجمات المحفوظة؟ ستُترجم النصوص من جديد عند ظهورها."):
            from .. import diagnostics
            n = diagnostics.clear_translation_cache(self.ctrl.store)
            self.data_note.setText(f"مُسحت {n} ترجمة محفوظة.")

    def _clear_logs(self):
        if self._confirm("مسح ملفات السجل؟"):
            from .. import diagnostics
            diagnostics.clear_logs()
            self.data_note.setText("مُسح السجل.")

    def _clear_dl(self):
        from .. import diagnostics
        n = diagnostics.clear_downloads()
        self.data_note.setText(f"حُذف {n} ملف/مجلد مؤقت.")

    def _copy(self):
        from .. import diagnostics
        QGuiApplication.clipboard().setText(diagnostics.report(self.ctrl.settings, getattr(self, "_rows", None)))
        self.data_note.setText("نُسخ التقرير — بدون مفاتيح ولا نصوص مترجمة.")

    def _open_logs(self):
        from ..logs import log_dir
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir())))

    # ---------- updates
    def _check(self):
        self.chk.setEnabled(False); self.upd_lbl.setText("جارٍ البحث…")

        def go():
            from .. import updater
            self.upd.emit(updater.check())
        threading.Thread(target=go, daemon=True, name="update-check").start()

    def _show_upd(self, info):
        self.chk.setEnabled(True)
        self._info = info if info.get("state") == "available" else None
        msg = info.get("message", "")
        if info.get("state") == "not_configured":
            msg += f" — <a href='{info['url']}' style='color:{theme.GOLD2}'>صفحة الإصدارات</a>"
        if info.get("state") == "available":
            msg += f" ({int(info['size']) / 1e6:.0f} م.ب)"
        self.upd_lbl.setText(msg)
        from .. import updater
        self.inst.setVisible(self._info is not None and updater.install_dir() is not None)

    def _install(self):
        from .. import updater
        info = self._info
        if not info or not self._confirm(f"تنزيل الإصدار {info['version']} وتثبيته؟ سيُغلق البرنامج ويعاد فتحه."):
            return
        self.inst.setEnabled(False)

        def go():
            try:
                z = updater.download(info, progress=lambda d, t: self.upd.emit(
                    {"state": "progress", "message": f"يُنزَّل… {d / 1e6:.0f} من {t / 1e6:.0f} م.ب"}))
                staging = updater.unpack(z)
                updater.launch_apply(staging)
                QTimer.singleShot(0, self.ctrl.quit)
            except Exception as e:
                self.upd.emit({"state": "error", "message": f"لم يُثبَّت التحديث: {e}"})
            finally:
                QTimer.singleShot(0, lambda: self.inst.setEnabled(True))
        threading.Thread(target=go, daemon=True, name="update").start()

    def _rollback(self):
        from .. import updater
        tgt = updater.install_dir()
        if not tgt or not self._confirm("الرجوع للإصدار السابق؟ سيُغلق البرنامج ويُفتح الإصدار السابق بعد فحصه."):
            return
        try:
            staging = updater.prepare_rollback(tgt)
            updater.launch_apply(staging)
            self.ctrl.quit()
        except Exception as e:
            self.upd_lbl.setText(f"تعذّر الرجوع: {e}")
