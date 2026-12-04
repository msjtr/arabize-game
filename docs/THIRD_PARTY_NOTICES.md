# إشعارات الأطراف الثالثة — عرب لعبتك 2.0.0 | Third-party notices

كل مكوّن خارجي يستخدمه البرنامج أو الموقع: الاسم، الإصدار، المصدر، الترخيص، ما يلزم ذكره، وهل عُدّل.
الإصدارات المذكورة هي التي اختُبر بها هذا الإصدار في بيئة التطوير؛ ملف `requirements.txt` يحدد المدى المسموح،
والبناء الفعلي على GitHub Actions يسجّل الإصدارات المثبتة في سجل البناء.

## 1. مكتبات مضمّنة في ملف EXE

| المكوّن | الإصدار المختبر | المصدر | الترخيص | ملاحظات / تعديل |
|---|---|---|---|---|
| Python | 3.12 (البناء) | python.org | PSF License | بدون تعديل |
| PySide6 / Qt 6 | 6.9.3 | qt.io/qt-for-python | LGPL-3.0 | مرتبطة ديناميكياً (ملفات DLL منفصلة داخل مجلد البرنامج)، بدون تعديل؛ يمكن استبدالها |
| CTranslate2 | 4.9.1 | github.com/OpenNMT/CTranslate2 | MIT | بدون تعديل |
| SentencePiece | 0.2.3 | github.com/google/sentencepiece | Apache-2.0 | بدون تعديل |
| faster-whisper (يتضمن نموذج Silero VAD) | 1.2.1 | github.com/SYSTRAN/faster-whisper | MIT (Silero VAD: MIT) | بدون تعديل |
| PyAV (يتضمن FFmpeg) | 19.0.2 | github.com/PyAV-Org/PyAV | BSD-3-Clause؛ FFmpeg: LGPL-2.1+ | بدون تعديل؛ FFmpeg مرتبط ديناميكياً |
| tokenizers | 0.23.3 | github.com/huggingface/tokenizers | Apache-2.0 | بدون تعديل |
| ONNX Runtime (DirectML في بناء ويندوز) | 1.29.0 | github.com/microsoft/onnxruntime | MIT | بدون تعديل |
| RapidOCR (rapidocr_onnxruntime) ونماذجه | 1.2.3 | github.com/RapidAI/RapidOCR | Apache-2.0 | بدون تعديل |
| NumPy | 2.x | numpy.org | BSD-3-Clause | بدون تعديل |
| mss | 10.2.0 | github.com/BoboTiG/python-mss | MIT | بدون تعديل |
| windows-capture | ≥ 2.0.1 | github.com/NiiightmareXD/windows-capture | MIT | بدون تعديل |
| pynput | 1.8.2 | github.com/moses-palmer/pynput | LGPL-3.0 | بدون تعديل؛ وحدة Python منفصلة يمكن استبدالها |
| psutil | 7.2.2 | github.com/giampaolo/psutil | BSD-3-Clause | بدون تعديل |
| PyAudioWPatch (PortAudio) | ≥ 0.2.12 | github.com/s0d3s/PyAudioWPatch | MIT | بدون تعديل |
| pyopenvr / OpenVR | 2.12 | github.com/cmbruns/pyopenvr ، github.com/ValveSoftware/openvr | BSD-3-Clause | بدون تعديل |
| PyWinRT (winrt-*) | ≥ 2.0 | github.com/pywinrt/pywinrt | MIT | بدون تعديل |
| PresentMon (قراءة FPS، اختياري) | آخر إصدار عند البناء | github.com/GameTechDev/PresentMon | MIT | بدون تعديل |

## 2. النماذج (تُنزَّل بعد موافقة المستخدم، لا تُضمَّن في EXE)

| النموذج | المصدر الأصلي | الترخيص | التحويل |
|---|---|---|---|
| M2M100-418M | huggingface.co/facebook/m2m100_418M | MIT | حُوِّل إلى CTranslate2 int8 بأداة `ct2-transformers-converter`؛ الأوزان نفسها |
| Opus-MT en→ar | huggingface.co/Helsinki-NLP/opus-mt-en-ar | CC-BY 4.0 — نسب العمل: Language Technology Research Group, University of Helsinki (Tiedemann & Thottingal, 2020) | حُوِّل إلى CTranslate2 int8 |
| Whisper base / small | huggingface.co/Systran/faster-whisper-base و -small (عن OpenAI Whisper) | MIT | بدون تعديل (بصيغة CTranslate2 كما نشرها Systran) |
| Whisper Large-v3-Turbo | huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo (عن openai/whisper-large-v3-turbo) | MIT | بدون تعديل |

**مستبعد عمداً:** NLLB-200 (ترخيص CC-BY-NC — غير تجاري) ومنه NLLB-200-3.3B الممنوع في المتطلبات؛ `facebook/mms-tts-ara`
(CC-BY-NC-4.0)؛ Piper `ar_JO-kareem` (لم يُعثر على ترخيص صريح للصوت ولا لبيانات تدريبه)؛ XTTS-v2 (شروط الأوزان غير محسومة).
لا يُضاف أي نموذج صوتي قبل التحقق من ترخيص البرنامج والأوزان والصوت وبيانات التدريب وإمكانية التوزيع.

## 3. أصوات الدبلجة

أصوات ويندوز العربية (Windows.Media.SpeechSynthesis) جزء من نظام التشغيل ومرخّصة ضمن ترخيص ويندوز للمستخدم.
البرنامج لا يوزّعها ولا ينسخها؛ يستدعيها فقط إن كانت مثبتة على الجهاز.

## 4. الخطوط (مضمّنة)

Alexandria، Cairo، IBM Plex Sans Arabic، Noto Naskh Arabic، Readex Pro، Tajawal — كلها **SIL Open Font License 1.1**
(النص الكامل في `arabize/assets/fonts/OFL.txt`). بدون تعديل.

## 5. الموقع الإلكتروني

| المكوّن | الإصدار | الترخيص | ملاحظة |
|---|---|---|---|
| Tesseract.js و tesseract.js-core وبيانات eng | 5.1.1 | Apache-2.0 | يُحمَّل من jsDelivr داخل المتصفح |
| Transformers.js | 3.8.1 | Apache-2.0 | لتحويل الكلام في المتصفح |
| Moonshine base (ONNX) | onnx-community/moonshine-base-ONNX | MIT | يُنزَّل داخل متصفح الزائر |
| Whisper tiny/base (ONNX) | onnx-community | MIT | يُنزَّل داخل متصفح الزائر |
| Google Fonts (الخطوط أعلاه) | — | OFL 1.1 | |

## 6. خدمات اختيارية (غير مضمّنة)

Microsoft Translator، Google Cloud Translation، Amazon Translate: خدمات تجارية بشروط مزوّديها، تُستخدم فقط بمفتاح المستخدم.
LibreTranslate (AGPL-3.0): خادم مستقل يستضيفه المستخدم أو صاحب الموقع؛ لا يُضمَّن كوده في البرنامج.
