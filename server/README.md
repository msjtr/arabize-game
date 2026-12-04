# خادم الترجمة للموقع | Website translation server

الموقع لا يحمل أي مفتاح. يرسل النص إلى هذا الخادم، والخادم وحده يعرف المفتاح أو عنوان LibreTranslate.

## الخيار أ — LibreTranslate تستضيفه بنفسك (مفتوح المصدر، بدون مفتاح تجاري)
```bash
# 1) LibreTranslate (AGPL-3.0) — يحمّل نماذج الإنجليزية والعربية فقط
docker run -d --name libretranslate -p 127.0.0.1:5000:5000 \
  -e LT_LOAD_ONLY=en,ar,fr,de,es,tr,ru,ja,ko,zh libretranslate/libretranslate

# 2) هذا الخادم أمامه
ALLOWED_ORIGIN=https://msjtr.github.io BACKEND=libre LIBRE_URL=http://127.0.0.1:5000 \
  python3 server/translate_proxy.py --port 8080
```

## الخيار ب — Microsoft Translator (واجهة رسمية)
```bash
ALLOWED_ORIGIN=https://msjtr.github.io BACKEND=microsoft MS_KEY=... MS_REGION=westeurope \
  python3 server/translate_proxy.py --port 8080
```
ضع المفتاح في متغيرات البيئة على الخادم فقط (أو مدير أسرار المنصة)، لا في المستودع.

## HTTPS ثم ربط الموقع
ضع الخادم خلف وكيل HTTPS (مثل Caddy: `translate.example.com { reverse_proxy 127.0.0.1:8080 }`) وشغّله مع
`TRUST_PROXY=1` حتى يُحسب حد الطلبات لكل زائر لا للوكيل.
ثم في GitHub: Settings ← Secrets and variables ← Actions ← Variables:
- `TRANSLATE_URL` = `https://translate.example.com`
- `TRANSLATE_SERVICE_NAME` (اختياري) = اسم يظهر للزائر
وأعد نشر الموقع. هذا عنوان عام وليس سراً.

## الواجهة
- `GET /health` ← `{"ok": true}`
- `POST /translate` بصيغة LibreTranslate: `{"q", "source", "target", "format": "text"}` ←
  `{"translatedText", "detectedLanguage": {"language"}, "engine"}`
- الحماية: الموقع المسموح فقط (CORS + فحص Origin)، حد 2000 حرف للطلب (`MAX_CHARS`)، 60 طلباً في الدقيقة لكل عنوان
  (`RATE_PER_MIN`)، 429 مع `Retry-After`، لا تُسجَّل النصوص، أخطاء المزوّد تُحوَّل إلى رموز قصيرة.
- مختبر في `tests/test_v20.py::test_translation_server_contract_and_protection`.
